"""Local file handoff between the Hub and its owning desktop shell."""

import json
import math
import os
import re
import tempfile
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import JSONResponse, Response

DESKTOP_UPDATE_PATH = "/api/hub/desktop-update"
DESKTOP_UPDATE_STATUS_PATHS = {DESKTOP_UPDATE_PATH, f"{DESKTOP_UPDATE_PATH}/status"}
DESKTOP_UPDATE_WRITE_PATHS = {f"{DESKTOP_UPDATE_PATH}/request", f"{DESKTOP_UPDATE_PATH}/cli"}

DESKTOP_APP_REQUEST_PATH = f"{DESKTOP_UPDATE_PATH}/app-request"
# server.py imports this module before initializing discovery and agent launch.
_APP_DIRECTORY = os.environ.pop("HUB_DESKTOP_APP_DIR", "")
_APP_BRIDGE_ID = os.environ.pop("HUB_DESKTOP_APP_BRIDGE_ID", "")
_APP_ACTIONS = ("open_logs", "save_update_preferences")
_APP_PREFERENCES = {"auto_update", "auto_download", "auto_apply_on_restart"}
_APP_BODY_LIMIT = 2 * 1024

_REQUEST_TTL = timedelta(seconds=30)
_CONSOLE_INTERVALS = {
    "check": 30, "download": 5, "apply": 5, "skip_version": 5, "clear_skipped_versions": 5,
}
_ACTIVITIES = (
    "idle", "checking", "available", "downloading", "verifying", "staged", "applying",
    "backoff", "failed", "rolled_back", "recovery_required",
)
_BUSY_ACTIVITIES = {"checking", "downloading", "verifying", "applying"}
_CHECK_RESULTS = ("available", "up_to_date", "failed")
_RESULT_PHASES = ("started", "completed", "cancelled", "rejected", "failed")
_OUTCOMES = ("committed", "failed", "rolled_back", "recovery_required")
_RFC3339 = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                      r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})")
_STATUS_LIMIT = 64 * 1024
_DEFAULT_PORTS = {"http": 80, "https": 443}
_AUTHORITY = re.compile(r"(?:\[[^\[\]]+\]|[^:\[\]]+)(?::[0-9]+)?")
# `update_store::is_id` accepts lowercase hex only, so an id the shell would reject never queues a request.
_STAGE_ID = re.compile(r"[0-9a-f]{32}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_STATUS_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_SEMVER = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_CLI_BOOL_DEFAULTS = {
    "no_auto_upgrade": False,
    "dry_run": False,
    "continue_unfinished_turns": True,
    "resume_crashed": False,
}
_CLI_FIELDS = {*_CLI_BOOL_DEFAULTS, "operation", "candidate", "local_exe", "target_exe",
               "sha256", "session_ids"}


# The only hostnames a browser can legitimately reach the hub on. A DNS-rebinding domain resolving to
# 127.0.0.1 would otherwise present its own name in `Host` *and* `Origin`, matching itself.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _require_loopback(request: Request, *, allow_testclient: bool = False) -> None:
    # Uvicorn may rewrite the ASGI peer and scheme from these headers. Bridge calls are direct.
    client = request.client
    if client and not {"x-forwarded-for", "x-forwarded-proto"}.intersection(request.headers):
        if allow_testclient and client.host == "testclient":
            return
        with suppress(ValueError):
            if ip_address(client.host).is_loopback:
                return
    raise HTTPException(403, "Desktop update requires a loopback connection")


def _origin_key(value: str) -> tuple[str, str, int] | None:
    if any(char.isspace() or not char.isprintable() for char in value):
        return None
    try:
        parsed = urlsplit(value)
        default_port = _DEFAULT_PORTS.get(parsed.scheme)
        if (default_port is not None and parsed.hostname and _AUTHORITY.fullmatch(parsed.netloc)
                and not parsed.path
                and not any(char in value for char in "?#@")):
            port = parsed.port
            return parsed.scheme, parsed.hostname, default_port if port is None else port
    except ValueError:
        pass
    return None


