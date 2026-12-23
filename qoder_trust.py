"""qoder-trust: pre-trust a Qoder CLI session's folders in `~/.qoder-cn/settings.json`.

Qoder CLI CN refuses to run hooks (including the hub's PermissionRequest hook) in a folder that
is not listed under `permissions.trustDirectories`; the TUI also overrides the launch permission
mode back to `default`. Writing cwd and `--add-dir` folders there before launch keeps hooks live
and the selected approval mode intact.

The write is a convenience, never a requirement: any error is logged and the spawn continues.
Every other settings field is kept, a `.bak` copy is written first, and the same folder refusals
as `spawn_extra_roots.normalize_extra_roots` protect the trust list (never a drive root, home,
credential/settings folder, system/application folder or the hub's data folder).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from claude_trust import pretrust_directories
from spawn_extra_roots import root_refusal

logger = logging.getLogger("mcp-agent-hub.qoder_trust")

PRETRUST_ENV = "HUB_QODER_PRETRUST"
FALSY = ("0", "false", "no", "off")
LOCK_RETRY_ATTEMPTS = 3
LOCK_RETRY_SLEEP_SEC = 0.05
LOCK_STALE_SEC = 30.0
_PROCESS_LOCK = threading.Lock()


def qoder_config_dir(override: Optional[str] = None) -> Path:
    """Qoder CLI CN's user config root: `--config-dir` / QODERCN_CONFIG_DIR, else ~/.qoder-cn."""
    raw = (override or os.environ.get("QODERCN_CONFIG_DIR") or os.environ.get("QODER_CONFIG_DIR") or "").strip()
    if raw:
        return Path(os.path.abspath(os.path.expandvars(os.path.expanduser(raw))))
    return Path(os.path.expanduser("~")) / ".qoder-cn"


def settings_path(profile_config_dir: Optional[str] = None,
                  launch_env: Optional[Dict[str, Any]] = None) -> Path:
    raw = str(profile_config_dir or "").strip()
    if not raw:
        env = launch_env if isinstance(launch_env, dict) else {}
        raw = str(env.get("QODERCN_CONFIG_DIR") or env.get("QODER_CONFIG_DIR") or "").strip()
    return qoder_config_dir(raw or None) / "settings.json"


def _expanded(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(str(path).strip()))


def trusted_entry(path: str, *, forbidden: Iterable[str] = (),
                  home: Optional[str] = None) -> Optional[str]:
    """The spelling to store in trustDirectories, or None when it must not be trusted."""
    text = _expanded(path)
    if not text or not os.path.isabs(text):
        return None
    for candidate in (text, os.path.realpath(text)):
        reason = root_refusal(candidate, forbidden=forbidden, home=home)
        if reason:
            logger.warning("qoder-trust: not pre-trusting %s: it is %s", text, reason)
            return None
    return os.path.normpath(os.path.realpath(text))


def pretrust_skip_reason(launch: Dict[str, Any], environ: Optional[Dict[str, Any]] = None) -> str:
    launch_env = dict(launch.get("env") or {})
    environ = dict(os.environ if environ is None else environ)
    for source in (launch_env, environ):
        raw = source.get(PRETRUST_ENV)
        if raw is not None and str(raw).strip():
            value = str(raw).strip()
            if value.lower() in FALSY:
                return f"{PRETRUST_ENV}={value}"
            break
    return ""


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".hub.lock")


def _acquire_lock(path: Path) -> bool:
    lock = _lock_path(path)
    for _ in range(LOCK_RETRY_ATTEMPTS):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE_SEC:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            time.sleep(LOCK_RETRY_SLEEP_SEC)
        except OSError:
            return False
    return False


def _release_lock(path: Path) -> None:
    try:
        _lock_path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.hub-{os.getpid()}-{time.time_ns()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def apply_qoder_pretrust(launch: Dict[str, Any], *, profile_config_dir: Optional[str] = None,
                         forbidden: Iterable[str] = ()) -> Dict[str, Any]:
    """Add cwd and --add-dir folders to Qoder's `permissions.trustDirectories` before launch."""
    reason = pretrust_skip_reason(launch)
    if reason:
        return {"changed": False, "trusted": [], "skipped": reason}
    path = settings_path(profile_config_dir, launch.get("env") if isinstance(launch.get("env"), dict) else None)
    if not path.parent.is_dir():
        return {"changed": False, "trusted": [], "skipped": f"config dir missing: {path.parent}"}
    entries: List[str] = []
    for folder in pretrust_directories(launch):
        entry = trusted_entry(folder, forbidden=forbidden)
        if entry:
            entries.append(entry)
    if not entries:
        return {"changed": False, "trusted": []}

    with _PROCESS_LOCK:
        locked = _acquire_lock(path)
        try:
            try:
                raw_text = path.read_text(encoding="utf-8-sig") if path.is_file() else "{}"
                data = json.loads(raw_text) if raw_text.strip() else {}
            except (OSError, ValueError) as exc:
                return {"changed": False, "trusted": [], "error": f"cannot read {path}: {exc}"}
            if not isinstance(data, dict):
                return {"changed": False, "trusted": [], "error": f"{path} is not a JSON object"}
            permissions = data.setdefault("permissions", {})
            if not isinstance(permissions, dict):
                return {"changed": False, "trusted": [], "error": f"{path}: permissions is not an object"}
            listed = permissions.setdefault("trustDirectories", [])
            if not isinstance(listed, list):
                return {"changed": False, "trusted": [], "error": f"{path}: trustDirectories is not a list"}
            known = {os.path.normcase(os.path.normpath(_expanded(str(item))))
                     for item in listed if isinstance(item, str)}
            added: List[str] = []
            for entry in entries:
                key = os.path.normcase(entry)
                if key not in known:
                    listed.append(entry)
                    known.add(key)
                    added.append(entry)
            if not added:
                return {"changed": False, "trusted": entries}
            try:
                if path.is_file():
                    shutil.copy2(path, path.with_name(path.name + ".bak"))
                _write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            except OSError as exc:
                return {"changed": False, "trusted": [], "error": f"cannot write {path}: {exc}"}
            return {"changed": True, "trusted": entries, "added": added}
        finally:
            if locked:
                _release_lock(path)
