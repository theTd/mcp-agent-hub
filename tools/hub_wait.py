"""Wait on an Agent Hub wait_url until it reports something other than ``waiting``.

Two modes, one command:

  wait only:        python hub_wait.py <wait_url | wh_handle> [--max-seconds N] [--retry-seconds N] [--hub URL]
  respond then wait: python hub_wait.py --respond-session <sid> --request-id <rid> --decision approve
                    [--approval-principle "只放行本仓库内的 git 与 pytest"]

An escalated request (`principle_required: true` in the ask entry) is refused without
`--approval-principle`: the hub answers `{"error": "principle_required", "message": ...}` and no key
is pressed, so the wait ends at state=respond_error with that body under `responses[].error`. A
`--decision deny` never needs one.

Run it as one background command after spawn / send / resume / respond:
  exit 0  the hub answered ask, undelivered, done or failed; the JSON is printed on stdout
          (also when every answer landed but they belong to several wait handles:
           state=responded_multiple_handles lists each wait_url to wait on separately)
  exit 2  --max-seconds passed while still waiting (the last waiting JSON is printed);
          use the cap as a heartbeat and start the command again
  exit 3  the hub refused the handle (HTTP error) or stayed unreachable for --retry-seconds;
          the error is printed as JSON {"state": "error", ...}.  In respond-and-wait mode the same
          exit means one or more answers failed: state=respond_error, and the waiter was NOT
          started, so nothing is lost by reading `responses` before deciding what to send again.
A refused or cut connection (hub restarting), or an answer that is not a JSON object, is
retried for up to --retry-seconds; wait handles survive a hub restart. So are the answers a
restarting hub gives on purpose: HTTP 429/502/503/504, and a 200 whose state is ``superseded``
(a long poll that lost its lease when the hub went down). Both are retried inside the same
``--retry-seconds`` budget instead of ending the wait with a failure the parent would act on.

Respond-and-wait posts each answer, checks the receipt, and only then waits on the wait_url the
receipt confirmed: answering a request and re-arming the waiter stay one turn, and a failed post
never leaves a waiter running on a handle nobody confirmed.  A responder is never replayed: an
HTTP error, a refused connection or a cut mid-flight is reported as it is (``ambiguous`` says
whether the hub may have applied it).
Standard library only, so any Python 3.8+ runs it; proxies are bypassed because the hub listens
on loopback.
"""
from __future__ import annotations

import argparse
import http.client
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_HUB = "http://127.0.0.1:4444"
POLL_TIMEOUT_MAX = 300.0
EXIT_SETTLED, EXIT_TIMEOUT, EXIT_ERROR = 0, 2, 3
# A hub that is shutting down for a restart, is restarting, or is shedding load: none of these is
# the answer to the wait, so each one is retried rather than reported as a failure.
RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})
RETRY_AFTER_CAP_SEC = 5.0
SUPERSEDED_BACKOFF_SEC = 0.75
HTTP_BACKOFF_SEC = 1.0
# respond_to_subagents accepts at most this many entries in one call; the CLI mirrors the cap.
MAX_RESPONSES = 50
RESPOND_KEYS = ("decision", "option_index", "answer", "custom_input")
# A parent answering a reviewer escalation has to say what it vouches for. The keys travel only
# when given, so an ordinary approval's payload is byte-for-byte what it was before; the request
# itself carries `agent_entry`, which is what makes the hub enforce the principle.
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


