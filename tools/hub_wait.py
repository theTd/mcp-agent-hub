"""Wait on Agent Hub wait_url(s) or external blockers; optionally answer open requests first.

Two modes, one command:

  wait only:         python hub_wait.py <wait_url|wh_handle> [...] [--hub URL]
  respond then wait: python hub_wait.py --respond-session <sid> --request-id <rid> --decision approve
                     [--approval-principle "只放行本仓库内的 git 与 pytest"]
                     (denying an approval requires --deny-reason "..." or --custom-input "...",
                     auto-sent to the worker after denying; missing/filler -> deny_reason_required)

An escalated request (`principle_required: true` in the ask entry) requires `--approval-principle`
for BOTH approve and deny/decline: without a usable principle, the hub answers
`{"error": "principle_required", "message": ...}` and no key is pressed, so the wait ends at
state=respond_error with that body under `responses[].error`.

By default the waiter re-waits internally across slices (default 600 s) and never exits 2 on a
routine poll timeout. Between slices it silently samples `GET /api/sessions?view=compact` for the
tracked sessions' `(status, step_count, updated_at, current_activity)`; real progress keeps it
quiet. Exit codes:

  0  terminal/actionable state: ask, undelivered, done, failed, blocker_cleared, or
     responded_multiple_handles; the JSON is printed on stdout
  3  a non-retryable HTTP error (4xx), an exhausted `--retry-seconds` budget on 5xx/disconnect/
     superseded polls, or respond_error (one or more answers failed; no waiter started)
  4  {"state": "stall_detected", ...} after `--stall-seconds` (default 1800) with zero progress
  5  {"state": "hard_cap_reached", ...} after `--hard-cap-seconds` (default 10800) total elapsed
  2  legacy single-window mode only: explicit `--max-seconds N` (or `--no-auto-rewait`) passed
     while still waiting; prints the last waiting JSON and the caller re-arms it

Several `wait_url` / `wh_...` handles are polled concurrently; the first one to settle stops every
other poller cleanly and prints its JSON plus `other_wait_urls` listing the remaining unsettled
URLs. `--watch-absent <path>`, `--watch-exists <path>` and `--watch-cmd "<cmd>"` run concurrently
with handles (or alone) and exit 0 with `{"state": "blocker_cleared", ...}` naming the watcher that
cleared (plus `other_wait_urls` when wait handles were running).

Respond-and-wait posts each answer once on entry, checks the receipt, and only then waits on the
wait_url(s) the receipts confirmed; no answer is ever replayed during internal re-wait loops. A
failed post never leaves a waiter running on a handle nobody confirmed.

A refused or cut connection (hub restarting), or an answer that is not a JSON object, is retried
for up to `--retry-seconds`; wait handles survive a hub restart. So are the answers a restarting
hub gives on purpose: HTTP 429/502/503/504, and a 200 whose state is ``superseded`` (a long poll
that lost its lease when the hub went down).

Standard library only, so any Python 3.8+ runs it; proxies are bypassed because the hub listens
on loopback.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

# subprocess_no_window lives at the repo/payload root; hub_wait.py runs from tools/.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from subprocess_no_window import hidden_window_kwargs  # noqa: E402

DEFAULT_HUB = "http://127.0.0.1:4444"
POLL_TIMEOUT_MAX = 300.0
EXIT_SETTLED, EXIT_TIMEOUT, EXIT_ERROR = 0, 2, 3
EXIT_STALL, EXIT_HARD_CAP = 4, 5
DEFAULT_SLICE_SECONDS = 600.0
DEFAULT_STALL_SECONDS = 1800.0
DEFAULT_HARD_CAP_SECONDS = 10800.0
DEFAULT_POLL_SECONDS = 30.0
DEFAULT_WATCH_POLL_SECONDS = 10.0
WATCH_CMD_TIMEOUT_SECONDS = 30.0
# A hub that is shutting down for a restart, is restarting, or is shedding load: none of these is
# the answer to the wait, so each one is retried rather than reported as a failure.
RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})
RETRY_AFTER_CAP_SEC = 5.0
SUPERSEDED_BACKOFF_SEC = 0.75
HTTP_BACKOFF_SEC = 1.0
# respond_to_subagents accepts at most this many entries in one call; the CLI mirrors the cap.
MAX_RESPONSES = 50
RESPOND_KEYS = ("decision", "option_index", "answer", "custom_input", "deny_reason")
# A parent answering a reviewer escalation (approve or deny) has to state the guiding principle,
# and every Agent approval denial requires a concrete deny_reason / custom_input. The principle
# keys travel only when given, so an ordinary approval's payload is byte-for-byte what it was
# before; the request itself carries `agent_entry`, which is what makes the hub enforce both.
PRINCIPLE_KEYS = ("approval_principle", "principle_one_off", "principle_group_scope")
BOOLEAN_KEYS = frozenset({"principle_one_off", "principle_group_scope"})


def resolve_wait_url(target: str, hub: str) -> str:
    """A full wait_url is used as given; a bare wh_ handle is joined to --hub."""
    target = target.strip()
    if target.startswith(("http://", "https://")):
        return target.split("?", 1)[0].rstrip("/")
    if target.startswith("wh_"):
        return f"{hub.rstrip('/')}/api/wait/{target}"
    raise ValueError("expected a wait_url (http://.../api/wait/wh_...) or a wh_... handle")


def poll_once(opener: urllib.request.OpenerDirector, url: str, timeout: float) -> Dict[str, Any]:
    """One long-poll GET; the hub holds it up to `timeout` seconds and then answers waiting."""
    query = urllib.parse.urlencode({"timeout": f"{timeout:g}"})
    with opener.open(f"{url}?{query}", timeout=timeout + 30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected a JSON object, got {type(payload).__name__}")
    return payload


def retry_after_seconds(exc: urllib.error.HTTPError) -> float:
    """The server's Retry-After, capped: a hub answering "come back in a minute" must not park us."""
    headers = getattr(exc, "headers", None)
    value = None
    if headers is not None:
        try:
            value = headers.get("Retry-After")
        except Exception:
            value = None
    try:
        seconds = float(str(value).strip()) if value not in (None, "") else HTTP_BACKOFF_SEC
    except ValueError:
        seconds = HTTP_BACKOFF_SEC
    return max(0.0, min(RETRY_AFTER_CAP_SEC, seconds))