def _require_same_origin(request: Request) -> None:
    origins = request.headers.getlist("origin")
    hosts = request.headers.getlist("host")
    if len(origins) == len(hosts) == 1:
        host = _origin_key(f"{request.scope['scheme']}://{hosts[0]}")
        if host is not None and host[1] in _LOOPBACK_HOSTS:
            origin = _origin_key(origins[0])
            if origin is not None and origin == host:
                return
    raise HTTPException(403, "Desktop update request requires the Hub's own Origin")


def _unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _invalid_constant(_value: str):
    raise ValueError("Invalid JSON constant")


def _decode_json(raw: str):
    return json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)


async def _json_body(request: Request, limit: int, *, require_content_type: bool = False) -> dict:
    try:
        length = int(request.headers.get("content-length", "0"))
    except ValueError:
        raise HTTPException(400, "Invalid Content-Length") from None
    if length < 0:
        raise HTTPException(400, "Invalid Content-Length")
    if length > limit:
        raise HTTPException(413, "Desktop update request body is too large")
    if require_content_type:
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type != "application/json":
            raise HTTPException(400, "Desktop update request requires application/json")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise HTTPException(413, "Desktop update request body is too large")
        raw.extend(chunk)
    try:
        body = _decode_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Desktop update request requires a JSON object")
    return body