def respond_and_wait(opener: urllib.request.OpenerDirector, hub_base: str,
                     items: List[Dict[str, Any]], target: Optional[str] = None,
                     max_seconds: float = 3000.0, retry_seconds: float = 300.0,
                     clock=time.monotonic, sleep=time.sleep) -> Tuple[int, Dict[str, Any]]:
    """Answer sequentially, then wait on the confirmed handle; return (exit_code, payload)."""
    batch = submit_responses(opener, hub_base, items)
    outcomes = batch["responses"]
    wait_handles = batch["wait_handles"]
    wait_urls = batch["wait_urls"]
    if any(not outcome.get("ok") for outcome in outcomes):
        # No waiter: a handle nobody confirmed must not be polled, and the caller reads every
        # receipt (including the ambiguous ones it must not resend) before deciding.
        return EXIT_ERROR, {
            "state": "respond_error",
            "detail": "one or more respond calls failed; waiter was not started",
            "responses": outcomes,
            "wait_handles": wait_handles,
            "wait_urls": wait_urls,
        }
    if len(wait_urls) > 1:
        # One command cannot hold several long polls; report every handle instead of dropping one.
        return EXIT_SETTLED, {
            "state": "responded_multiple_handles",
            "detail": "all responses succeeded across multiple wait handles; wait on each wait_url separately",
            "responses": outcomes,
            "wait_handles": wait_handles,
            "wait_urls": wait_urls,
        }
    if len(wait_urls) == 1:
        return wait_until_settled(wait_urls[0], max_seconds, retry_seconds,
                                  opener=opener, clock=clock, sleep=sleep)
    if target:
        try:
            url = resolve_wait_url(target, hub_base)
        except ValueError as exc:
            return EXIT_ERROR, {
                "state": "respond_error",
                "detail": str(exc),
                "responses": outcomes,
                "wait_handles": [],
                "wait_urls": [],
            }
        return wait_until_settled(url, max_seconds, retry_seconds,
                                  opener=opener, clock=clock, sleep=sleep)
    return EXIT_ERROR, {
        "state": "respond_error",
        "detail": "respond succeeded but returned no wait_url",
        "responses": outcomes,
        "wait_handles": [],
        "wait_urls": [],
    }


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
        raise ValueError("each response needs at least one of decision, option_index, answer or custom_input")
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
    """--hub wins; else the hub the positional wait_url came from; else the loopback default."""
    if args.hub:
        return str(args.hub).rstrip("/") or DEFAULT_HUB
    target = (args.target or "").strip()
    if target.startswith(("http://", "https://")):
        parts = urllib.parse.urlsplit(target)
        return f"{parts.scheme}://{parts.netloc}"
    return DEFAULT_HUB


def build_respond_items(args: argparse.Namespace) -> List[Dict[str, Any]]:
    """Turn the flags into validated answers; [] means wait-only mode."""
    single_flags = {"--request-id": args.request_id, "--decision": args.decision,
                    "--option-index": args.option_index, "--answer": args.answer,
                    "--custom-input": args.custom_input,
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
        description="Wait on an Agent Hub wait_url, optionally answering open requests first.")
    parser.add_argument("target", nargs="?", default=None,
                        help="wait_url, or a wh_... handle (required when no --respond-* is given)")
    parser.add_argument("--max-seconds", type=float, default=3000.0,
                        help="give up after this long and exit 2 (default 3000 = 50 min)")
    parser.add_argument("--retry-seconds", type=float, default=300.0,
                        help="how long a refused or restarting hub is retried before exit 3 (default 300)")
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
    parser.add_argument("--approval-principle", default=None,
                        help="why you vouch for an approval the reviewer escalated (required then)")
    parser.add_argument("--principle-one-off", action="store_true",
                        help="store the principle as audit history only, never apply it")
    parser.add_argument("--principle-group-scope", action="store_true",
                        help="share the principle with this session's group")
    parser.add_argument("--respond-file", default=None,
                        help='JSON file of answers ("-" reads stdin): an object, a list, or {"responses": [...]}')
    parser.add_argument("--respond-json", default=None, help="JSON string of answers, same shapes as the file")
    return parser


def main(argv=None) -> int:
    args = main_parser().parse_args(argv)
    hub_base = resolve_hub_base(args)
    try:
        items = build_respond_items(args)
    except (ValueError, OSError) as exc:
        _emit({"state": "error", "detail": str(exc)})
        return EXIT_ERROR
    max_seconds = max(1.0, args.max_seconds)
    retry_seconds = max(0.0, args.retry_seconds)
    if items:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            code, payload = respond_and_wait(opener, hub_base, items, target=args.target,
                                             max_seconds=max_seconds, retry_seconds=retry_seconds)
        except ValueError as exc:
            _emit({"state": "respond_error", "detail": str(exc), "responses": [], "wait_urls": []})
            return EXIT_ERROR
        _emit(payload)
        return code
    if not args.target:
        _emit({"state": "error",
               "detail": "a wait_url (or wh_... handle) is required, or pass --respond-session, "
                         "--respond-file or --respond-json"})
        return EXIT_ERROR
    try:
        url = resolve_wait_url(args.target, hub_base)
    except ValueError as exc:
        _emit({"state": "error", "detail": str(exc)})
        return EXIT_ERROR
    code, payload = wait_until_settled(url, max_seconds, retry_seconds)
    _emit(payload)
    return code


if __name__ == "__main__":
    sys.exit(main())