def wait_until_settled(url: str, max_seconds: float, retry_seconds: float,
                       opener: Optional[urllib.request.OpenerDirector] = None,
                       clock=time.monotonic, sleep=time.sleep) -> tuple:
    """Loop the long-poll; return (exit_code, payload)."""
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = clock() + max_seconds
    last: Dict[str, Any] = {"state": "waiting"}
    # The first moment of the current run of hub trouble (a refused connection, a retryable HTTP
    # answer, a superseded poll). It is the one budget all of them share, and a clean answer
    # clears it.
    trouble_since: Optional[float] = None
    trouble_wait: Dict[str, Any] = {"state": "error", "detail": "hub unreachable"}

    def over_budget(now: float) -> bool:
        return trouble_since is not None and now - trouble_since >= retry_seconds

    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return EXIT_TIMEOUT, last
        try:
            payload = poll_once(opener, url, max(1.0, min(POLL_TIMEOUT_MAX, remaining)))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:2000]
            if exc.code in RETRYABLE_HTTP_STATUSES:
                now = clock()
                trouble_since = trouble_since if trouble_since is not None else now
                trouble_wait = {"state": "error", "http_status": exc.code, "detail": body}
                if over_budget(now):
                    return EXIT_ERROR, trouble_wait
                sleep(min(retry_after_seconds(exc), max(0.0, deadline - now)))
                continue
            return EXIT_ERROR, {"state": "error", "http_status": exc.code, "detail": body}
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            # A refused or cut connection, or a body cut mid-way (IncompleteRead) or not JSON
            # (ValueError covers JSON and UTF-8 decode errors): a restarting hub, so retry.
            now = clock()
            trouble_since = trouble_since if trouble_since is not None else now
            trouble_wait = {"state": "error",
                            "detail": f"hub unreachable or not answering JSON: {exc}"}
            if over_budget(now):
                return EXIT_ERROR, trouble_wait
            sleep(min(5.0, max(0.0, deadline - now)))
            continue
        if payload.get("state") == "superseded":
            # A long poll that lost its lease because the hub went down under it. The handle is
            # still valid; settling here would report a failure for a worker that is coming back.
            now = clock()
            trouble_since = trouble_since if trouble_since is not None else now
            trouble_wait = {"state": "error", "detail": payload.get("detail")
                            or "hub restarted while this wait was held (superseded)"}
            if over_budget(now):
                return EXIT_ERROR, trouble_wait
            sleep(min(SUPERSEDED_BACKOFF_SEC, max(0.0, deadline - now)))
            continue
        trouble_since = None
        trouble_wait = {"state": "error", "detail": "hub unreachable"}
        if payload.get("state") != "waiting":
            return EXIT_SETTLED, payload
        last = payload


# ---------------------------------------------------------------------------
# Respond-and-wait: answer one or more requests, verify every receipt, then wait on the one
# wait_url the receipts confirmed. No answer is ever sent twice.
# ---------------------------------------------------------------------------
def respond_url(hub_base: str, session_id: str) -> str:
    """`POST /api/sessions/{id}/respond`, the one receipt every transport shares."""
    return f"{hub_base.rstrip('/')}/api/sessions/{urllib.parse.quote(str(session_id), safe='')}/respond"