def _read_object(path: Path, limit: int | None = None) -> dict | None:
    try:
        with path.open("rb") as file:
            raw = file.read() if limit is None else file.read(limit + 1)
        if limit is not None and len(raw) > limit:
            return None
        body = _decode_json(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _write_object(path: Path, body: dict) -> None:
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as file:
            temp = Path(file.name)
            json.dump(body, file)
            file.flush()
        os.replace(temp, path)
    except OSError:
        raise HTTPException(503, "Desktop update request could not be queued") from None
    finally:
        if temp is not None:
            with suppress(OSError):
                temp.unlink(missing_ok=True)


def _timestamp(value) -> datetime | None:
    if isinstance(value, str) and _RFC3339.fullmatch(value):
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        with suppress(ValueError):
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp
    return None


def _occupied(slot: dict | None, now: datetime) -> bool:
    expires = _timestamp(slot.get("expires_at")) if slot else None
    return expires is not None and expires > now


def _matching_string(value, pattern: re.Pattern) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


# `semver::Version` stores major/minor/patch in `u64`, and `tools/version_sync.py` refuses anything
# wider, so a 20-digit component is a version the shell could never have written.
_U64_MAX = 2**64 - 1


def _semver(value) -> str | None:
    """`value` when it is a SemVer 2.0.0 version whose core fits `u64`, else `None`."""
    if _matching_string(value, _SEMVER) is None:
        return None
    core = value.split("+", 1)[0].split("-", 1)[0]
    if all(len(part) <= 20 and int(part) <= _U64_MAX for part in core.split(".")):
        return value
    return None


def _version_key(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip(" \t\n\r\v\f").removeprefix("v")
    if len(value) <= 256 and value.isascii() and _semver(value):
        return value.split("+", 1)[0]
    return None


def _skipped_keys(values) -> list[str]:
    keys = {}
    if isinstance(values, list):
        for value in values:
            key = _version_key(value)
            if key is not None:
                keys.pop(key, None)
                keys[key] = None
    return list(keys)[-64:]


def _last_result(raw) -> dict | None:
    if isinstance(raw, dict):
        outcome = raw.get("outcome")
        before, after, at = raw.get("from_version"), raw.get("to_version"), raw.get("at")
        if outcome in _OUTCOMES and _semver(before) and _semver(after) and _timestamp(at):
            return {"outcome": outcome, "from_version": before, "to_version": after, "at": at}
    return None


def _console_results(raw, now: datetime) -> list[dict]:
    entries = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            request_id = _matching_string(item.get("request_id"), _REQUEST_ID)
            action, phase, at = item.get("action"), item.get("phase"), item.get("at")
            error_code = _matching_string(item.get("error_code"), _STATUS_CODE)
            stamp = _timestamp(at)
            uncorrelated = (item.get("request_id") is None and phase == "rejected"
                            and error_code in {"invalid_update_request_id", "stale_bridge"})
            known_action = isinstance(action, str) and action in _CONSOLE_INTERVALS
            if ((request_id or uncorrelated) and (known_action or (action == "unknown" and phase == "rejected"))
                    and phase in _RESULT_PHASES and stamp
                    and timedelta(0) <= now - stamp < timedelta(seconds=120)):
                entries.pop(request_id, None)
                entries[request_id] = {
                    "request_id": request_id, "action": action, "phase": phase, "at": at,
                    "error_code": error_code,
                }
    return list(entries.values())[-32:]


def _byte_count(value) -> int:
    return value if type(value) is int and 0 <= value <= _U64_MAX else 0


def _valid_stage(stage_id, version) -> bool:
    return bool(_matching_string(stage_id, _STAGE_ID) and _semver(version))


def _cli_command(command) -> dict:
    if not isinstance(command, dict) or command.keys() - _CLI_FIELDS:
        raise HTTPException(400, "Invalid desktop update command")
    operation = command.get("operation")
    if operation not in ("restart", "replace-exe"):
        raise HTTPException(400, "Invalid desktop update operation")
    flags = {key: command.get(key, default) for key, default in _CLI_BOOL_DEFAULTS.items()}
    if any(type(flag) is not bool for flag in flags.values()):
        raise HTTPException(400, "Invalid desktop update command flag")
    candidate = command.get("candidate")
    if candidate is not None and (not isinstance(candidate, dict)
                                  or candidate.keys() != {"stage_id", "version"}
                                  or not _valid_stage(candidate["stage_id"], candidate["version"])):
        raise HTTPException(400, "Invalid desktop update candidate")
    for key in ("local_exe", "target_exe"):
        value = command.get(key)
        if value is not None and (not isinstance(value, str) or not value or "\0" in value):
            raise HTTPException(400, f"Invalid {key}")
    sha256 = command.get("sha256")
    if sha256 is not None and not _matching_string(sha256, _SHA256):
        raise HTTPException(400, "Invalid sha256")
    session_ids = command.get("session_ids")
    if session_ids is not None and (not isinstance(session_ids, list)
                                    or not all(isinstance(sid, str) for sid in session_ids)):
        raise HTTPException(400, "Invalid session_ids")
    return {
        "operation": operation,
        **flags,
        "candidate": candidate,
        "local_exe": command.get("local_exe"),
        "target_exe": command.get("target_exe"),
        "sha256": sha256,
        "session_ids": session_ids,
    }


def _app_preferences(raw) -> dict | None:
    if (isinstance(raw, dict) and raw.keys() == _APP_PREFERENCES
            and all(type(value) is bool for value in raw.values())):
        return raw
    return None


def _app_receipts(raw) -> list[dict]:
    entries = []
    if isinstance(raw, list):
        for item in raw[-32:]:
            if not isinstance(item, dict):
                continue
            request_id = _matching_string(item.get("request_id"), _REQUEST_ID)
            action, phase, at = item.get("action"), item.get("phase"), item.get("at")
            if (request_id and action in _APP_ACTIONS and phase in ("completed", "rejected", "failed")
                    and _timestamp(at)):
                entries.append({
                    "request_id": request_id, "action": action, "phase": phase, "at": at,
                    "error_code": _matching_string(item.get("error_code"), _STATUS_CODE),
                })
    return entries


class DesktopUpdateBridge:
    def __init__(self, directory: str, bridge_id: str, current_version: str,
                 allow_testclient: bool = False, *,
                 app_directory: str = _APP_DIRECTORY, app_bridge_id: str = _APP_BRIDGE_ID):
        self.app_directory = Path(app_directory) if app_directory and app_bridge_id else None
        self.app_bridge_id = app_bridge_id if self.app_directory is not None else None
        self.directory = Path(directory) if directory and bridge_id else None
        self.bridge_id = bridge_id if self.directory is not None else None
        self.current_version = current_version
        # `starlette.testclient.TestClient` presents its peer as the pseudo-host `testclient`; only a
        # test may say so, never a real socket. `server.py` never passes this flag.
        self.allow_testclient = allow_testclient
        self._last_console_request: dict[str, float] = {}

    def _loopback(self, request: Request) -> None:
        _require_loopback(request, allow_testclient=self.allow_testclient)

    def _active_status(self) -> dict | None:
        if self.directory is None:
            return None
        raw = _read_object(self.directory / "status.json", _STATUS_LIMIT)
        if (raw and type(raw.get("schema_version")) is int and raw["schema_version"] == 1
                and raw.get("bridge_id") == self.bridge_id and raw.get("activity") in _ACTIVITIES):
            return raw
        return None

    def _status(self, raw: dict | None) -> dict:
        supported = self.directory is not None
        raw = raw or {}
        activity = raw.get("activity", "idle" if supported else "unsupported")
        busy = raw.get("busy") is True or activity in _BUSY_ACTIVITIES
        stage_id = _matching_string(raw.get("stage_id"), _STAGE_ID)
        staged_version = _semver(raw.get("staged_version"))
        available_version = _semver(raw.get("available_version"))
        skipped = _skipped_keys(raw.get("skipped_versions"))
        if _version_key(staged_version) in skipped:
            stage_id = staged_version = None
        if _version_key(available_version) in skipped:
            available_version = None
        actions = raw.get("enabled_actions")
        enabled = []
        if isinstance(actions, list) and not busy and activity != "recovery_required":
            targets = {
                "apply": bool(stage_id and staged_version),
                "download": bool(available_version),
                "skip_version": bool(available_version or (stage_id and staged_version)),
            }
            enabled = [action for action in _CONSOLE_INTERVALS
                       if action in actions and targets.get(action, True)]
        checked_at = raw.get("checked_at")
        checked_at = checked_at if _timestamp(checked_at) else None
        check_result = raw.get("last_check_result")
        resume_count = raw.get("resume_failed_count")
        return {
            "schema_version": 1,
            "bridge_id": self.bridge_id,
            "supported": supported,
            "current_version": _semver(raw.get("current_version")) or self.current_version,
            "activity": activity,
            "available_version": available_version,
            "staged_version": staged_version,
            "stage_id": stage_id,
            "received_bytes": _byte_count(raw.get("received_bytes")),
            "total_bytes": _byte_count(raw.get("total_bytes")),
            "auto_apply_eligible": bool(stage_id and staged_version)
            and raw.get("auto_apply_eligible") is True,
            "busy": busy,
            "enabled_actions": enabled,
            "checked_at": checked_at,
            "last_check_result": check_result if checked_at and check_result in _CHECK_RESULTS else None,
            "skipped_versions": skipped,
            "error_code": _matching_string(raw.get("error_code"), _STATUS_CODE),
            "last_result": _last_result(raw.get("last_result")),
            "resume_failed_count": (resume_count if type(resume_count) is int
                                    and 0 <= resume_count <= _U64_MAX else None),
            "console_results": _console_results(raw.get("console_results"), datetime.now(timezone.utc)),
        }

    def _desktop_app_status(self) -> dict | None:
        if self.app_directory is None:
            return None
        raw = _read_object(self.app_directory / "app-status.json", _STATUS_LIMIT)
        if (not raw or type(raw.get("schema_version")) is not int or raw["schema_version"] != 1
                or raw.get("bridge_id") != self.app_bridge_id or raw.get("mode") not in ("installed", "portable")
                or not _semver(raw.get("shell_version")) or raw.get("can_open_logs") is not True):
            return None
        prefs = raw.get("update_preferences")
        if not isinstance(prefs, dict):
            return None
        effective, saved = (_app_preferences(prefs.get(key)) for key in ("effective", "saved"))
        if effective is None or saved is None:
            return None
        return {
            "schema_version": 1, "bridge_id": self.app_bridge_id, "mode": raw["mode"],
            "shell_version": raw["shell_version"], "can_open_logs": True,
            "update_preferences": {
                "effective": effective, "saved": saved, "requires_restart": saved != effective,
            },
            "receipts": _app_receipts(raw.get("receipts")),
        }

    def get_status(self) -> dict:
        return {**self._status(self._active_status()), "desktop_app": self._desktop_app_status()}

    async def submit_app_request(self, request: Request) -> JSONResponse:
        """Validate and queue one app command for the POST /app-request handler."""
        try:
            _require_loopback(request)
            _require_same_origin(request)
            body = await _json_body(request, _APP_BODY_LIMIT, require_content_type=True)
            action = body.get("action")
            if action not in _APP_ACTIONS or body.keys() - {"action", "bridge_id", "preferences"}:
                raise HTTPException(400, "Invalid desktop app action")
            if "bridge_id" in body and not isinstance(body["bridge_id"], str):
                raise HTTPException(400, "Invalid desktop app bridge ID")
            preferences = _app_preferences(body.get("preferences"))
            if (action == "open_logs" and "preferences" in body
                    or action == "save_update_preferences" and preferences is None):
                raise HTTPException(400, "Invalid desktop app preferences")
            if self.app_directory is None:
                raise HTTPException(404, "Desktop app bridge is disabled")
            if (("bridge_id" in body and body["bridge_id"] != self.app_bridge_id)
                    or self._desktop_app_status() is None):
                raise HTTPException(409, "Desktop app bridge has changed")

            now = datetime.now(timezone.utc)
            path = self.app_directory / "app-request.json"
            if _occupied(_read_object(path, _APP_BODY_LIMIT), now):
                raise HTTPException(409, "A desktop app request is already queued")
            request_id = uuid.uuid4().hex
            envelope = {**self._envelope(request_id, now), "bridge_id": self.app_bridge_id, "action": action}
            if preferences is not None:
                envelope["preferences"] = preferences
            _write_object(path, envelope)
            return JSONResponse({"request_id": request_id}, status_code=202)
        except HTTPException as error:
            code = 400 if error.status_code == 413 else error.status_code
            return JSONResponse({"detail": error.detail}, status_code=code)

    def _envelope(self, request_id: str, now: datetime) -> dict:
        return {
            "schema_version": 1,
            "request_id": request_id,
            "bridge_id": self.bridge_id,
            "created_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": (now + _REQUEST_TTL).isoformat().replace("+00:00", "Z"),
        }

    def _queue_console(self, body: dict) -> JSONResponse:
        action, stage_id, version = body.get("action"), body.get("stage_id"), body.get("version")
        bucket = "apply" if action == "prompt" else action
        if (body.keys() - {"action", "stage_id", "version"}
                or not isinstance(bucket, str) or bucket not in _CONSOLE_INTERVALS):
            raise HTTPException(400, "Invalid desktop update action")
        if bucket in ("check", "clear_skipped_versions"):
            valid = stage_id is None and version is None
        elif bucket == "download":
            valid = stage_id is None and _semver(version)
        elif bucket == "apply":
            valid = _valid_stage(stage_id, version)
        else:
            version = _version_key(version)
            valid = version and (stage_id is None or _matching_string(stage_id, _STAGE_ID))
        if not valid:
            raise HTTPException(400, "Invalid desktop update target")

        raw = self._active_status()
        status = self._status(raw)
        if raw is None or bucket not in status["enabled_actions"]:
            raise HTTPException(409, "Desktop update action is unavailable")
        if bucket == "apply":
            matches = stage_id == status["stage_id"] and version == status["staged_version"]
        elif bucket == "download":
            matches = version == status["available_version"]
        elif bucket == "skip_version":
            if stage_id is None:
                matches = version == _version_key(status["available_version"])
            else:
                matches = (stage_id == status["stage_id"]
                           and version == _version_key(status["staged_version"]))
        else:
            matches = True
        if not matches:
            raise HTTPException(409, "Desktop update target has changed")

        now = datetime.now(timezone.utc)
        path = self.directory / "console-request.json"
        if _occupied(_read_object(path, _STATUS_LIMIT), now):
            raise HTTPException(409, "A console update request is already queued")
        tick = monotonic()
        last = self._last_console_request.get(bucket)
        if last is not None:
            remaining = math.ceil(_CONSOLE_INTERVALS[bucket] - (tick - last))
            if remaining > 0:
                raise HTTPException(429, "Desktop update request is rate limited",
                                    headers={"Retry-After": str(remaining)})
        request_id = uuid.uuid4().hex
        _write_object(path, {**self._envelope(request_id, now), "action": action,
                             "stage_id": stage_id, "version": version})
        self._last_console_request[bucket] = tick
        return JSONResponse({"request_id": request_id}, status_code=202)

    def _queue_cli(self, body: dict) -> JSONResponse:
        request_id = _matching_string(body.get("request_id"), _REQUEST_ID)
        if request_id is None or body.keys() != {"request_id", "command"}:
            raise HTTPException(400, "Invalid desktop update CLI request")
        command = _cli_command(body["command"])

        path = self.directory / "cli-request.json"
        slot = _read_object(path)
        receipt_path = self.directory / "cli" / f"{request_id}.result.json"
        receipt = _read_object(receipt_path)
        ack = {"request_id": request_id, "replayed": True}
        if receipt is not None:
            return JSONResponse({**ack, "result": receipt}, status_code=202)
        if receipt_path.exists() or (slot and slot.get("request_id") == request_id):
            return JSONResponse(ack, status_code=202)
        now = datetime.now(timezone.utc)
        if _occupied(slot, now):
            raise HTTPException(409, "A CLI update request is already queued")
        _write_object(path, {**self._envelope(request_id, now), "command": command})
        return JSONResponse({**ack, "replayed": False}, status_code=202)

    def routes(self, token_error: Callable[[Request], Response | None],
               live_session_count: Callable[[], int],
               restart_in_progress: Callable[[], bool]) -> APIRouter:
        router = APIRouter(prefix=DESKTOP_UPDATE_PATH)

        def require_writable() -> None:
            if self.directory is None:
                raise HTTPException(404, "Desktop update bridge is disabled")
            if restart_in_progress():
                raise HTTPException(409, "Hub is shutting down or restarting")

        @router.get("")
        @router.get("/status")
        async def desktop_update_status(request: Request):
            self._loopback(request)
            return JSONResponse(self.get_status(), headers={"Cache-Control": "no-store"})

        @router.post("/request")
        async def desktop_update_request(request: Request):
            self._loopback(request)
            _require_same_origin(request)
            require_writable()
            body = await _json_body(request, 2 * 1024, require_content_type=True)
            # Body reads await the client. Recheck before the synchronous read/replace transaction.
            require_writable()
            return self._queue_console(body)

        @router.get("/restart-preview")
        async def desktop_update_restart_preview(request: Request):
            self._loopback(request)
            denied = token_error(request)
            if denied is not None:
                return denied
            return JSONResponse({"live_session_count": live_session_count()},
                                headers={"Cache-Control": "no-store"})

        @router.post("/cli")
        async def desktop_update_cli(request: Request):
            self._loopback(request)
            denied = token_error(request)
            if denied is not None:
                return denied
            if "origin" in request.headers:
                raise HTTPException(403, "Desktop update CLI does not accept browser Origin")
            require_writable()
            body = await _json_body(request, 16 * 1024)
            require_writable()
            return self._queue_cli(body)

        return router
