"""Windows DPAPI storage for the routing critic API key.

The key never enters agent_profiles.json, SQLite, snapshots, events or logs. On Windows the
ciphertext is written with an atomic same-directory replace; every other platform refuses to
write a plaintext file and asks the operator to use an environment variable instead.
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
from pathlib import Path
import tempfile
import threading
import time

from routing_critic_config import canonical_base_url

FILENAME = "routing_critic_secret.json"
TEMP_PREFIX = FILENAME + ".tmp"
CRYPTPROTECT_UI_FORBIDDEN = 0x1


class SecretStorageUnsupported(RuntimeError):
    pass


class SecretStorageError(RuntimeError):
    pass


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]


def _blob(data: bytes):
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.c_void_p)), buffer


def _dpapi(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise SecretStorageUnsupported("DPAPI is only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_wchar_p, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source, source_buffer = _blob(data)
    output = _DataBlob()
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), None, None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
        )
    del source_buffer
    if not ok:
        raise SecretStorageError(f"DPAPI call failed (error {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(output.pbData)


def storage_supported() -> bool:
    return os.name == "nt"


class RoutingCriticSecretStore:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FILENAME
        self._lock = threading.Lock()
        # (raw file bytes, decrypted payload tuple) of the last successful read.  Keying on the
        # exact raw bytes makes the cache tamper-evident and immune to file-system timestamp
        # granularity: any external rewrite (even one of identical length within the same
        # millisecond) fails the byte comparison and re-runs DPAPI.  Redundant reads then skip
        # CryptUnprotectData completely.
        self._cache = None

    # -- file primitives -----------------------------------------------------
    def snapshot(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecretStorageError(f"Cannot read the saved routing critic key: {exc}") from None

    def restore(self, raw):
        if raw is None:
            self.clear_key()
        else:
            with self._lock:
                self._cache = None
                self._atomic_write(raw)

    def _atomic_write(self, raw: bytes):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(10):
                try:
                    os.replace(name, self.path)
                    break
                except OSError as exc:
                    locked = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                    if not locked or attempt == 9:
                        raise
                    time.sleep(0.03)
            self._cache = None
        except BaseException:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise

    def _read(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            with self._lock:
                self._cache = None
            return None, False
        except OSError:
            # A transient read error is never cached and never answered from a stale cache.
            with self._lock:
                self._cache = None
            return None, True
        with self._lock:
            cached = self._cache
        if cached is not None and cached[0] == raw:
            return cached[1], False
        try:
            document = json.loads(raw)
            if document["version"] != 1:
                raise ValueError("Invalid secret document version")
            ciphertext = base64.b64decode(document["ciphertext"], validate=True)
            payload = json.loads(_dpapi(ciphertext, protect=False))
            key = payload["api_key"]
            bound = payload["bound_base_url"]
            if not isinstance(key, str) or not key or not isinstance(bound, str):
                raise ValueError("Invalid secret payload")
            result = (key, canonical_base_url(bound), canonical_base_url(document["bound_base_url"]))
        except Exception:
            with self._lock:
                self._cache = None
            return None, True
        with self._lock:
            self._cache = (raw, result)
        return result, False

    def status(self, cfg):
        return self.resolve_key(cfg)[1]

    def resolve_key(self, cfg):
        raw = os.environ.get(cfg.api_key_env, "")
        invalid = bool(raw.strip()) and any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
        env_key = "" if invalid else raw.strip()
        payload, unreadable = self._read()
        expected = canonical_base_url(cfg.base_url)
        mismatch = payload is not None and (
            not expected or payload[1] != expected or payload[2] != expected
        )
        saved_key = payload[0] if payload is not None and not mismatch else ""
        hint = ("..." + saved_key[-4:] if len(saved_key) >= 12 else "saved") if saved_key else None
        active = env_key or ("" if invalid else saved_key)
        return active, {
            "storage_supported": storage_supported(),
            "has_saved_key": payload is not None or unreadable,
            "saved_key_unreadable": unreadable,
            "saved_key_endpoint_mismatch": mismatch,
            "saved_key_hint": hint,
            "env_key_set": bool(env_key),
            "env_key_invalid": invalid,
            "active_key_source": "env" if env_key else "saved" if active else "none",
        }

    def saved_key_value(self):
        """The decrypted saved key regardless of endpoint binding, for redaction only."""
        payload, _ = self._read()
        return payload[0] if payload is not None else ""

    # -- mutations -----------------------------------------------------------
    def save_key(self, base_url, api_key):
        if not storage_supported():
            raise SecretStorageUnsupported(
                "当前平台不支持保存路由审查密钥；请改用环境变量（api_key_env）。"
            )
        if not isinstance(api_key, str) or not api_key.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in api_key):
            raise SecretStorageError("路由审查密钥格式无效。")
        bound = canonical_base_url(base_url)
        if not bound:
            raise SecretStorageError("保存密钥需要有效的 base_url。")
        plain = json.dumps({"bound_base_url": bound, "api_key": api_key},
                           ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        try:
            ciphertext = _dpapi(plain, protect=True)
        except SecretStorageError:
            raise
        except Exception:
            raise SecretStorageError("DPAPI 加密失败，密钥未保存。") from None
        document = {
            "version": 1,
            "bound_base_url": bound,
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        with self._lock:
            self._cache = None
            self._atomic_write(json.dumps(document, ensure_ascii=True, indent=2).encode("utf-8") + b"\n")

    def clear_key(self):
        with self._lock:
            self._cache = None
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise SecretStorageError(f"清除已保存密钥失败：{exc}") from None