def post_respond(opener: urllib.request.OpenerDirector, hub_base: str,
                 item: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
    """Send one answer and read its JSON receipt (the receipt always carries `accepted`)."""
    payload: Dict[str, Any] = {"request_id": item["request_id"], "agent_entry": True}
    for key in RESPOND_KEYS + PRINCIPLE_KEYS:
        if item.get(key) is not None:
            payload[key] = item[key]
    request = urllib.request.Request(
        respond_url(hub_base, item["session_id"]),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Hub-Agent-Entry": "1"},
        method="POST",
    )
    with opener.open(request, timeout=timeout) as response:
        receipt = json.loads(response.read().decode("utf-8"))
    if not isinstance(receipt, dict):
        raise ValueError(f"expected a JSON object receipt, got {type(receipt).__name__}")
    return receipt


def _wait_address(hub_base: str, receipt: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The (wait_handle, wait_url) a receipt confirmed, preferring the URL the hub sent."""
    handle = receipt.get("wait_handle")
    handle = str(handle).strip() if handle else None
    url = receipt.get("wait_url")
    if url:
        url = str(url).strip().split("?", 1)[0].rstrip("/")
    elif handle:
        url = f"{hub_base.rstrip('/')}/api/wait/{handle}"
    else:
        url = None
    return handle, url


def submit_responses(opener: urllib.request.OpenerDirector, hub_base: str,
                     items: List[Dict[str, Any]], timeout: float = 30.0) -> Dict[str, Any]:
    """Answer every item independently; one failure never stops the ones after it.

    Nothing is replayed: a POST whose outcome is unknown (a cut connection, a garbled receipt) is
    reported with ``ambiguous: True`` and left to the caller, exactly like respond_to_subagents
    keeps the good entries and reports the bad ones.
    """
    outcomes: List[Dict[str, Any]] = []
    wait_handles: List[str] = []
    wait_urls: List[str] = []
    for item in items:
        session_id = item.get("session_id")
        request_id = item.get("request_id")
        outcome: Dict[str, Any] = {"session_id": session_id, "request_id": request_id}
        try:
            receipt = post_respond(opener, hub_base, item, timeout=timeout)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:2000]
            except Exception:
                body = str(exc)
            outcome.update({"ok": False, "http_status": exc.code, "ambiguous": False, "error": body})
        except (ConnectionRefusedError, urllib.error.URLError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(exc, ConnectionRefusedError) or isinstance(reason, ConnectionRefusedError):
                # Refused: the request never reached the hub, so sending it again is safe.
                outcome.update({"ok": False, "ambiguous": False, "error": str(reason)})
            else:
                # Any other transport failure may have applied the answer already: never replay.
                outcome.update({"ok": False, "ambiguous": True,
                                "error": f"{type(exc).__name__}: {reason}"})
        except (http.client.HTTPException, OSError, ValueError) as exc:
            # A body cut mid-flight (IncompleteRead) or a receipt that is not a JSON object: the
            # hub may have applied the answer, so this one is ambiguous and never replayed.
            outcome.update({"ok": False, "ambiguous": True,
                            "error": f"{type(exc).__name__}: {exc}"})
        else:
            accepted = bool(receipt.get("accepted", False))
            outcome.update({"ok": accepted, "result": receipt})
            if accepted:
                # response_state=unconfirmed with accepted=true IS an accepted answer: proceed to
                # waiting immediately, never resend.
                handle, url = _wait_address(hub_base, receipt)
                if handle and handle not in wait_handles:
                    wait_handles.append(handle)
                if url and url not in wait_urls:
                    wait_urls.append(url)
            else:
                outcome["error"] = "response was not accepted by hub"
        outcomes.append(outcome)
    return {"responses": outcomes, "wait_handles": wait_handles, "wait_urls": wait_urls}


def _resolve_respond_wait(opener: urllib.request.OpenerDirector, hub_base: str,
                          items: List[Dict[str, Any]], targets: List[str]
                          ) -> Tuple[Optional[Tuple[int, Dict[str, Any]]], List[str],
                                     List[Dict[str, Any]]]:
    """Post every answer once; return (terminal, wait_urls, outcomes).

    terminal is (exit_code, payload) when nothing should be waited on; else wait_urls names the
    confirmed handle(s) (or the resolved positional fallback target). No POST is ever replayed.
    """
    batch = submit_responses(opener, hub_base, items)
    outcomes = batch["responses"]
    wait_handles = batch["wait_handles"]
    wait_urls = batch["wait_urls"]
    if any(not outcome.get("ok") for outcome in outcomes):
        # No waiter: a handle nobody confirmed must not be polled, and the caller reads every
        # receipt (including the ambiguous ones it must not resend) before deciding.
        return (EXIT_ERROR, {
            "state": "respond_error",
            "detail": "one or more respond calls failed; waiter was not started",
            "responses": outcomes,
            "wait_handles": wait_handles,
            "wait_urls": wait_urls,
        }), [], outcomes
    if len(wait_urls) > 1:
        # One command cannot hold several long polls; report every handle instead of dropping one.
        return (EXIT_SETTLED, {
            "state": "responded_multiple_handles",
            "detail": "all responses succeeded across multiple wait handles; wait on each wait_url separately",
            "responses": outcomes,
            "wait_handles": wait_handles,
            "wait_urls": wait_urls,
        }), [], outcomes
    if len(wait_urls) == 1:
        return None, wait_urls, outcomes
    if targets:
        resolved: List[str] = []
        for target in targets:
            try:
                resolved.append(resolve_wait_url(target, hub_base))
            except ValueError as exc:
                return (EXIT_ERROR, {
                    "state": "respond_error",
                    "detail": str(exc),
                    "responses": outcomes,
                    "wait_handles": wait_handles,
                    "wait_urls": wait_urls,
                }), [], outcomes
        return None, resolved, outcomes
    return (EXIT_ERROR, {
        "state": "respond_error",
        "detail": "respond succeeded but returned no wait_url",
        "responses": outcomes,
        "wait_handles": wait_handles,
        "wait_urls": wait_urls,
    }), [], outcomes


def respond_and_wait(opener: urllib.request.OpenerDirector, hub_base: str,
                     items: List[Dict[str, Any]], target: Optional[str] = None,
                     max_seconds: float = 3000.0, retry_seconds: float = 300.0,
                     clock=time.monotonic, sleep=time.sleep) -> Tuple[int, Dict[str, Any]]:
    """Answer sequentially, then wait on the confirmed handle; return (exit_code, payload)."""
    terminal, wait_urls, _outcomes = _resolve_respond_wait(
        opener, hub_base, items, [target] if target else [])
    if terminal is not None:
        return terminal
    return wait_until_settled(wait_urls[0], max_seconds, retry_seconds,
                              opener=opener, clock=clock, sleep=sleep)


# ---------------------------------------------------------------------------
# Smart waiter: concurrent handles, blocker watches, internal re-wait with liveness/stall/hard cap
# ---------------------------------------------------------------------------
class _StoppedPoll(Exception):
    """Raised when a poller is interrupted because another waiter settled or stopped."""


def wait_handle_from_url(url: str) -> Optional[str]:
    """The opaque handle named by a normalized wait_url."""
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    if not path:
        return None
    segment = path.rsplit("/", 1)[-1]
    return segment or None


def extract_sessions_from_payload(payload: Optional[Dict[str, Any]]) -> List[str]:
    """Session ids a wait payload mentions."""
    if not isinstance(payload, dict):
        return []
    found: List[str] = []
    for key in ("session_ids", "sessions", "waiting_sessions"):
        value = payload.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())
                elif isinstance(item, dict) and item.get("session_id"):
                    found.append(str(item["session_id"]))
    if isinstance(payload.get("session_id"), str) and payload["session_id"].strip():
        found.append(payload["session_id"].strip())
    results = payload.get("results")
    if isinstance(results, list):
        for item in results:
            if isinstance(item, dict) and item.get("session_id"):
                found.append(str(item["session_id"]))
    return sorted(set(found))


def _session_entry_snapshot(entry: Dict[str, Any]) -> Dict[str, Any]:
    updated = entry.get("updated_at")
    if updated is None:
        updated = entry.get("last_output_at")
    if updated is None:
        updated = entry.get("ended_at")
    return {
        "status": entry.get("status"),
        "step_count": entry.get("step_count"),
        "updated_at": updated,
        "current_activity": str(entry.get("current_activity") or "")[:160],
    }


def fetch_session_snapshots(hub_base: str, tracked_ids: Iterable[str],
                            wait_handles: Iterable[str],
                            opener: Optional[urllib.request.OpenerDirector] = None
                            ) -> Tuple[bool, Dict[str, Dict[str, Any]], List[str]]:
    """GET /api/sessions?view=compact; return (ok, snapshots, discovered_session_ids).

    Explicit or payload-discovered ids narrow the snapshots; with none, every listed session is
    tracked so a default invocation still notices zero progress.
    """
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"{hub_base.rstrip('/')}/api/sessions?view=compact&limit=100"
    try:
        with opener.open(url, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception:
        return False, {}, []
    if not isinstance(data, dict):
        return False, {}, []
    entries: List[Any] = []
    for key in ("active_sessions", "sessions"):
        value = data.get(key)
        if isinstance(value, list):
            entries = value
            if value:
                break
    handles = {str(handle) for handle in wait_handles if handle}
    discovered: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sid = entry.get("session_id")
        if not isinstance(sid, str) or not sid:
            continue
        entry_handle = entry.get("wait_handle")
        if not entry_handle and entry.get("wait_url"):
            entry_handle = wait_handle_from_url(str(entry["wait_url"]))
        if handles and entry_handle and str(entry_handle) in handles:
            discovered.append(sid)
    discovered = sorted(set(discovered))
    wanted = {str(sid) for sid in tracked_ids if sid} | set(discovered)
    snapshots: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sid = entry.get("session_id")
        if not isinstance(sid, str) or not sid:
            continue
        if wanted and sid not in wanted:
            continue
        snapshots[sid] = _session_entry_snapshot(entry)
    return True, snapshots, discovered


def session_fingerprint(snapshots: Dict[str, Dict[str, Any]]) -> Tuple[Tuple[Any, ...], ...]:
    return tuple(
        (sid, snap.get("status"), snap.get("step_count"), snap.get("updated_at"),
         snap.get("current_activity"))
        for sid, snap in sorted(snapshots.items())
    )


def _abort_connection(conn: http.client.HTTPConnection) -> None:
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        conn.close()
    except Exception:
        pass


class _ConnectionRegistry:
    """Live poller connections so a settling waiter can abort every other blocked read."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: Set[http.client.HTTPConnection] = set()
        self._closed = False

    def register(self, conn: http.client.HTTPConnection) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._conns.add(conn)
            return True

    def unregister(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            self._conns.discard(conn)

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            _abort_connection(conn)


def _retry_after_from_headers(headers: Dict[str, str]) -> float:
    value = None
    for key, raw in (headers or {}).items():
        if str(key).lower() == "retry-after":
            value = raw
            break
    try:
        seconds = float(str(value).strip()) if value not in (None, "") else HTTP_BACKOFF_SEC
    except ValueError:
        seconds = HTTP_BACKOFF_SEC
    return max(0.0, min(RETRY_AFTER_CAP_SEC, seconds))


def _http_poll_once(url: str, timeout: float, registry: _ConnectionRegistry,
                    stop_event: threading.Event) -> Tuple[int, Dict[str, str], str]:
    """One cancelable long-poll GET via http.client; returns (status, headers, body)."""
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.urlencode({"timeout": f"{timeout:g}"})
    path = (parts.path or "/") + "?" + query
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parts.hostname or "127.0.0.1", parts.port, timeout=timeout + 15.0)
    if not registry.register(conn):
        try:
            conn.close()
        except Exception:
            pass
        raise _StoppedPoll()
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        response = conn.getresponse()
        raw = response.read()
        headers = {str(k).lower(): str(v) for k, v in response.getheaders()}
        return response.status, headers, raw.decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException, ValueError):
        if stop_event.is_set():
            raise _StoppedPoll()
        raise
    finally:
        registry.unregister(conn)
        try:
            conn.close()
        except Exception:
            pass


def _opener_poll_fn(opener: Any):
    """Adapt a non-stdlib test/proxy opener to the poller; stdlib openers are not abortable."""
    if opener is None or isinstance(opener, urllib.request.OpenerDirector):
        return None

    def poll(url: str, timeout: float, stop_event: threading.Event) -> Tuple[int, Dict[str, str], str]:
        if stop_event.is_set():
            raise _StoppedPoll()
        query = urllib.parse.urlencode({"timeout": f"{timeout:g}"})
        try:
            with opener.open(f"{url}?{query}", timeout=timeout + 30) as response:
                raw = response.read()
                headers: Dict[str, str] = {}
                response_headers = getattr(response, "headers", None)
                if response_headers is not None:
                    try:
                        headers = {str(k).lower(): str(v) for k, v in response_headers.items()}
                    except Exception:
                        headers = {}
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = str(exc)
            headers = {}
            try:
                if exc.headers is not None:
                    headers = {str(k).lower(): str(v) for k, v in exc.headers.items()}
            except Exception:
                headers = {}
            return int(exc.code), headers, body
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        return 200, headers, text

    return poll


def _poll_handle_loop(url: str, poll_fn, poll_timeout: float, retry_seconds: float,
                      stop_event: threading.Event,
                      events: "queue.Queue[Tuple[int, Dict[str, Any]]]",
                      tracked: Set[str], tracked_lock: threading.Lock) -> None:
    trouble_since: Optional[float] = None
    trouble_payload: Dict[str, Any] = {"state": "error", "wait_url": url, "detail": "hub unreachable"}

    def enter_trouble(payload: Dict[str, Any], wait_seconds: float) -> bool:
        nonlocal trouble_since, trouble_payload
        now = time.monotonic()
        if trouble_since is None:
            trouble_since = now
        trouble_payload = payload
        remaining = retry_seconds - (now - trouble_since)
        if remaining <= 0:
            return True
        stop_event.wait(max(0.01, min(wait_seconds, remaining)))
        return False

    while not stop_event.is_set():
        started = time.monotonic()
        try:
            status, headers, body = poll_fn(url, poll_timeout, stop_event)
        except _StoppedPoll:
            return
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if stop_event.is_set():
                return
            payload = {"state": "error", "wait_url": url,
                       "detail": f"hub unreachable or not answering JSON: {exc}"}
            if enter_trouble(payload, 5.0):
                events.put((EXIT_ERROR, trouble_payload))
                return
            continue
        except Exception as exc:
            if stop_event.is_set():
                return
            events.put((EXIT_ERROR, {
                "state": "error", "wait_url": url,
                "detail": f"{type(exc).__name__}: {exc}",
            }))
            return
        if stop_event.is_set():
            return
        if status in RETRYABLE_HTTP_STATUSES:
            payload = {"state": "error", "wait_url": url, "http_status": status,
                       "detail": body[:2000]}
            if enter_trouble(payload, _retry_after_from_headers(headers)):
                events.put((EXIT_ERROR, trouble_payload))
                return
            continue
        if not (200 <= status < 300):
            events.put((EXIT_ERROR, {
                "state": "error", "wait_url": url, "http_status": status, "detail": body[:2000],
            }))
            return
        try:
            payload = json.loads(body)
        except ValueError as exc:
            trouble = {"state": "error", "wait_url": url,
                       "detail": f"hub unreachable or not answering JSON: {exc}"}
            if enter_trouble(trouble, 5.0):
                events.put((EXIT_ERROR, trouble_payload))
                return
            continue
        if not isinstance(payload, dict):
            trouble = {"state": "error", "wait_url": url,
                       "detail": f"expected a JSON object, got {type(payload).__name__}"}
            if enter_trouble(trouble, 5.0):
                events.put((EXIT_ERROR, trouble_payload))
                return
            continue
        if payload.get("state") == "superseded":
            detail = payload.get("detail") or "hub restarted while this wait was held (superseded)"
            if enter_trouble({"state": "error", "wait_url": url, "detail": detail},
                             SUPERSEDED_BACKOFF_SEC):
                events.put((EXIT_ERROR, trouble_payload))
                return
            continue
        trouble_since = None
        if payload.get("state") != "waiting":
            payload.setdefault("wait_url", url)
            events.put((EXIT_SETTLED, payload))
            return
        discovered = extract_sessions_from_payload(payload)
        if discovered:
            with tracked_lock:
                tracked.update(discovered)
        if time.monotonic() - started < 0.02:
            stop_event.wait(0.02)


def _terminate_process(proc: Any) -> None:
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=1.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
    for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


def _run_watch_cmd(cmd: str, stop_event: threading.Event,
                   timeout: float = WATCH_CMD_TIMEOUT_SECONDS
                   ) -> Optional[Tuple[int, str, str]]:
    """Run one hidden probe command; return (rc, stdout, stderr), or None if stopped/timed out."""
    try:
        proc = subprocess.Popen(
            cmd, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            **hidden_window_kwargs(),
        )
    except Exception:
        return None
    deadline = time.monotonic() + max(0.01, timeout)
    try:
        while True:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5.0)
                return int(proc.returncode), out or "", err or ""
            if stop_event.is_set() or time.monotonic() >= deadline:
                _terminate_process(proc)
                return None
            stop_event.wait(0.05)
    except Exception:
        _terminate_process(proc)
        return None


def _watch_paths_loop(watch_absent: List[str], watch_exists: List[str],
                      poll_interval: float, stop_event: threading.Event,
                      events: "queue.Queue[Tuple[int, Dict[str, Any]]]") -> None:
    interval = max(0.01, poll_interval)
    while not stop_event.is_set():
        for path in watch_absent:
            if not os.path.exists(path):
                events.put((EXIT_SETTLED, {"state": "blocker_cleared",
                                           "kind": "path_absent", "path": path}))
                return
        for path in watch_exists:
            if os.path.exists(path):
                events.put((EXIT_SETTLED, {"state": "blocker_cleared",
                                           "kind": "path_exists", "path": path}))
                return
        stop_event.wait(interval)


def _watch_cmd_loop(cmd: str, poll_interval: float, stop_event: threading.Event,
                    events: "queue.Queue[Tuple[int, Dict[str, Any]]]") -> None:
    interval = max(0.01, poll_interval)
    while not stop_event.is_set():
        result = _run_watch_cmd(cmd, stop_event)
        if stop_event.is_set():
            return
        if result is not None:
            returncode, out, _err = result
            if returncode == 0:
                events.put((EXIT_SETTLED, {
                    "state": "blocker_cleared", "kind": "cmd_zero", "cmd": cmd,
                    "stdout": (out or "").strip()[:500],
                }))
                return
        stop_event.wait(interval)


def run_smart_wait(hub_base: str, wait_urls: List[str], *,
                   watch_absent: Optional[List[str]] = None,
                   watch_exists: Optional[List[str]] = None,
                   watch_cmds: Optional[List[str]] = None,
                   tracked_sessions: Optional[Iterable[str]] = None,
                   slice_seconds: float = DEFAULT_SLICE_SECONDS,
                   liveness_interval: Optional[float] = None,
                   stall_seconds: float = DEFAULT_STALL_SECONDS,
                   hard_cap_seconds: float = DEFAULT_HARD_CAP_SECONDS,
                   poll_seconds: float = DEFAULT_POLL_SECONDS,
                   retry_seconds: float = 300.0,
                   watch_poll_seconds: float = DEFAULT_WATCH_POLL_SECONDS,
                   opener: Optional[Any] = None,
                   clock=time.monotonic) -> Tuple[int, Dict[str, Any]]:
    """Concurrent handles + blocker watches with internal re-wait and liveness protection."""
    wait_urls = list(dict.fromkeys(str(url) for url in wait_urls if str(url)))
    watch_absent = list(watch_absent or [])
    watch_exists = list(watch_exists or [])
    watch_cmds = list(watch_cmds or [])
    if not wait_urls and not (watch_absent or watch_exists or watch_cmds):
        return EXIT_ERROR, {"state": "error", "detail": "no wait targets or blocker watchers"}

    handles = {handle for handle in (wait_handle_from_url(u) for u in wait_urls) if handle}
    stop_event = threading.Event()
    events: "queue.Queue[Tuple[int, Dict[str, Any]]]" = queue.Queue()
    registry = _ConnectionRegistry()
    tracked_lock = threading.Lock()
    tracked: Set[str] = {str(sid) for sid in (tracked_sessions or []) if str(sid)}
    threads: List[threading.Thread] = []

    custom_poll = _opener_poll_fn(opener)

    def poll_fn(url: str, timeout: float, stop: threading.Event) -> Tuple[int, Dict[str, str], str]:
        if custom_poll is not None:
            return custom_poll(url, timeout, stop)
        return _http_poll_once(url, timeout, registry, stop)

    poll_cap = max(0.1, min(POLL_TIMEOUT_MAX, poll_seconds))
    for index, url in enumerate(wait_urls):
        thread = threading.Thread(
            target=_poll_handle_loop, name=f"hub-wait-poll-{index}", daemon=True,
            args=(url, poll_fn, poll_cap, max(0.0, retry_seconds), stop_event, events,
                  tracked, tracked_lock))
        thread.start()
        threads.append(thread)
    if watch_absent or watch_exists:
        thread = threading.Thread(
            target=_watch_paths_loop, name="hub-wait-path", daemon=True,
            args=(watch_absent, watch_exists, watch_poll_seconds, stop_event, events))
        thread.start()
        threads.append(thread)
    for index, cmd in enumerate(watch_cmds):
        thread = threading.Thread(
            target=_watch_cmd_loop, name=f"hub-wait-cmd-{index}", daemon=True,
            args=(cmd, watch_poll_seconds, stop_event, events))
        thread.start()
        threads.append(thread)

    def stop_all() -> None:
        stop_event.set()
        registry.close_all()
        for thread in threads:
            thread.join(timeout=2.0)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=1.0)

    start_ts = clock()
    interval = max(0.05, liveness_interval if liveness_interval is not None else slice_seconds)
    hard_cap = max(0.05, hard_cap_seconds)
    stall_threshold = max(0.0, stall_seconds)
    if stall_threshold > 0:
        interval = min(interval, max(0.05, stall_threshold))
    last_progress_ts = start_ts
    prev_fp: Optional[Tuple[Tuple[Any, ...], ...]] = None

    session_opener = opener if custom_poll is not None else None
    if wait_urls and custom_poll is None:
        with tracked_lock:
            initial_ids = set(tracked)
        ok, snaps, discovered = fetch_session_snapshots(
            hub_base, initial_ids, handles, opener=session_opener)
        if discovered:
            with tracked_lock:
                tracked.update(discovered)
        if ok and snaps:
            prev_fp = session_fingerprint(snaps)

    next_liveness_ts = start_ts + interval

    def liveness_check(now: float) -> Optional[Tuple[int, Dict[str, Any]]]:
        nonlocal prev_fp, last_progress_ts
        with tracked_lock:
            cur_tracked = set(tracked)
        ok, snaps, discovered = fetch_session_snapshots(
            hub_base, cur_tracked, handles, opener=session_opener)
        if discovered:
            with tracked_lock:
                tracked.update(discovered)
        if not ok:
            return None
        fp = session_fingerprint(snaps)
        stalled_for = now - last_progress_ts
        if snaps:
            if prev_fp is None or fp != prev_fp:
                prev_fp = fp
                last_progress_ts = now
                return None
            if stalled_for >= stall_threshold:
                return EXIT_STALL, {
                    "state": "stall_detected",
                    "stalled_seconds": round(stalled_for, 1),
                    "stall_threshold_seconds": stall_seconds,
                    "elapsed_seconds": round(now - start_ts, 1),
                    "wait_urls": wait_urls,
                    "tracked_sessions": snaps,
                }
            return None
        if cur_tracked and prev_fp:
            prev_fp = fp
            last_progress_ts = now
            return None
        if cur_tracked and stalled_for >= stall_threshold:
            return EXIT_STALL, {
                "state": "stall_detected",
                "stalled_seconds": round(stalled_for, 1),
                "stall_threshold_seconds": stall_seconds,
                "elapsed_seconds": round(now - start_ts, 1),
                "wait_urls": wait_urls,
                "tracked_sessions": snaps,
            }
        return None

    def finish(rc: int, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        enriched = dict(payload)
        enriched.setdefault("elapsed_seconds", round(max(0.0, clock() - start_ts), 1))
        if enriched.get("state") == "blocker_cleared":
            if wait_urls:
                enriched["other_wait_urls"] = list(wait_urls)
        elif len(wait_urls) > 1:
            settled_url = enriched.get("wait_url")
            enriched["other_wait_urls"] = [url for url in wait_urls if url != settled_url]
        return rc, enriched

    def take_event_nowait() -> Optional[Tuple[int, Dict[str, Any]]]:
        try:
            return events.get_nowait()
        except queue.Empty:
            return None

    try:
        while True:
            ready = take_event_nowait()
            if ready is not None:
                stop_all()
                return finish(ready[0], ready[1])
            now = clock()
            elapsed = now - start_ts
            if elapsed >= hard_cap:
                ready = take_event_nowait()
                if ready is not None:
                    stop_all()
                    return finish(ready[0], ready[1])
                stop_all()
                final_snaps: Dict[str, Dict[str, Any]] = {}
                if wait_urls:
                    with tracked_lock:
                        cur_tracked = set(tracked)
                    ok, snaps, _discovered = fetch_session_snapshots(
                        hub_base, cur_tracked, handles, opener=session_opener)
                    if ok:
                        final_snaps = snaps
                return EXIT_HARD_CAP, {
                    "state": "hard_cap_reached",
                    "elapsed_seconds": round(elapsed, 1),
                    "hard_cap_seconds": hard_cap_seconds,
                    "wait_urls": wait_urls,
                    "tracked_sessions": final_snaps,
                }
            if wait_urls and now >= next_liveness_ts:
                next_liveness_ts = now + interval
                check = liveness_check(now)
                if check is not None:
                    ready = take_event_nowait()
                    if ready is not None:
                        stop_all()
                        return finish(ready[0], ready[1])
                    stop_all()
                    return check
                continue
            timeout = max(0.01, hard_cap - elapsed)
            if wait_urls:
                timeout = min(timeout, max(0.01, next_liveness_ts - now))
            try:
                rc, payload = events.get(timeout=timeout)
            except queue.Empty:
                continue
            stop_all()
            return finish(rc, payload)
    finally:
        stop_all()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def normalize_item(raw: Any) -> Dict[str, Any]:
    """One answer, validated: a non-empty session_id and request_id plus one answer field."""
    if not isinstance(raw, dict):
        raise ValueError("each response must be a JSON object")
    session_id = str(raw.get("session_id") or "").strip()
    request_id = str(raw.get("request_id") or "").strip()
    if not session_id:
        raise ValueError("session_id is required on every response")
    if not request_id:
        raise ValueError("request_id is required on every response")
    item: Dict[str, Any] = {"session_id": session_id, "request_id": request_id}
    for key in RESPOND_KEYS + PRINCIPLE_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        if key == "option_index":
            if isinstance(value, bool):
                raise ValueError("option_index must be an integer")
            try:
                item[key] = int(value)
            except (TypeError, ValueError):
                raise ValueError("option_index must be an integer")
            continue
        if key in BOOLEAN_KEYS:
            # JSON booleans, plus the strings a shell passes: "1"/"true"/"yes" mean on.
            if isinstance(value, bool):
                item[key] = value
            else:
                text = str(value).strip().lower()
                if text in ("1", "true", "yes", "on"):
                    item[key] = True
                elif text in ("0", "false", "no", "off", ""):
                    item[key] = False
                else:
                    raise ValueError(f"{key} must be a boolean")
            continue
        text = str(value)
        if key == "decision" and not text.strip():
            raise ValueError("decision must be a non-empty string")
        item[key] = text
    if not any(key in item for key in RESPOND_KEYS):
        raise ValueError("each response needs at least one of decision, option_index, answer, custom_input or deny_reason")
    return item


def parse_respond_payload(text: str) -> List[Dict[str, Any]]:
    """Accept a single object, a list of objects, or {"responses": [...]} (at most 50)."""
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"respond JSON is not valid JSON: {exc}")
    if isinstance(payload, dict) and "responses" in payload:
        entries = payload["responses"]
        if not isinstance(entries, list):
            raise ValueError('"responses" must be a list of objects')
    elif isinstance(payload, dict):
        entries = [payload]
    elif isinstance(payload, list):
        entries = payload
    else:
        raise ValueError('respond JSON must be an object, a list of objects, or {"responses": [...]}')
    if not entries:
        raise ValueError("no responses were given")
    if len(entries) > MAX_RESPONSES:
        raise ValueError(f"at most {MAX_RESPONSES} responses may be submitted at once")
    return [normalize_item(entry) for entry in entries]


def read_respond_file(path: str) -> str:
    """Read the JSON file, or stdin for "-" (UTF-8 either way)."""
    if path == "-":
        return sys.stdin.read()
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def resolve_hub_base(args: argparse.Namespace) -> str:
    """--hub wins; else the hub the first positional wait_url came from; else the loopback default."""
    if args.hub:
        return str(args.hub).rstrip("/") or DEFAULT_HUB
    targets = list(getattr(args, "targets", None) or [])
    legacy_target = getattr(args, "target", None)
    if legacy_target and legacy_target not in targets:
        targets.append(legacy_target)
    for target in targets:
        target = str(target or "").strip()
        if target.startswith(("http://", "https://")):
            parts = urllib.parse.urlsplit(target)
            if parts.scheme and parts.netloc:
                return f"{parts.scheme}://{parts.netloc}"
    return DEFAULT_HUB


def parse_tracked_sessions(args: argparse.Namespace) -> List[str]:
    found: List[str] = []
    for raw in getattr(args, "sessions", None) or []:
        for item in str(raw).split(","):
            item = item.strip()
            if item and item not in found:
                found.append(item)
    return found


def build_respond_items(args: argparse.Namespace) -> List[Dict[str, Any]]:
    """Turn the flags into validated answers; [] means wait-only mode."""
    single_flags = {"--request-id": args.request_id, "--decision": args.decision,
                    "--option-index": args.option_index, "--answer": args.answer,
                    "--custom-input": args.custom_input, "--deny-reason": args.deny_reason,
                    "--approval-principle": args.approval_principle}
    file_mode = args.respond_file is not None
    json_mode = args.respond_json is not None
    if file_mode and json_mode:
        raise ValueError("use either --respond-file or --respond-json, not both")
    if args.respond_session is not None:
        if file_mode or json_mode:
            raise ValueError("--respond-session cannot be combined with --respond-file or --respond-json")
        return [normalize_item({
            "session_id": args.respond_session, "request_id": args.request_id,
            "decision": args.decision, "option_index": args.option_index,
            "answer": args.answer, "custom_input": args.custom_input,
            "deny_reason": args.deny_reason,
            "approval_principle": args.approval_principle,
            "principle_one_off": args.principle_one_off if args.principle_one_off else None,
            "principle_group_scope": args.principle_group_scope if args.principle_group_scope else None,
        })]
    used = [name for name, value in single_flags.items() if value is not None]
    if used:
        raise ValueError(f"{', '.join(used)} need --respond-session")
    if json_mode:
        return parse_respond_payload(args.respond_json)
    if file_mode:
        return parse_respond_payload(read_respond_file(args.respond_file))
    return []


def _emit(payload: Dict[str, Any]) -> None:
    # A Windows console code page cannot carry every character an answer may hold.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))


def main_parser() -> argparse.ArgumentParser:
    """The one parser `main` uses; tests parse the same flags without running the command."""
    parser = argparse.ArgumentParser(
        description="Wait on Agent Hub wait_url(s) or external blockers, optionally answering open "
                    "requests first.")
    parser.add_argument("targets", nargs="*", metavar="wait_url",
                        help="one or more wait_urls or wh_... handles")
    parser.add_argument("--max-seconds", type=float, default=None,
                        help="legacy single-window cap: exit 2 still waiting (also signed by "
                             "--no-auto-rewait; default auto mode re-waits internally)")
    parser.add_argument("--no-auto-rewait", action="store_true",
                        help="legacy single-window mode: exit 2 when --max-seconds (or 3000 s) passes")
    parser.add_argument("--auto-rewait", action="store_true",
                        help="force internal re-wait even when --max-seconds is given")
    parser.add_argument("--slice-seconds", type=float, default=DEFAULT_SLICE_SECONDS,
                        help="auto mode: internal re-wait slice and liveness check cadence in seconds "
                             f"(default {DEFAULT_SLICE_SECONDS:g})")
    parser.add_argument("--liveness-interval", type=float, default=None,
                        help="auto mode: seconds between session liveness checks (default: --slice-seconds)")
    parser.add_argument("--stall-seconds", type=float, default=DEFAULT_STALL_SECONDS,
                        help="auto mode: exit 4 stall_detected after N seconds without session progress "
                             f"(default {DEFAULT_STALL_SECONDS:g})")
    parser.add_argument("--hard-cap-seconds", type=float, default=DEFAULT_HARD_CAP_SECONDS,
                        help="auto mode: exit 5 hard_cap_reached after N total seconds "
                             f"(default {DEFAULT_HARD_CAP_SECONDS:g})")
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS,
                        help="auto mode: long-poll timeout per GET (default 30, max 300)")
    parser.add_argument("--retry-seconds", type=float, default=300.0,
                        help="how long a refused or restarting hub is retried before exit 3 (default 300)")
    parser.add_argument("--sessions", action="append", default=None, metavar="ID[,ID...]",
                        help="comma-separated session ids to track for liveness stalls (repeatable; "
                             "default: discovered from handles/sessions)")
    parser.add_argument("--watch-absent", action="append", default=[], metavar="PATH",
                        help="wake with blocker_cleared when this lock/path disappears (repeatable)")
    parser.add_argument("--watch-exists", action="append", default=[], metavar="PATH",
                        help="wake with blocker_cleared when this file/path appears (repeatable)")
    parser.add_argument("--watch-cmd", action="append", default=[], metavar="CMD",
                        help="wake with blocker_cleared when this shell command returns 0 (repeatable)")
    parser.add_argument("--watch-poll-seconds", type=float, default=DEFAULT_WATCH_POLL_SECONDS,
                        help="blocker watch check interval in seconds (default 10)")
    parser.add_argument("--hub", default=None,
                        help=f"hub base URL for a bare handle ({DEFAULT_HUB}; default: from the target URL)")
    parser.add_argument("--respond-session", default=None,
                        help="session id to answer; posts to /api/sessions/<id>/respond, then waits")
    parser.add_argument("--request-id", default=None, help="request_id of the ask being answered")
    parser.add_argument("--decision", default=None,
                        help="approve, approve_session, deny (or any decision the hub accepts)")
    parser.add_argument("--option-index", type=int, default=None, help="1-based option to choose")
    parser.add_argument("--answer", default=None, help="free-text answer")
    parser.add_argument("--custom-input", default=None, help="free text beside a decision")
    parser.add_argument("--deny-reason", default=None,
                        help="mandatory concrete rejection reason when denying an approval "
                             "(auto-sent to the worker after denying so it continues working)")
    parser.add_argument("--approval-principle", default=None,
                        help="one-sentence allow/forbid principle guiding auto-approval on a "
                             "reviewer escalation (required for both approve and deny)")
    parser.add_argument("--principle-one-off", action="store_true",
                        help="store the principle as audit history only, never apply it")
    parser.add_argument("--principle-group-scope", action="store_true",
                        help="share the principle with this session's group")
    parser.add_argument("--respond-file", default=None,
                        help='JSON file of answers ("-" reads stdin): an object, a list, or {"responses": [...]}')
    parser.add_argument("--respond-json", default=None, help="JSON string of answers, same shapes as the file")
    return parser


def _run_legacy(args: argparse.Namespace, hub_base: str, items: List[Dict[str, Any]],
                targets: List[str]) -> int:
    """Pre-auto behaviour: one bounded window, exit 2 when it passes still waiting."""
    max_seconds = max(1.0, args.max_seconds if args.max_seconds is not None else 3000.0)
    retry_seconds = max(0.0, args.retry_seconds)
    if items:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            code, payload = respond_and_wait(opener, hub_base, items,
                                             target=targets[0] if targets else None,
                                             max_seconds=max_seconds, retry_seconds=retry_seconds)
        except ValueError as exc:
            _emit({"state": "respond_error", "detail": str(exc), "responses": [], "wait_urls": []})
            return EXIT_ERROR
        _emit(payload)
        return code
    if not targets:
        _emit({"state": "error",
               "detail": "a wait_url (or wh_... handle) is required, or pass --respond-session, "
                         "--respond-file or --respond-json"})
        return EXIT_ERROR
    try:
        url = resolve_wait_url(targets[0], hub_base)
    except ValueError as exc:
        _emit({"state": "error", "detail": str(exc)})
        return EXIT_ERROR
    code, payload = wait_until_settled(url, max_seconds, retry_seconds)
    _emit(payload)
    return code


def _run_smart(args: argparse.Namespace, hub_base: str, items: List[Dict[str, Any]],
               targets: List[str], watch_absent: List[str], watch_exists: List[str],
               watch_cmds: List[str]) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    tracked = parse_tracked_sessions(args)
    wait_urls: List[str] = []
    if items:
        terminal, wait_urls, outcomes = _resolve_respond_wait(opener, hub_base, items, targets)
        if terminal is not None:
            code, payload = terminal
            _emit(payload)
            return code
        for outcome in outcomes:
            session_id = outcome.get("session_id")
            if session_id and str(session_id) not in tracked:
                tracked.append(str(session_id))
    else:
        for target in targets:
            try:
                wait_urls.append(resolve_wait_url(target, hub_base))
            except ValueError as exc:
                _emit({"state": "error", "detail": str(exc)})
                return EXIT_ERROR
        if not wait_urls and not (watch_absent or watch_exists or watch_cmds):
            _emit({"state": "error",
                   "detail": "a wait_url (or wh_... handle) is required, or pass --respond-session, "
                             "--respond-file or --respond-json, or a --watch-* condition"})
            return EXIT_ERROR
    code, payload = run_smart_wait(
        hub_base, wait_urls,
        watch_absent=watch_absent,
        watch_exists=watch_exists,
        watch_cmds=watch_cmds,
        tracked_sessions=tracked,
        slice_seconds=args.slice_seconds,
        liveness_interval=args.liveness_interval,
        stall_seconds=args.stall_seconds,
        hard_cap_seconds=args.hard_cap_seconds,
        poll_seconds=args.poll_seconds,
        retry_seconds=args.retry_seconds,
        watch_poll_seconds=args.watch_poll_seconds,
        opener=opener,
    )
    _emit(payload)
    return code


def main(argv=None) -> int:
    args = main_parser().parse_args(argv)
    hub_base = resolve_hub_base(args)
    try:
        items = build_respond_items(args)
    except (ValueError, OSError) as exc:
        _emit({"state": "error", "detail": str(exc)})
        return EXIT_ERROR
    targets = [str(target) for target in (args.targets or [])]
    watch_absent = list(args.watch_absent or [])
    watch_exists = list(args.watch_exists or [])
    watch_cmds = list(args.watch_cmd or [])
    has_blockers = bool(watch_absent or watch_exists or watch_cmds)
    legacy = bool(args.no_auto_rewait or (args.max_seconds is not None and not args.auto_rewait))
    if legacy and not has_blockers and len(targets) <= 1:
        return _run_legacy(args, hub_base, items, targets)
    return _run_smart(args, hub_base, items, targets, watch_absent, watch_exists, watch_cmds)


if __name__ == "__main__":
    sys.exit(main())
