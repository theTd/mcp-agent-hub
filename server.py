import asyncio
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import re
import signal
import tempfile
import time
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional, Union
from collections.abc import Mapping

from pydantic import BaseModel, BeforeValidator, ConfigDict, StrictBool, StrictInt, field_validator, model_validator

from contextlib import AsyncExitStack, asynccontextmanager
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from starlette.datastructures import Headers, MutableHeaders, QueryParams
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Message, Receive, Scope, Send
import fastmcp
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp.utilities.logging import configure_logging as configure_fastmcp_logging
import uvicorn

from concurrency_policy import CapacityError, ConcurrencyValidationError
from cwd_git_status import GitIdentityCache
from desktop_theme_bridge import DesktopThemeBridge
from desktop_update_bridge import (
    DESKTOP_APP_REQUEST_PATH,
    DESKTOP_UPDATE_STATUS_PATHS,
    DESKTOP_UPDATE_WRITE_PATHS,
    DesktopUpdateBridge,
    _origin_key as _parse_http_origin,
)
from routing_critic import RoutingAuditRejected, project_review
from routing_critic_context import normalize_optional_text
from session_manager import (
    APPROVAL_DENY_DECISIONS,
    ApprovalDenyReasonRequired,
    ApprovalPrincipleRequired,
    HubSessionManager,
    LiveSessionCountChanged,
    MCP_CALLER_TOKEN_HEADER,
    ProfileExistsError,
    QueuedLaunch,
    SteerDelivery,
    SteerInteractionPending,
    DOUBAO_DEGRADED_WARNING_SUFFIX,
    console_spawned_by,
    default_profiles_path,
    extract_model_group,
    hub_api_base_url,
    hub_port,
    parent_turn_outcome_fields,
    turn_response_fields,
    resolve_session_approval_fields,
)
from transcript_feed import PROMPT_TEXT_LIMIT
from transcript_summarizer import sanitize_tui_screen_text
from mcp_session_pool import error_result as mcp_error_result
from hub_persistence import PersistenceUnavailable, snapshot_route
from loopback_request_guard import LoopbackRequestGuard as BaseLoopbackRequestGuard, _is_loopback
from routing_presets import PresetConflict, effective_route, visible_presets
from agent_guidance import SERVER_INSTRUCTIONS
from codex_daemon_client import daemon_protected_pids
from mcp_caller_identity import peer_pid, resolve_caller, same_caller
import windows_accept_guard
from windows_paths import windows_path_key
from hub_v2_reads import error as v2_error
import hub_v2_commands as v2_commands

BASE_DIR = Path(__file__).parent.resolve()
PROFILES_PATH = default_profiles_path(BASE_DIR)
STATIC_DIR = BASE_DIR / "static"
STATIC_INDEX = STATIC_DIR / "index.html"

HUB_VERSION = "1.3.7"
# Consume the owning desktop shell's handoff before starting discovery or any child process.
_HUB_SHUTDOWN_TOKEN = os.environ.pop("HUB_SHUTDOWN_TOKEN", "")
_HUB_API_V2_TOKENS = os.environ.pop("HUB_API_V2_TOKENS", "{}")
_DESKTOP_UPDATE_BRIDGE = DesktopUpdateBridge(
    os.environ.pop("HUB_UPDATE_DIR", ""),
    os.environ.pop("HUB_UPDATE_BRIDGE_ID", ""),
    HUB_VERSION,
)

_DESKTOP_THEME_BRIDGE = DesktopThemeBridge(os.environ.pop("HUB_DESKTOP_THEME_FILE", ""))

DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE_DIR).resolve()
hub = HubSessionManager(PROFILES_PATH, base_dir=BASE_DIR, data_dir=DATA_DIR)
git_identity_cache = GitIdentityCache(BASE_DIR)


# B11: discovery shells out to six CLIs, so it never runs on
# the event loop. Concurrent refreshes share one in-flight task, and a route that only needs the
# current data answers from the cache at once.
_refresh_task: Optional[asyncio.Task] = None
_refresh_lock: Optional[asyncio.Lock] = None


def _get_refresh_lock() -> asyncio.Lock:
    global _refresh_lock
    if _refresh_lock is None:
        _refresh_lock = asyncio.Lock()
    return _refresh_lock


def _load_profiles_from_cache_blocking() -> None:
    """Loads profiles off the event loop, using only the discovery cache (R3).

    If the cache is still empty the startup discovery thread is running: wait for it in this worker
    thread, never on the loop. `load_profiles(discovery=None)` would run discovery synchronously, which
    is exactly what made the first poll crawl.
    """
    discovery = hub.model_discovery.peek_cache()
    if discovery is None:
        hub.wait_for_discovery(180.0)
        discovery = hub.model_discovery.peek_cache()
        if discovery is None:
            # Still discovering; keep the state the last load produced instead of wiping it.
            return
    hub.load_profiles(refresh_discovery=False, discovery=discovery)


async def ensure_profiles_loaded(refresh_discovery: bool = False) -> None:
    """Refresh profiles in a worker thread (shared in-flight task per refresh)."""
    global _refresh_task
    if not refresh_discovery:
        await asyncio.to_thread(_load_profiles_from_cache_blocking)
        return

    async with _get_refresh_lock():
        task = _refresh_task
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(hub.load_profiles, True))
            _refresh_task = task
    try:
        await asyncio.shield(task)
    except Exception:
        # A failed refresh must not take the route down; the cached catalog still answers.
        pass
    if not hub.engines_catalog:
        await asyncio.to_thread(_load_profiles_from_cache_blocking)


async def profiles_payload() -> Dict[str, Any]:
    presets = visible_presets(hub.routing_presets)
    route = effective_route(presets)
    return {
        "presets": presets,
        "profiles": hub.profiles,
        "engines_catalog": hub.engines_catalog,
        "global_routing_instructions": route["instructions"],
        "subagent_idle_timeout_minutes": hub.subagent_idle_timeout_minutes,
        "routing_guide_markdown": _guide(route),
        "default_cwd": hub.hub_default_cwd(),
        "hub_port": hub_port(),
        # The console's cap widgets read `concurrency.config` / `concurrency.usage` from every
        # /api/profiles answer; one shared document keeps the boxes and the badges in step.
        "concurrency": hub.concurrency_payload(),
    }


def _concurrency_brief() -> Dict[str, Any]:
    """The concurrency document minus the per-ticket views, for the MCP profile bodies.

    A queued spawn's full view is large (it mirrors a session record), and a parent that wants one
    reads `list_active_sessions`. What a spawning parent needs here is the saved caps, the live
    limit/active/queued counts per engine and group, and how deep the queue is.
    """
    payload = hub.concurrency_payload()
    payload.pop("queued", None)
    return payload


def _capacity_error_text(exc: CapacityError, action: str) -> str:
    """One readable line plus the machine-readable capacity snapshot, for a ToolError."""
    return (
        f"{action}被并发上限拒绝：{exc}；容量详情："
        f"{json.dumps(exc.to_dict(), ensure_ascii=False)}"
    )


def _concurrency_bad_request(detail: str):
    """A rejected cap save. `detail` is what the console's fetch wrapper shows; `message` mirrors it
    for the callers that read that field, and `error` names the failure for the JS form."""
    return JSONResponse(
        {"ok": False, "error": "invalid_concurrency", "detail": detail, "message": detail},
        status_code=400,
    )


def bad_request(detail: str):
    return JSONResponse({"detail": detail}, status_code=400)


def not_found(detail: str):
    return JSONResponse({"detail": detail}, status_code=404)


def _session_can_receive(session) -> bool:
    """A live process can take the message; an ended one is resumed instead."""
    return session.is_process_alive()


INJECTION_PENDING_HINT = (
    "Text will be submitted once the TUI is ready and any earlier input has finished. "
    "Submission is still pending; inspect last_injection with get_subagent_status_and_trace."
)


def _sanitize_json_floats(value: Any) -> Any:
    """Replaces non-finite floats (NaN, Infinity, -Infinity) with None for strict RFC 8259 JSON compliance."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_floats(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_json_floats(v) for v in value]
    return value


def _injection_report(session, pending: bool = False, submit_id: Optional[str] = None) -> Dict[str, Any]:
    """W11: spawn/resume/send report the real injection, or say honestly that it is still pending.

    MCP callers receive the current injection record immediately. A TUI that is not ready leaves
    the record pending; HTTP poll reconciles the eventual outcome. The CALLER knows whether text
    was submitted in this call and whether it remains pending, so this helper must not guess it.
    K8 (fix 9d): with any record, the session's recent submit records (startup text, live messages,
    newest last) come along as recent_injections, so an earlier outcome stays visible.
    """
    injection = getattr(session, "last_injection", None)
    recent = list(getattr(session, "recent_injections", None) or [])
    if submit_id is not None:
        injection = next((item for item in reversed(recent) if item.get("submit_id") == submit_id), None)
        if not submit_id:
            return {"injection": "none", "last_injection": None}
    history = {"recent_injections": recent} if recent else {}
    if isinstance(injection, dict) and injection.get("pending"):
        # K6 (fix 9c): a live message is still being typed and proved in the background; the
        # record says so ("submitting") and its real outcome replaces it.
        return {"injection": "pending", "submit_id": injection.get("submit_id"), "last_injection": injection,
                "injection_hint": INJECTION_PENDING_HINT, **history}
    if isinstance(injection, dict) and injection:
        return {"injection": "recorded", "submit_id": injection.get("submit_id"), "last_injection": injection, **history}
    if pending:
        return {
            "injection": "pending",
            "last_injection": None,
            "injection_hint": INJECTION_PENDING_HINT,
        }
    return {"injection": "none", "last_injection": None}


async def _wait_contract(session_ids, *, turn_ids=None, existing_handle=None, mode="all_settled"):
    """Create or reuse the opaque parent wait handle for one session set."""
    if existing_handle:
        handle = existing_handle
    else:
        info = await hub.wait_inbox.ensure_for_sessions(session_ids, turn_ids, mode=mode)
        handle = info["wait_handle"]
    for sid in session_ids:
        session = hub.sessions.get(sid)
        if session is not None:
            session.wait_handle = handle
    return {
        "wait_handle": handle,
        "wait_url": f"{hub_api_base_url()}/api/wait/{handle}",
    }


async def _mcp_caller() -> Optional[Dict[str, Any]]:
    """The process, and the hub session, behind the current MCP request when the hub can tell.

    {"pid", "process", "hub_session_id", "hub_session_title"}; None for an in-process client or
    when the loopback connection's owner cannot be found.
    """
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    client, server = request.client, request.scope.get("server")
    if not client or not server:
        return None
    try:
        if not ip_address(client.host).is_loopback:
            return None
    except ValueError:
        return None

    headers = request.headers.getlist(MCP_CALLER_TOKEN_HEADER)
    if headers:
        token = headers[0] if len(headers) == 1 else ""
        owner = hub.resolve_mcp_caller_token(token)
        if owner is not None:
            try:
                pid = await asyncio.to_thread(peer_pid, client.host, client.port, int(server[1]))
            except (OSError, ValueError, AttributeError):
                pid = None
            # The incarnation might have exited or changed while we looked up the peer.
            if hub.resolve_mcp_caller_token(token) is owner:
                return {"pid": pid, "process": "codex-shared-daemon",
                        "hub_session_id": owner.session_id, "hub_session_title": owner.title,
                        "auth_source": "session_token"}
        return {"pid": None, "process": "", "hub_session_id": None, "shared_daemon": True,
                "auth_error": "invalid_or_revoked_token"}

    session_pids = {int(s.pid): sid for sid, s in hub.sessions.items() if getattr(s, "pid", None)}
    def resolve_peer():
        return resolve_caller(client.host, client.port, int(server[1]), session_pids,
                              protected_daemon_pids=daemon_protected_pids())
    caller = await asyncio.to_thread(resolve_peer)
    if caller and caller.get("hub_session_id"):
        owner = hub.sessions.get(str(caller["hub_session_id"]))
        caller["hub_session_title"] = owner.title if owner else None
    return caller


def _shared_caller_without_session(caller: Optional[Dict[str, Any]]) -> bool:
    return bool(caller and caller.get("shared_daemon") and not caller.get("hub_session_id"))


async def _spawn_caller() -> Optional[Dict[str, Any]]:
    caller = await _mcp_caller()
    return None if _shared_caller_without_session(caller) else caller


# Advisory only. Never infer a caller from an anonymous or shared connection.
_routing_reads = {}


def _routing_reader(caller):
    if not caller or _shared_caller_without_session(caller):
        return None
    return caller.get("hub_session_id") or caller.get("pid")


def _caller_route(caller, cwd=None):
    sid = (caller or {}).get("hub_session_id")
    parent = hub.sessions.get(sid) if sid else None
    return effective_route(hub.routing_presets, cwd or getattr(parent, "cwd", ""))


def _guide(route, brief=False):
    build = hub.build_routing_only_markdown if brief else hub.build_routing_guide_markdown
    if route["source"] == "global":
        return build()
    return build(instructions_override=route["instructions"])


def _route_key(route):
    return (route["revision"], route["id"], route["source"])


def _record_route(caller, cwd):
    route = _caller_route(caller, cwd)
    reader = _routing_reader(caller)
    if reader is not None:
        if len(_routing_reads) >= 4096:
            _routing_reads.pop(next(iter(_routing_reads)))
        _routing_reads[reader] = _route_key(route)
    return route


def _routing_notice(caller, cwd=None):
    last = _routing_reads.get(_routing_reader(caller))
    route = _caller_route(caller, cwd)
    if last is None or last == _route_key(route):
        return {}
    return {"routing_notice": "Routing changed since your last read. Re-read list_agent_profiles "
            "before the next dispatch. Do not resubmit this accepted request.",
            "routing_revision": route["revision"],
            "routing_preset_name": route["name"]}


def _recorded_caller(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The spawned_by a live session or a stored row keeps in its launch snapshot.

    Summary rows (list_persisted_sessions) carry it as spawned_by_caller instead of the snapshot.
    """
    if isinstance(record.get("spawned_by_caller"), dict):
        return record["spawned_by_caller"]
    snapshot = record.get("profile_snapshot")
    if isinstance(snapshot, str):
        try:
            snapshot = json.loads(snapshot) if snapshot else {}
        except ValueError:
            snapshot = {}
    caller = snapshot.get("spawned_by") if isinstance(snapshot, dict) else None
    return caller if isinstance(caller, dict) else None


def _spawned_by_view(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Who spawned a session, as list_active_sessions shows it."""
    caller = _recorded_caller(record)
    if caller is None:
        return None
    if caller.get("hub_session_id"):
        return {"session_id": caller["hub_session_id"], "title": caller.get("hub_session_title")}
    return {"process": caller.get("process"), "pid": caller.get("pid")}


def _decorate_model_label(item: Dict[str, Any]) -> None:
    """Add the display label for whatever model a row names; leave rows that name none alone.

    _decorate_sessions also receives non-session summaries: collect_and_terminate passes its
    `collected + skipped` list, and a skipped ticket is just {session_id, status, reason}. Such a
    row must not gain a null effective_model_label it never carried.
    """
    if "effective_model_label" in item or ("effective_model" not in item and "model" not in item):
        return
    item["effective_model_label"] = hub.model_display_name(
        item.get("engine"), item.get("effective_model") or item.get("model")
    )


def _console_persisted_row(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    if "spawned_by_caller" in item:
        item["spawned_by_caller"] = console_spawned_by(item["spawned_by_caller"])
    _decorate_model_label(item)
    return item


def _live_wait_handle(session) -> Optional[str]:
    """The wait handle the LIVE object of a session id carries.

    A Doubao auto-recovery replaces the session object under the same id, so the one a start/spawn
    tool still holds may be the abandoned predecessor (whose handle is already None). Reading the
    successor's handle -- with the prior one as the fallback -- keeps the URL a parent polls
    pointed at the turn it is really waiting on.
    """
    sid = str(getattr(session, "session_id", "") or "")
    live = hub.sessions.get(sid) if sid else None
    return getattr(live, "wait_handle", None) or getattr(session, "wait_handle", None)


def _control_status(session, *, accepted=True):
    wait_handle = _live_wait_handle(session)
    payload = {
        "accepted": bool(accepted),
        "session_id": session.session_id,
        "turn_id": session.turn_id,
        "wait_handle": wait_handle,
        "wait_url": f"{hub_api_base_url()}/api/wait/{wait_handle}" if wait_handle else None,
        "status": session.status,
        # Concurrency: a parent that reads status must see whether the turn holds a slot and which
        # (engine, group) bucket it occupies. A live session is never in the waiting queue.
        "turn_open": bool(getattr(session, "turn_open", False)),
        "group": extract_model_group(getattr(session, "effective_model", "") or ""),
        "queue": None,
        "approval": {
            "approval_mode": resolve_session_approval_fields(session.profile_snapshot)["approval_mode"],
            "high_risk_approval": session.high_risk_approval,
            "approval_source": (session.profile_snapshot or {}).get("approval_source"),
        },
        "approval_reviewer_status": hub.approval_reviewer_status_view(session),
    }
    if str(getattr(session, "status", "") or "") == "recovering":
        # The Doubao auto-recovery's own counters, so a poll can tell "coming back" from "stuck"
        # without reading the crash or the launch snapshot.
        payload["auto_recovery"] = hub.doubao_recovery_view(session.session_id)
    return payload


def _queued_control_status(entry: QueuedLaunch, *, accepted=True) -> Dict[str, Any]:
    """`_control_status` for a spawn the limits held back: same keys, "queued" values.

    A queued launch owns no process and no turn, so `turn_open` is false and `queue` carries its
    place in line instead of the None a live session reports.
    """
    approval = resolve_session_approval_fields(entry.profile_snapshot)
    wait_handle = entry.wait_handle
    return {
        "accepted": bool(accepted),
        "session_id": entry.session_id,
        "turn_id": entry.turn_id,
        "wait_handle": wait_handle,
        "wait_url": f"{hub_api_base_url()}/api/wait/{wait_handle}" if wait_handle else None,
        "status": "queued",
        "turn_open": False,
        "group": entry.group,
        "queue": entry.queue_view(hub),
        "approval": {
            "approval_mode": approval["approval_mode"],
            "high_risk_approval": entry.high_risk_approval,
            "approval_source": approval["approval_source"],
        },
    }

# ============================================================================
# 1. 北向 MCP Server (/mcp) —— 暴露给【主 Agent / Parent Agent】的调度、遥测与双向通信接口
# ============================================================================
mcp = FastMCP(
    "SubAgent-NonHeadless-Hub",
    version=HUB_VERSION,
    instructions=SERVER_INSTRUCTIONS,
)


# A parent connected before a hub update may still hold a tool list with these names; its call
# reaches the server and would otherwise get a bare "Unknown tool".
RETIRED_TOOL_HINTS = {
    "respond_to_subagent_approval_or_choice": (
        "respond_to_subagent",
        "Until then, answer the pending request with send_to_subagent(session_id, text='approve' / "
        "'deny' / an option number); it resolves the same request.",
    ),
    "reply_to_subagent": (
        "send_to_subagent or respond_to_subagent",
        "Until then, send_to_subagent(session_id, text) delivers a reply.",
    ),
    "wait_subagent_events": (
        "the wait_url that every spawn/send/respond result returns",
        "Until then, GET that wait_url; it needs no other tool.",
    ),
    # Removed with the desktop GUI window sessions; nothing replaces it.
    "attach_desktop_gui_window": (None, "The hub no longer attaches desktop windows."),
    # Routing audits now run before launch; nothing is recorded after the fact any more.
    "record_routing_review_disposition": (
        None,
        "A WARNING / HIGH_RISK routing audit now refuses the spawn before launch: reroute, or retry "
        "the same spec with the refusal's review_token and a routing_override_reason.",
    ),
}


class RetiredToolMiddleware(Middleware):
    """Turn a call to a renamed tool into a hint instead of a bare unknown-tool error."""

    async def on_call_tool(self, context, call_next):
        hint = RETIRED_TOOL_HINTS.get(context.message.name)
        if hint is None:
            return await call_next(context)
        replacement, fallback = hint
        instead = f"use {replacement} instead" if replacement else "it has no replacement"
        raise ToolError(
            f"{context.message.name} is retired; {instead}. Your client's tool list predates "
            f"a hub update, so reconnect the agent-hub MCP server to refresh it. {fallback}"
        )


mcp.add_middleware(RetiredToolMiddleware())


class LeafWorkerArgumentMiddleware(Middleware):
    """Explain a spawn_subagent call without leaf_worker: the parent's tool list may predate the field."""

    async def on_call_tool(self, context, call_next):
        if context.message.name == "spawn_subagent" and "leaf_worker" not in (context.message.arguments or {}):
            raise ToolError(
                "spawn_subagent requires leaf_worker (true or false): true tells the worker to do the task "
                "itself and never spawn subagents; false sends the task unchanged. If your tool list has no "
                "leaf_worker field, it predates a hub update: reconnect the agent-hub MCP server to refresh "
                "it, or pass the field anyway."
            )
        return await call_next(context)


mcp.add_middleware(LeafWorkerArgumentMiddleware())


@mcp.tool()
async def list_agent_profiles(refresh_discovery: bool = False, view: str = "compact", cwd: Optional[str] = None) -> Dict[str, Any]:
    """
    List enabled profiles and routing guidance. Models and thinking levels are in
    routing_guide_markdown; view="full" adds the engine catalog.
    Use a thinking_level listed for the selected model.
    Pass the intended absolute project cwd to apply directory presets.
    Read routing_guide_markdown and each profile's when_to_use before choosing an agent.
    Profiles include defaults; engines_catalog excludes disabled profiles and models.
    view="routing" returns only the routing rules, the fallbacks and the profile ids (about a
    third of the compact size), for re-reading the routing after a compaction.
    Set refresh_discovery=true to refresh the installed engine catalog.
    """
    await ensure_profiles_loaded(refresh_discovery=refresh_discovery)
    if view not in {"compact", "full", "routing"}:
        raise ValueError("view must be compact, full or routing")
    route = _record_route(await _mcp_caller(), cwd)
    routing_preset = snapshot_route({"routing_preset": route})
    if view == "routing":
        return {"routing_guide_markdown": _guide(route, brief=True),
                "routing_preset": routing_preset}
    base_url = hub_api_base_url()
    payload = {
        "routing_guide_markdown": _guide(route),
        "routing_preset": routing_preset,
        "global_routing_instructions": route["instructions"],
        "hub_console_url": f"{base_url}/",
        "engines_catalog": hub.get_mcp_engines_catalog(),
        "profiles": hub.get_mcp_enabled_profiles(),
        # Concurrency spec: a spawning parent sees the saved caps and the live limit/active/queued
        # counts before it picks a route, so a full engine is planned for instead of discovered as a
        # refusal. `null` limits mean unlimited.
        "concurrency": _concurrency_brief(),
    }
    if view == "full":
        return payload
    profiles = {}
    for pid, profile in payload["profiles"].items():
        profiles[pid] = {key: profile.get(key) for key in ("id", "name", "engine", "default_model", "default_thinking_level", "when_to_use")}
        if profile.get("env"):
            profiles[pid]["env"] = profile["env"]
    return {"routing_guide_markdown": payload["routing_guide_markdown"],
            "routing_preset": payload["routing_preset"],
            "hub_console_url": payload["hub_console_url"], "profiles": profiles,
            "concurrency": payload["concurrency"]}


@mcp.tool()
async def discover_agent_models_and_thinking_levels(refresh: bool = False, cwd: Optional[str] = None) -> Dict[str, Any]:
    """
    Discover enabled models and thinking levels for installed engines.
    Choose a listed model and a thinking_level from that model's thinking_levels.
    Follow routing_guide_markdown when calling spawn_subagent.
    Set refresh=true to refresh discovery rather than use cached results.
    """
    await ensure_profiles_loaded(refresh_discovery=refresh)
    return {
        "routing_guide_markdown": _guide(_record_route(await _mcp_caller(), cwd)),
        "engines": hub.get_mcp_engines_catalog(),
        "usage_hint": (
            "Choose an enabled `model` from `available_models` and, if specified, a "
            "`thinking_level` from that model's `thinking_levels`. Pass them to "
            "`spawn_subagent(agent_type, task, model=..., thinking_level=...)`. "
            "Follow `routing_guide_markdown` first. Use a profile's `when_to_use` "
            "as a supplemental hint for new or not-yet-benchmarked routes."
        ),
        # Same concurrency summary as list_agent_profiles: caps, live counts and queue depth.
        "concurrency": _concurrency_brief(),
    }


def _spawn_review(session):
    review = hub.peek_routing_review_projection(session.session_id, session.turn_id)
    result = {"routing_review": review} if review else {}
    stamp = snapshot_route(getattr(session, "profile_snapshot", None))
    if stamp:
        result["routing_preset"] = stamp
    return result


REUSABLE_SESSION_MAX_AGE_SECONDS = 600
_REUSABLE_SESSION_LIMIT = 3
_SESSION_DONE_STATUSES = frozenset({
    "completed", "failed", "ended", "exited", "crashed", "terminated", "interrupted", "cancelled",
})


def _normalized_engine_name(value: Any) -> str:
    return str(value or "").strip().lower()


def _cwd_compare_key(value: Any) -> str:
    """Windows-safe cwd key: absolute, separator-folded and case-insensitive on every platform."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        expanded = os.path.expanduser(os.path.expandvars(text))
        return windows_path_key(os.path.normpath(os.path.abspath(expanded))).casefold()
    except (OSError, ValueError):
        return ""


def _session_engine_name(session: Any) -> str:
    engine = _normalized_engine_name(getattr(session, "engine", None))
    snapshot = getattr(session, "profile_snapshot", None)
    snapshot_engine = (
        _normalized_engine_name(snapshot.get("engine")) if isinstance(snapshot, Mapping) else ""
    )
    if engine and engine != "generic":
        return engine
    if snapshot_engine:
        return snapshot_engine
    profile_id = str(getattr(session, "profile_id", "") or "").strip()
    profiles = getattr(hub, "profiles", None)
    if profile_id and isinstance(profiles, Mapping):
        profile = profiles.get(profile_id)
        if isinstance(profile, Mapping):
            configured = _normalized_engine_name(profile.get("engine"))
            if configured:
                return configured
    return engine


def _live_reusable_candidate(session: Any, now: float) -> Optional[tuple]:
    session_id = str(getattr(session, "session_id", "") or "")
    if not session_id:
        return None
    status = str(getattr(session, "status", "") or "")
    ended_at = getattr(session, "ended_at", None)
    alive = False
    is_alive = getattr(session, "is_process_alive", None)
    if callable(is_alive):
        try:
            alive = bool(is_alive())
        except Exception:
            alive = False
    active = ended_at is None and status != "queued" and (
        alive or status not in _SESSION_DONE_STATUSES
    )
    if active:
        ended_ago_s = None
        sort_ts = getattr(session, "last_output_at", None)
        if sort_ts is None:
            sort_ts = getattr(session, "created_at", None) or 0.0
    else:
        ended_ts = ended_at
        if ended_ts is None:
            ended_ts = getattr(session, "last_output_at", None) or getattr(session, "created_at", None)
        if ended_ts is None:
            return None
        try:
            sort_ts = float(ended_ts)
        except (TypeError, ValueError):
            return None
        ended_ago_s = max(0, int(round(now - sort_ts)))
        if ended_ago_s > REUSABLE_SESSION_MAX_AGE_SECONDS:
            return None
    engine = _session_engine_name(session)
    cwd = getattr(session, "cwd", None)
    if not engine or not cwd:
        return None
    entry = {
        "session_id": session_id,
        "title": getattr(session, "title", None),
        "engine": engine,
        "status": status,
        "ended_ago_s": ended_ago_s,
    }
    try:
        sort_value = float(sort_ts)
    except (TypeError, ValueError):
        sort_value = 0.0
    return sort_value, cwd, entry


def _persisted_reusable_candidate(record: Mapping, now: float) -> Optional[tuple]:
    session_id = str(record.get("session_id") or "")
    status = str(record.get("status") or "")
    if not session_id or status not in _SESSION_DONE_STATUSES:
        return None
    ended_ts = record.get("ended_at")
    if ended_ts is None:
        ended_ts = record.get("updated_at") or record.get("created_at")
    if ended_ts is None:
        return None
    try:
        sort_ts = float(ended_ts)
    except (TypeError, ValueError):
        return None
    ended_ago_s = max(0, int(round(now - sort_ts)))
    if ended_ago_s > REUSABLE_SESSION_MAX_AGE_SECONDS:
        return None
    engine = _normalized_engine_name(record.get("engine"))
    cwd = record.get("cwd")
    if not engine or not cwd:
        return None
    entry = {
        "session_id": session_id,
        "title": record.get("title"),
        "engine": engine,
        "status": status,
        "ended_ago_s": ended_ago_s,
    }
    return sort_ts, cwd, entry


async def _reusable_sessions_hint(session: Any, cwd: Any = None) -> List[Dict[str, Any]]:
    """Warm sessions with the same cwd and engine: alive now or ended at most 10 minutes ago."""
    session_id = str(getattr(session, "session_id", "") or "")
    engine = _session_engine_name(session)
    target_cwd = _cwd_compare_key(cwd if cwd is not None else getattr(session, "cwd", None))
    if not session_id or not engine or not target_cwd:
        return []
    now = time.time()
    matches = []
    seen = set()
    for other in list(getattr(hub, "sessions", {}).values()):
        other_id = str(getattr(other, "session_id", "") or "")
        if not other_id or other_id == session_id or other_id in seen:
            continue
        seen.add(other_id)
        if _session_engine_name(other) != engine:
            continue
        if _cwd_compare_key(getattr(other, "cwd", None)) != target_cwd:
            continue
        candidate = _live_reusable_candidate(other, now)
        if candidate is not None:
            matches.append(candidate)
    try:
        rows = await hub.db.list_persisted_sessions(limit=50, include_archived=True, consistent=False)
    except Exception:
        rows = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        other_id = str(row.get("session_id") or "")
        if not other_id or other_id == session_id or other_id in seen:
            continue
        seen.add(other_id)
        if _normalized_engine_name(row.get("engine")) != engine:
            continue
        if _cwd_compare_key(row.get("cwd")) != target_cwd:
            continue
        candidate = _persisted_reusable_candidate(row, now)
        if candidate is not None:
            matches.append(candidate)
    matches.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, _, entry in matches[:_REUSABLE_SESSION_LIMIT]]


async def _persisted_turns(ids):
    if not ids or not hub.may_have_routing_reviews:
        return {}
    try:
        return await hub.db.get_session_turn_ids(ids, consistent=False)
    except Exception:
        return {}


async def _decorate_sessions(items, *, turns=None, compact=False):
    if turns is None:
        turns = await _persisted_turns([item["session_id"] for item in items if not item.get("turn_id")])
    keys = [(item["session_id"], item.get("turn_id") or turns.get(item["session_id"])) for item in items]
    reviews = await hub.get_routing_review_projections_bulk(keys)
    for item, key in zip(items, keys):
        _decorate_model_label(item)
        if review := reviews.get(key):
            if compact:
                item["routing_review_status"] = review["status"]
                if review["status"] == "complete":
                    item["routing_review_verdict"] = review["verdict"]
            else:
                item["routing_review"] = review


@mcp.tool()
async def spawn_subagent(
    agent_type: str,
    leaf_worker: bool,
    task: Optional[str] = None,
    model: Optional[str] = None,
    thinking_level: Optional[str] = None,
    cwd: Optional[str] = None,
    title: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    bypass_approvals: Optional[bool] = None,
    extra_args: Optional[List[str]] = None,
    mcp_servers: Optional[Dict[str, Any]] = None,
    disabled_mcp_servers: Optional[List[str]] = None,
    strict_mcp_config: bool = False,
    auto_approval_rules: Optional[List[Dict[str, Any]]] = None,
    auto_approve_once_prefixes: Optional[List[str]] = None,
    approval_reviewer: bool | Dict[str, Any] | None = None,
    brief_markdown: Optional[str] = None,
    wait_seconds: float = 5.0,  # deprecated compatibility field; never blocks
    approval_mode: Optional[str] = None,
    compaction_threshold: Optional[Union[int, str]] = None,
    extra_roots: Optional[List[str]] = None,
    scope_refs: Optional[List[str]] = None,
    owner_ref: Optional[str] = None,
    parent_task_id: Optional[str] = None,
    responder_ref: Optional[str] = None,
    routing_reason: Optional[str] = None,
    user_directive: Optional[str] = None,
    review_token: Optional[str] = None,
    routing_override_reason: Optional[str] = None,
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """Start a subagent and return an opaque wait handle immediately.

    ``leaf_worker`` is required, decide it on every spawn: true (the usual choice for a
    self-contained job) puts a note before ``task`` telling the worker it is a leaf (do the task
    itself, never spawn subagents or hand work to another agent); false, only for a worker meant
    to dispatch others, sends the task unchanged. true needs a ``task`` or a ``brief_markdown``
    (the note then goes before the brief's pointer line). The note is advice, not a
    block: for Codex and Claude, add ``disabled_mcp_servers=["agent-hub"]`` to take the hub's tools
    away too.

    ``approval_mode`` decides who approves the worker's risky actions:
    - omitted (the default): the engine's own auto-approval reviewer where it has one (Codex
      ``--approve-for-me``, Claude auto mode); only what the reviewer escalates comes to you. Other
      engines run ``"ask"`` (Doubao CLI with ``--permission-mode ask_risky``). Leave it omitted,
      even to be explicit or careful: auto is the safe choice.
    - ``"ask"``: high-risk actions stop and come to you (respond_to_subagent); only when you or the
      user want to approve every one yourselves.
    - ``"bypass"``: no checks at all; only when the user asked for it or the task needs it.
    ``bypass_approvals`` is the legacy switch (true = ``"bypass"``, false = the default); never pass
    both. A profile with ``bypass_approvals`` on defaults to ``"bypass"``.

    For every engine, create the task's own worktree, scratch, logs and results under ``cwd``:
    sandboxes and auto-accept cover only ``cwd`` (Codex workspace-write, Claude acceptEdits in ask
    mode), so work outside it turns into approvals (the engine reviewer's in auto mode, yours in
    ask mode). Only what the task creates belongs there: leave files it did not create
    (sources, shared or others' data, credentials) in place, and never widen ``cwd`` to a parent,
    home or drive root to cover them.
    ``extra_roots`` (claude, codex, omp, kimi, agy) names up to 8 absolute folders beyond ``cwd``
    that the worker may read AND write, as it does ``cwd`` (each becomes ``--add-dir``; no engine
    offers a read-only folder). List each folder the task must use there, such as a shared lock
    folder, never a parent that holds them (it grants everything inside). Refused: a drive root,
    the user's home or a folder holding it, credential and engine settings folders, system and
    application folders, the hub's data.
    ``compaction_threshold`` sets this session's auto-compaction point: ``"70%"`` of the context
    window or a token count (``200000``, ``"200k"``). omp takes both, claude only a percent (it can
    only compact earlier than its default), codex only tokens; other engines reject it.
    ``auto_approve_once_prefixes`` (omp and agy only) names up to 32 command prefixes, each starting
    with the program's absolute path: the hub answers approve once, never approve for the session,
    for a high-risk command that starts with one. Each automatic approval leaves an
    ``approval_auto_resolved`` event.
    ``brief_markdown`` carries a task description longer than a few lines: the hub writes it under
    its data folder, starts the task with a one-line pointer to the file, and deletes it when the
    session closes (limit 200 000 characters).
    ``mcp_servers`` mounts this session's own MCP servers: HTTP ``{"url","headers"}`` or stdio
    ``{"command","args","env"}``. Codex and Claude take them natively; Doubao TUI takes them through
    the Hub's session-level proxy instead (the worker is told how to call the tools),
    ``strict_mcp_config`` is accepted and ``disabled_mcp_servers`` is refused there because Doubao
    inherits no MCP source. A bare shell interpreter is refused as a stdio ``command``.
    ``wait_seconds`` is deprecated and ignored for waiting; use ``wait_url``.

    Concurrency: an engine (and its aggregator channel, ``model_group``) has a cap on live turns.
    When this spawn's bucket is full the hub does not refuse it: it queues it, bucketed by
    ``(engine, group)``. The reply then says ``status="queued"``, carries the place in line in
    ``queue`` and the real ids (``session_id``, ``turn_id``, ``wait_handle``), and reports
    ``delivery={"accepted": False, "state": "not_started"}``: no worker exists yet and no text has
    been delivered. That same ``wait_handle`` settles once the launch really starts, so wait on it
    exactly as for a running spawn; ``send_to_subagent`` refuses a queued id until then. A queue
    that is full (``max_queue``) or switched off (``max_queue: 0``) raises instead, with the
    capacity snapshot in the error.

    Routing audit (when the hub's routing critic is on): a spawn with work is reviewed BEFORE it
    starts. MATCH / OVERRIDE / UNCERTAIN launch and the reply carries ``routing_review``. WARNING and
    HIGH_RISK refuse the spawn (nothing starts) with a ``routing_audit_rejected`` error holding the
    reason, recommendation and a one-time ``review_token``. Prefer rerouting as recommended (spawn
    again without ``review_token``); to keep the refused route, retry the exact same spec with
    ``review_token`` and a one-line ``routing_override_reason``. A critic timeout or fault never
    blocks a spawn (``routing_review.status="unreviewed"``).
    """
    await ensure_profiles_loaded()
    caller = await _spawn_caller()
    try:
        session = await hub.create_session(
            profile_id=agent_type,
            routing_reason=routing_reason,
            user_directive=user_directive,
            review_token=review_token,
            routing_override_reason=routing_override_reason,
            launch_source="agent",
            scope_refs=scope_refs, owner_ref=owner_ref,
            parent_task_id=parent_task_id, responder_ref=responder_ref,
            spawned_by=caller,
            bypass_approvals=bypass_approvals,
            approval_mode=approval_mode,
            compaction_threshold=compaction_threshold,
            leaf_worker=leaf_worker,
            extra_args=extra_args,
            mcp_servers=mcp_servers,
            disabled_mcp_servers=disabled_mcp_servers,
            strict_mcp_config=strict_mcp_config,
            auto_approval_rules=auto_approval_rules,
            auto_approve_once_prefixes=auto_approve_once_prefixes,
            approval_reviewer=approval_reviewer,
            brief_markdown=brief_markdown,
            extra_roots=extra_roots,
            task=task,
            cwd=cwd,
            title=title,
            model=model,
            thinking_level=thinking_level,
            env=env,
        )
    except CapacityError as exc:
        # No slot and no queue room (or the queue is off): a refusal with the capacity snapshot.
        raise ToolError(_capacity_error_text(exc, "spawn_subagent 启动会话")) from exc
    except RoutingAuditRejected as exc:
        # Refused before launch: nothing started, the refusal is audited, the token allows one retry.
        raise ToolError(json.dumps(exc.payload, ensure_ascii=False)) from exc
    if isinstance(session, QueuedLaunch):
        # Concurrency: the engine/group is full, so this spawn waits in the queue. The parent gets
        # the same ids a live spawn would give it, a handle its wait can settle on, and the truth
        # about delivery: nothing has been delivered, because no worker exists yet.
        wait = await _wait_contract([session.session_id], turn_ids={session.session_id: session.turn_id})
        hub.set_queued_wait_handle(session.session_id, wait["wait_handle"])
        reusable = await _reusable_sessions_hint(session, session.cwd)
        payload = {
            **_queued_control_status(session),
            **_routing_notice(caller, session.cwd),
            **_spawn_review(session),
            **wait,
            "delivery": {"accepted": False, "state": "not_started"},
            "title": session.title,
            "agent_type": session.profile_id,
            "engine": session.engine,
            "effective_model": session.effective_model,
            "effective_thinking_level": session.effective_thinking_level,
        }
        if reusable:
            payload["reusable_sessions"] = reusable
        return payload
    wait = await _wait_contract([session.session_id], turn_ids={session.session_id: session.turn_id})
    # A Doubao recovery may have replaced the object while the contract was being read; the handle
    # belongs to whoever owns the id now, never to the corpse the spawn returned.
    current = hub.sessions.get(session.session_id) or session
    current.wait_handle = wait["wait_handle"]
    await hub.persist_session(current)
    reusable = await _reusable_sessions_hint(current, getattr(current, "cwd", cwd))
    payload = {
        **_control_status(current), **wait,
        **_routing_notice(caller, getattr(current, "cwd", cwd)), **_spawn_review(current),
        "title": current.title,
        "agent_type": current.profile_id,
        "engine": current.engine, "effective_model": current.effective_model,
        "effective_thinking_level": current.effective_thinking_level,
        "delivery": {"accepted": True, "state": "queued"},
    }
    if reusable:
        payload["reusable_sessions"] = reusable
    return payload


LEAF_WORKER_SPEC_ERROR = (
    "each spec requires leaf_worker (true or false): true tells the worker to do the task "
    "itself and never spawn subagents; false sends the task unchanged"
)


class SubagentSpawnSpec(BaseModel):
    """One spawn_subagents() entry: spawn_subagent's fields as one typed object."""

    model_config = ConfigDict(extra="forbid")

    agent_type: str
    leaf_worker: StrictBool
    task: Optional[str] = None
    model: Optional[str] = None
    thinking_level: Optional[str] = None
    cwd: Optional[str] = None
    title: Optional[str] = None
    env: Optional[Dict[str, Any]] = None
    bypass_approvals: Optional[StrictBool] = None
    extra_args: Optional[List[str]] = None
    mcp_servers: Optional[Dict[str, Any]] = None
    disabled_mcp_servers: Optional[List[str]] = None
    strict_mcp_config: StrictBool = False
    auto_approval_rules: Optional[List[Dict[str, Any]]] = None
    auto_approve_once_prefixes: Optional[List[str]] = None
    approval_reviewer: Optional[Union[StrictBool, Dict[str, Any]]] = None
    brief_markdown: Optional[str] = None
    wait_seconds: float = 5.0  # deprecated compatibility field; accepted and ignored
    approval_mode: Optional[str] = None
    compaction_threshold: Optional[Union[StrictInt, str]] = None
    extra_roots: Optional[List[str]] = None
    scope_refs: Optional[List[str]] = None
    owner_ref: Optional[str] = None
    parent_task_id: Optional[str] = None
    responder_ref: Optional[str] = None
    routing_reason: Optional[str] = None
    user_directive: Optional[str] = None
    review_token: Optional[str] = None
    routing_override_reason: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _prepare_raw_spec(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        raw = dict(data)
        if any(isinstance(key, str) and key.startswith("_") for key in raw):
            raise ValueError("Private launch fields are not allowed")
        raw.pop("spawned_by", None)  # the hub records the caller itself; a spec cannot name one
        if "profile_id" in raw:
            profile_id = raw.pop("profile_id")
            if "agent_type" not in raw:
                raw["agent_type"] = profile_id
        agent_type = raw.get("agent_type")
        if not isinstance(agent_type, str) or not agent_type.strip():
            raise ValueError("each spec requires agent_type")
        if type(raw.get("leaf_worker")) is not bool:
            raise ValueError(LEAF_WORKER_SPEC_ERROR)
        return raw

    @field_validator("routing_reason", "user_directive")
    @classmethod
    def _validate_optional_text(cls, value: Any, info: Any) -> Optional[str]:
        if value is None:
            return None
        return normalize_optional_text(value, field_name=info.field_name)


def _spawn_spec_object_error(value: Any) -> str:
    return (
        "each spec must be a JSON object with spawn_subagent fields (agent_type, leaf_worker, ...); "
        f"got {type(value).__name__}"
    )


def _require_spawn_spec_object(value: Any) -> Any:
    if isinstance(value, (SubagentSpawnSpec, Mapping)):
        return value
    raise ValueError(_spawn_spec_object_error(value))


SubagentSpawnSpecInput = Annotated[SubagentSpawnSpec, BeforeValidator(_require_spawn_spec_object)]


@mcp.tool()
async def spawn_subagents(specs: List[SubagentSpawnSpecInput], all_settled: bool = True) -> Dict[str, Any]:
    """Start several subagents and return one group wait handle (all_settled by default).

    Each spec takes spawn_subagent's fields, leaf_worker (true or false) required in every spec;
    approval_mode follows the same default (auto). A spec may also carry
    approval_reviewer (opt-in for one-time review on omp, agy and doubao),
    auto_approve_once_prefixes (omp and agy, approve once for a high-risk command starting with
    one), brief_markdown (a task description longer than a few lines, written to a file the hub
    deletes when the session closes), extra_roots (folders beyond cwd the worker may read and
    write) and mcp_servers / strict_mcp_config (Codex and Claude natively, Doubao TUI through the
    Hub's session-level proxy; Doubao refuses disabled_mcp_servers).

    Concurrency: the batch is admitted spec by spec. A spec whose engine/group bucket is full
    queues (its entry says ``status="queued"`` and carries ``group`` and ``queue``); the other
    specs still start. Every accepted entry joins ONE group wait handle, queued ones included, so
    the handle settles as the launches happen. A spec refused because the queue is full or
    switched off comes back in ``rejected`` with its capacity snapshot instead of failing the
    batch; when no spec can be accepted at all this raises, and no handle is minted.

    Routing audit: every spec with work is audited in parallel BEFORE any of them starts. One
    WARNING / HIGH_RISK refuses the whole batch (``routing_audit_rejected`` listing
    ``rejected_specs`` with their ``review_token``); no worker starts and no other spec's token is
    spent. Fix the flagged specs (or add ``review_token`` + ``routing_override_reason`` to them) and
    resubmit; unchanged passing specs are cached for 5 minutes and are not audited again."""
    await ensure_profiles_loaded()
    if not specs:
        raise ValueError("specs must contain at least one subagent")
    normalized_specs: List[SubagentSpawnSpec] = []
    for index, raw_spec in enumerate(specs):
        if isinstance(raw_spec, SubagentSpawnSpec):
            spec = raw_spec
        elif isinstance(raw_spec, Mapping):
            try:
                spec = SubagentSpawnSpec.model_validate(raw_spec)
            except ValueError as exc:
                raise ValueError(f"specs[{index}]: {exc}") from exc
        else:
            raise ValueError(f"specs[{index}]: {_spawn_spec_object_error(raw_spec)}")
        normalized_specs.append(spec)
    sessions = []
    rejected = []
    caller = await _spawn_caller()
    items = [spec.model_dump(exclude={"wait_seconds"}) for spec in normalized_specs]
    try:
        gates = await hub.prelaunch_routing_batch(items, spawned_by=caller)
    except RoutingAuditRejected as exc:
        raise ToolError(json.dumps(exc.payload, ensure_ascii=False)) from exc
    for index, (item, gate) in enumerate(zip(items, gates)):
        agent_type = item.pop("agent_type")
        try:
            sessions.append(await hub.create_session(profile_id=agent_type, launch_source="agent",
                                                     spawned_by=caller, _routing_gate=gate, **item))
        except CapacityError as exc:
            # Refused, not deferred: reported per spec so the accepted ones keep their one handle.
            rejected.append({"index": index, "agent_type": agent_type, "error": exc.to_dict()})
        except RoutingAuditRejected as exc:
            # The batch stops here: the specs not yet launched give their override tokens back.
            for remaining in gates[index:]:
                hub._release_routing_gate(remaining)
            raise ToolError(json.dumps(exc.payload, ensure_ascii=False)) from exc
        except BaseException:
            for remaining in gates[index:]:
                hub._release_routing_gate(remaining)
            raise
    if not sessions:
        raise ToolError(json.dumps(
            {"error": "capacity_full", "reason": "no_spec_accepted", "rejected": rejected,
             "message": "批次的每个会话都被并发上限拒绝，未创建任何会话；稍后重试或调低并发需求"},
            ensure_ascii=False,
        ))
    wait = await _wait_contract([s.session_id for s in sessions],
                                turn_ids={s.session_id: s.turn_id for s in sessions},
                                mode="all_settled" if all_settled else "any_settled")
    entries = []
    for spawned in sessions:
        if isinstance(spawned, QueuedLaunch):
            # A queued spec has no live object to stamp: its handle is remembered on the ticket
            # (and mirrored into its row) so the launch starts with the handle the parent holds.
            hub.set_queued_wait_handle(spawned.session_id, wait["wait_handle"])
            entries.append({"session_id": spawned.session_id, "turn_id": spawned.turn_id,
                            "status": "queued", "group": spawned.group,
                            "queue": spawned.queue_view(hub)})
            continue
        live = hub.sessions.get(spawned.session_id) or spawned
        live.wait_handle = wait["wait_handle"]
        await hub.persist_session(live)
        entries.append({"session_id": live.session_id, "turn_id": live.turn_id,
                        "status": live.status, "group": extract_model_group(live.effective_model or ""),
                        "queue": None})
    for entry, spawned in zip(entries, sessions):
        entry.update(_routing_notice(caller, getattr(spawned, "cwd", None)))
        stamp = snapshot_route(getattr(spawned, "profile_snapshot", None))
        if stamp:
            entry["routing_preset"] = stamp
    payload = {
        "accepted": True,
        "mode": "all_settled" if all_settled else "any_settled",
        "sessions": entries,
        "queued_count": sum(1 for entry in entries if entry["status"] == "queued"),
        **wait,
    }
    if rejected:
        # Partial acceptance: say exactly what started, what waits and what never will.
        payload["partial"] = True
        payload["rejected"] = rejected
        payload["queue_depth"] = len(hub.queued_launches)
    for entry in entries:
        review = hub.peek_routing_review_projection(entry["session_id"], entry["turn_id"])
        if review:
            entry["routing_review"] = review
    return payload


@mcp.tool()
async def set_subagent_approval_rules(
    session_id: str,
    auto_approval_rules: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Store bounded, session-scoped automatic approval rules and return immediately.

    A rule answers approve_once only for an approval request that reports a structured argv
    matching ``match.command_argv`` inside the session cwd, without shell composition, network,
    write, delete, credential, upload, process-control or escalation. No engine reports a
    structured argv yet, so stored rules currently match nothing
    and ``rules_applied`` confirms storage only. For approvals outside cwd, fix the cwd layout.

    Rule shape: {"id": "read-logs", "match": {"tool": ["Bash"], "command_argv": [["cat", "logs/*.log"]]},
    "max_uses": 20, "expires_in_seconds": 1800}; argv tokens are fnmatch patterns and the optional
    match.path_glob also requires a request path. effect must be approve_once, match.cwd_scope
    workspace and every constraint false; other values are rejected.
    Rules never enable the engine-wide bypass switch and expire with the session or their TTL.
    """
    result = await hub.set_auto_approval_rules(session_id, auto_approval_rules)
    session = hub.sessions.get(session_id)
    response = {
        "accepted": True,
        "session_id": session_id,
        "rules_applied": result.get("rules_applied", True),
    }
    if session is not None:
        response.update(_control_status(session))
    return response


@mcp.tool()
async def set_subagent_approval_reviewer(
    session_id: str,
    enabled: bool,
    notes: Optional[str] = None,
    max_auto_approvals: Optional[int] = None,
) -> Dict[str, Any]:
    """Turn the Hub's model approval reviewer on or off for one live session.

    The same three layers decide whether it really reviews: the global switch, this engine's
    permission, and this session's opt-in. Use ``get_subagent_status_and_trace`` (or the
    ``approval_reviewer_status`` here) to read the effective state and reason; a checked box on a
    disabled engine is reported as ``engine_disabled`` instead of silently doing nothing.

    Turning it off cancels any in-flight review immediately and hands that request back to the
    parent once. Turning it on applies to the next approval request; ``notes`` and
    ``max_auto_approvals`` are optional and keep their previous values when omitted.
    """
    result = await hub.set_session_approval_reviewer(
        session_id, enabled, notes=notes, max_auto_approvals=max_auto_approvals,
    )
    session = hub.sessions.get(session_id)
    response = {
        "accepted": True,
        "session_id": session_id,
        "approval_reviewer": result.get("approval_reviewer"),
        "approval_reviewer_status": result.get("approval_reviewer_status"),
    }
    if session is not None:
        response.update(_control_status(session))
    return response


@mcp.tool()
async def get_subagent_status_and_trace(
    session_id: str,
    recent_tools_limit: int = 15,
    recent_messages_limit: int = 10,
    routing_turn_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read a compact status snapshot only for diagnosis; never to watch a running worker (wait on wait_url)."""
    result = await _compact_trace(session_id)
    if routing_turn_id is None:
        await _decorate_sessions([result])
    else:
        reviews = await hub.get_routing_review_projections_bulk([(session_id, routing_turn_id)])
        if reviews:
            result["routing_review"] = reviews[session_id, routing_turn_id]
    return result


async def _compact_trace(session_id):
    queued = hub.queued_launches.get(session_id)
    if queued is not None:
        # A queued launch has no process and no transcript: its ticket IS the status, so nothing
        # reads a transcript or a screen for it.
        view = queued.to_dict(hub)
        return {
            "session_id": view["session_id"],
            "turn_id": view["turn_id"],
            "status": "queued",
            "current_activity": view["current_activity"],
            "pending_interaction": None,
            "final_response": None,
            "title": view["title"],
            "group": view["group"],
            "turn_open": False,
            "queue": view["queue"],
            "wait_handle": view["wait_handle"],
        }
    launching = hub._launching_queued.get(session_id)
    if launching is not None:
        # P1-1: out of the line, process not ready. Still a ticket, never a missing session.
        view = hub._launching_view(launching)
        return {
            "session_id": view["session_id"],
            "turn_id": view["turn_id"],
            "status": "starting",
            "current_activity": view["current_activity"],
            "pending_interaction": None,
            "final_response": None,
            "title": view["title"],
            "group": view["group"],
            "turn_open": True,
            "queue": None,
            "wait_handle": view["wait_handle"],
        }
    session = hub.sessions.get(session_id)
    if session is None:
        result = await hub.get_subagent_status_and_trace(session_id=session_id, recent_tools_limit=0, recent_messages_limit=0)
        return {"status": result.get("lifecycle_status"), **{
            key: result[key] for key in ("session_id", "turn_id", "current_activity", "pending_interaction",
                                         "final_response", "final_response_source", "turn_outcome", "turn_error")
            if key in result}}
    return {
        "session_id": session.session_id,
        "turn_id": session.turn_id,
        "status": session.status,
        "current_activity": session.current_activity,
        "pending_interaction": hub.parent_pending_interaction(session),
        "final_response": getattr(session, "final_response", None),
        "final_response_source": getattr(session, "final_response_source", None),
        # A parent polling a full engine can tell a throttled session from a busy one.
        "group": extract_model_group(session.effective_model or ""),
        "turn_open": bool(getattr(session, "turn_open", False)),
        "queue": None,
        # Present only while a Doubao auto-recovery is bringing the turn back (a poll that sees
        # `recovering` is not a failed turn: the same handle settles when it finishes or gives up).
        **({"auto_recovery": hub.doubao_recovery_view(session.session_id)}
           if str(session.status or "") == "recovering" else {}),
    }


@mcp.tool()
async def get_subagent_final_response(session_id: str) -> Dict[str, Any]:
    """Compatibility read for callers that did not use the wait URL."""
    queued = hub.queued_launches.get(session_id)
    if queued is not None:
        # Never answer "no result" for a launch that simply has not started yet.
        return {
            "session_id": session_id,
            "status": "queued",
            "final_response": None,
            "final_response_source": None,
            "queue": queued.queue_view(hub),
            "note": "该会话仍在排队中，尚未启动，因此还没有最终回复；等待 wait_handle 结束后再读取。",
        }
    launching = hub._launching_queued.get(session_id)
    if launching is not None:
        # P1-1: the launch is in flight; there is no answer yet, but the id is not unknown either.
        return {
            "session_id": session_id,
            "status": "starting",
            "final_response": None,
            "final_response_source": None,
            "queue": None,
            "note": "该会话正在启动（已出队，进程尚未就绪），因此还没有最终回复；等待 wait_handle 结束后再读取。",
        }
    return await hub.get_subagent_final_response(session_id=session_id)


@mcp.tool()
async def send_to_subagent(
    session_id: str,
    text: str,
    press_enter: bool = True,
    wait_seconds: float = 10.0,  # deprecated compatibility field; never blocks
    ctx: Optional[Context] = None,
    clear_input: bool = False,
) -> Dict[str, Any]:
    """Deliver a message immediately and return the session's existing opaque wait handle.

    Keep ``text`` short: put a longer follow-up in a file under the session cwd and send a
    one-line pointer to it. ``wait_seconds`` is deprecated and ignored for waiting; use ``wait_url``.

    Concurrency: a session still in the spawn queue cannot take text (it has no process), so the
    reply is ``error="session_queued"`` with its ``queue`` place and its existing ``wait_handle``;
    nothing is typed anywhere. A message that would OPEN a turn (a completed session, or an idle
    pane) needs a slot: when the engine/group is full the reply is
    ``error="capacity_full"`` with the ``capacity`` snapshot and ``delivered: False``, and the
    text is not sent. Check ``delivery.delivered`` / ``error`` before assuming it landed.
    """
    await ensure_profiles_loaded()
    queued = hub.queued_launches.get(session_id)
    if queued is not None:
        # Never write to a PTY that does not exist yet, and never resume a queued id into one.
        handle = queued.wait_handle
        return {
            "accepted": False,
            "session_id": session_id,
            "turn_id": queued.turn_id,
            "status": "queued",
            "error": "session_queued",
            "message": "会话正在排队启动中，尚无法接收消息；等 wait_handle 结束（或启动后再发）",
            "group": queued.group,
            "queue": queued.queue_view(hub),
            "wait_handle": handle,
            "wait_url": f"{hub_api_base_url()}/api/wait/{handle}" if handle else None,
            "delivery": {"delivered": False, "reason": "session_queued"},
        }
    launching = hub._launching_queued.get(session_id)
    if launching is not None:
        # P1-1: the ticket left the queue and the process is starting. Its PTY does not exist yet,
        # so nothing is typed and the id is not resumed into a second process.
        handle = launching.wait_handle
        return {
            "accepted": False,
            "session_id": session_id,
            "turn_id": launching.turn_id,
            "status": "starting",
            "error": "session_starting",
            "message": "会话正在启动（已出队，进程尚未就绪），暂无法接收消息；启动后再发",
            "group": launching.group,
            "queue": None,
            "wait_handle": handle,
            "wait_url": f"{hub_api_base_url()}/api/wait/{handle}" if handle else None,
            "delivery": {"delivered": False, "reason": "session_starting"},
        }
    if not text.strip() and not clear_input:
        session = hub.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found.")
        return {**_control_status(session, accepted=False), "delivery": {"delivered": False, "reason": "empty_text"}}
    start_seq = hub.global_seq
    session = hub.sessions.get(session_id)
    resumed = False
    if session is None or not _session_can_receive(session):
        if clear_input:
            raise ValueError("clear_input requires a live Codex TUI session")
        # Archive spec §5: an ended or archived session is revived automatically, then the message
        # is delivered the way an initial task would be. A non-resumable record raises its Chinese
        # reason instead of a silent `pty_written:false`.
        # A2: the resume reports whether IT really resumed and whether the text was delivered; a
        # caller that lost the race gets its text delivered to the now-live session instead of a
        # canned `delivered: true`.
        try:
            # B5: this is an agent entry point. Text that turns out to answer a pending approval
            # (also after a lost resume race inside resume_subagent) must pass the agent gate:
            # escalation principles and the incomplete-command refusal apply exactly as for
            # respond_to_subagent; a human console call keeps source="console" and is not gated.
            result = await hub.resume_subagent(session_id, text=text, require_principle=True)
        except CapacityError as exc:
            # A resume that carries text opens a turn, so a full bucket refuses it: report the
            # scene, do not pretend the text went through.
            return {
                "accepted": False,
                "session_id": session_id,
                "error": "capacity_full",
                "message": str(exc),
                "capacity": exc.capacity,
                "delivery": {"delivered": False, "reason": "capacity_full"},
            }
        session = result["session"]
        resumed = bool(result.get("resumed"))
        delivery = result.get("delivery") or {
            "delivered": bool(result.get("delivered")),
            "session_id": session_id,
            "resumed": resumed,
            "resume_count": session.resume_count,
            "pty_written": False,
            "injection": result.get("injection") or "none",
        }
        if result.get("already_live"):
            if not session.last_task:
                session.last_task = text
    else:
        # B9: last_task is the initial task only; a steering message is activity, not history.
        if not session.last_task:
            session.last_task = text
        delivery = await hub.deliver_parent_message(
            session_id=session_id,
            text=text,
            also_write_pty=True,
            press_enter=press_enter,
            clear_input=clear_input,
            require_principle=True,
        )

    if str(delivery.get("reason") or "") == "capacity_full" and delivery.get("delivered") is not True:
        # The target holds no slot and its bucket is full: the text was not typed at all.
        return {
            **_control_status(session, accepted=False),
            "error": "capacity_full",
            "message": str(delivery.get("note") or "该引擎的并发已满，这条消息没有发出"),
            "capacity": delivery.get("capacity"),
            "delivery": delivery,
        }

    if not session.wait_handle:
        wait = await _wait_contract([session.session_id], turn_ids={session.session_id: session.turn_id})
        session.wait_handle = wait["wait_handle"]
    else:
        # A follow-up message starts a fresh turn on the same session.  Re-arm the
        # durable handle so a previous done result cannot be returned immediately.
        handle = _live_wait_handle(session) or session.wait_handle
        await hub.wait_inbox.update_turn(handle, session.session_id, session.turn_id)
        wait = {"wait_handle": handle, "wait_url": f"{hub_api_base_url()}/api/wait/{handle}"}
    return {**_control_status(session, accepted=bool(delivery.get("ok", True))),
            **wait, "resumed": resumed, "delivery": delivery}


@mcp.tool()
async def resume_subagent(
    session_id: str,
    text: Optional[str] = None,
    auto_approval_rules: Optional[List[Dict[str, Any]]] = None,
    wait_seconds: float = 10.0,  # deprecated compatibility field; never blocks
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """Resume a native conversation and return a new turn id plus its existing wait handle.

    ``wait_seconds`` is deprecated and ignored for waiting; use ``wait_url``.
    Concurrency: a resume that carries text opens a turn, so it needs a free slot; when the
    engine/group is full it raises instead of starting, and the error carries the capacity
    snapshot (limit, active/queued counts, queue depth).
    """
    await ensure_profiles_loaded()
    try:
        result = await hub.resume_subagent(
            session_id,
            text=text,
            auto_approval_rules=auto_approval_rules,
            # B5: agent entry — text delivered to an already-live session is gated like
            # respond_to_subagent (approval principle / incomplete-command refusal).
            require_principle=True,
        )
    except CapacityError as exc:
        raise ToolError(_capacity_error_text(exc, "resume_subagent 恢复会话")) from exc
    session = result["session"]
    delivery = result.get("delivery") or {
        "delivered": bool(result.get("delivered")),
        "resumed": bool(result.get("resumed")),
        "already_live": bool(result.get("already_live")),
        "resume_count": session.resume_count,
        "injection": result.get("injection") or "none",
    }

    if not session.wait_handle:
        wait = await _wait_contract([session.session_id], turn_ids={session.session_id: session.turn_id})
        session.wait_handle = wait["wait_handle"]
    else:
        handle = _live_wait_handle(session) or session.wait_handle
        await hub.wait_inbox.update_turn(handle, session.session_id, session.turn_id)
        wait = {"wait_handle": handle, "wait_url": f"{hub_api_base_url()}/api/wait/{handle}"}
    return {**_control_status(session), **wait, "resumed": bool(result.get("resumed")),
            "already_live": bool(result.get("already_live")), "delivery": delivery}


@mcp.tool()
async def list_archived_sessions(query: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
    """
    List archived sessions, newest first; filter by session ID, task, working directory or profile.
    Entries include model, thinking level, end reason/time, resumable and resume_block_reason.
    Restore a resumable entry with resume_subagent.
    """
    payload = await hub.list_archive(limit=limit, offset=0, query=query or "")
    sessions = [
        {
            "session_id": rec.get("session_id"),
            "profile": rec.get("profile_name") or rec.get("profile_id"),
            "profile_id": rec.get("profile_id"),
            # MCP keeps the engine ID even when the console has a friendly model line.
            "model": " · ".join(x for x in (rec.get("effective_model"), rec.get("effective_thinking_level")) if x),
            "cwd": rec.get("cwd"),
            "task": rec.get("task_first_line") or "",
            "end_reason": rec.get("end_reason"),
            "end_reason_label": rec.get("end_reason_label"),
            "ended_at": rec.get("ended_at"),
            "resumable": bool(rec.get("resumable")),
            "resume_block_reason": rec.get("resume_block_reason") or "",
        }
        for rec in payload.get("sessions") or []
    ]
    return {"total": payload.get("total", len(sessions)), "sessions": sessions}


@mcp.tool()
async def wait_for_hub(
    wait_handle: str,
    timeout_seconds: float = 50.0,
    ask_coalesce_ms: int = 800,
) -> Dict[str, Any]:
    """Wait on a wait_handle or complete wait_url, returning waiting, ask, undelivered, done or failed.

    Fallback only. If your host can run a background shell command, even one that auto-backgrounds
    after a 10-second synchronous limit and notifies you on exit (AGY), do NOT call this tool: run
    ``tools/hub_wait.py <wait_url>`` (its absolute path is in the server instructions) as ONE
    background command. Use this tool only on hosts with no background shell or async tasks at all.

    A timeout is a normal ``state=waiting`` result; call again. On ``state=ask``, ``requests`` lists
    every open request: answer all of them before waiting again.
    """
    handle = str(wait_handle or "").rstrip("/").rsplit("/", 1)[-1]
    if not handle.startswith("wh_"):
        raise ValueError("wait_handle must be a wh_... handle or wait_url")
    if not 1 <= float(timeout_seconds) <= 300:
        raise ValueError("timeout_seconds must be between 1 and 300")
    if not 0 <= int(ask_coalesce_ms) <= 5000:
        raise ValueError("ask_coalesce_ms must be between 0 and 5000")
    return await hub.wait_with_routing_reviews(handle, timeout_seconds, ask_coalesce_ms=ask_coalesce_ms)


async def _respond_to_subagent_impl(
    session_id: str,
    answer: Optional[str] = None,
    decision: Optional[str] = None,
    option_index: Optional[int] = None,
    custom_input: Optional[str] = None,
    deny_reason: Optional[str] = None,
    request_id: Optional[str] = None,
    approval_principle: Optional[str] = None,
    principle_one_off: bool = False,
    principle_group_scope: bool = False,
    agent_entry: bool = True,
) -> Dict[str, Any]:
    session = hub.sessions.get(session_id)
    if not session:
        raise ValueError(f"Session '{session_id}' not found in active sessions.")
    # Native questions use request-id idempotency even after the panel closed.
    # A retry via the answer alias must never become a new ordinary message.
    pending = getattr(session, "pending_interaction", None) or {}
    prior = getattr(session, "_responded_request_ids", {}).get(request_id, {})
    if (getattr(session, "engine", None) == "codex" and answer is not None
            and (pending.get("kind") == "question" or prior.get("interaction_kind") == "question")
            and decision is None and option_index is None and custom_input is None):
        if pending.get("options") and str(answer).strip().isdigit():
            option_index = int(str(answer).strip())
        else:
            custom_input = answer
        answer = None
    if (
        answer is not None
        and decision is None
        and option_index is None
        and custom_input is None
        and deny_reason is None
    ):
        # Free text does not get a private lane. When it lands on a pending approval it is routed
        # through `respond_to_interaction`, so it has to carry exactly what `--decision` carries:
        # the principle fields and the audience that makes a principle mandatory. Otherwise
        # `answer="approve"` would be a second, ungated door into the same key press.
        action_result = await hub.deliver_parent_message(
            session_id=session_id, text=answer, request_id=request_id, also_write_pty=True,
            deny_reason=deny_reason,
            approval_principle=approval_principle,
            principle_one_off=bool(principle_one_off),
            principle_group_scope=bool(principle_group_scope),
            require_principle=bool(agent_entry),
        )
    else:
        effective_decision = decision
        effective_custom_input = custom_input if custom_input is not None else answer
        if (
            decision is None
            and custom_input is None
            and answer is not None
            and deny_reason is not None
        ):
            ans_norm = str(answer).strip().lower().replace(" ", "_")
            if ans_norm in APPROVAL_DENY_DECISIONS or ans_norm == "拒绝":
                effective_decision = "deny"
                effective_custom_input = None
        action_result = await hub.respond_to_interaction(
            session_id=session_id, decision=effective_decision, option_index=option_index,
            custom_input=effective_custom_input,
            deny_reason=deny_reason,
            request_id=request_id,
            approval_principle=approval_principle,
            principle_one_off=bool(principle_one_off),
            principle_group_scope=bool(principle_group_scope),
            # Agent entry points (`agent_entry=True` -> `require_principle=True`) require a usable
            # `deny_reason` / `custom_input` on every approval denial (escalated or not) and a
            # usable `approval_principle` on reviewer escalations. Human console entries
            # (`agent_entry=False`) stay optional for both, while still recording any filled
            # principle and auto-sending any provided `deny_reason` / `custom_input`.
            require_principle=bool(agent_entry),
        )
    # A Doubao auto-recovery replaces the session object under the same id while this answer was in
    # flight, so the handle is read from the LIVE object first; only a session without any handle
    # gets a new wait contract, and it is written to the live object the caller will poll.
    live_session = hub.sessions.get(session_id) or session
    handle = _live_wait_handle(live_session)
    if handle:
        wait = {"wait_handle": handle, "wait_url": f"{hub_api_base_url()}/api/wait/{handle}"}
    else:
        wait = await _wait_contract([session_id], turn_ids={session_id: live_session.turn_id})
        live_session.wait_handle = wait["wait_handle"]
    reply_keys = RESPOND_REPLY_KEYS
    if action_result.get("delivered") is False:
        reply_keys += ("reason", "recovery_hint", "recovery_required", "pty_written")
    return {**_control_status(live_session, accepted=bool(action_result.get("ok", True))), **wait,
            "response": {key: action_result[key] for key in reply_keys if key in action_result}}


# What a respond reply echoes from the interaction answer. The chosen option (1-based index, label,
# the action it maps to, and the asked-for action when the hub downgraded it) lets the parent check
# what was really selected; the wait-handle refactor (0168939) had dropped them.
RESPOND_REPLY_KEYS = (
    "delivered", "response_state", "resolved_request_id", "idempotent",
    "chosen_option_index", "chosen_label", "approval_action", "requested_approval_action",
    # How a denied approval's rejection reason is delivered (`inline`, `scheduled`,
    # `pending_confirmation`, `not_applicable`).
    "deny_reason_delivery",
    # The principle this answer stored as standing guidance, when the parent gave one (or the
    # `principle_recorded`/`principle_id` proof that it became a permit or a forbid).
    "principle_recorded", "notes",
)


@mcp.tool()
async def respond_to_subagent(
    session_id: str,
    answer: Optional[str] = None,
    decision: Optional[str] = None,
    option_index: Optional[int] = None,
    custom_input: Optional[str] = None,
    deny_reason: Optional[str] = None,
    request_id: Optional[str] = None,
    approval_principle: Optional[str] = None,
    principle_one_off: bool = False,
    principle_group_scope: bool = False,
    wait_seconds: float = 8.0,  # deprecated compatibility field; never blocks
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """Answer a question/approval once, or deliver ordinary feedback, by request_id.

    Every approval denial MUST provide a concrete ``deny_reason`` (or ``custom_input``), which the
    Hub automatically sends to the subagent after denying so it continues working instead of
    stopping; empty text or bare fillers are refused with ``deny_reason_required`` and no key is
    pressed.

    ``approval_principle`` is required for BOTH ``approve`` and ``deny``/``decline`` when the
    request was escalated by the approval reviewer (`escalated_by_reviewer` / `principle_required`
    in the `ask` entry): one sentence guiding the auto-approver on what to allow or forbid in
    future similar requests (scope, reason, and boundary). Without a usable principle the answer
    is refused with `principle_required` and no key is sent. ``principle_one_off`` stores it as
    audit history only; ``principle_group_scope`` shares it with the session's group.

    ``wait_seconds`` is deprecated and ignored for waiting; use ``wait_url``.
    """
    return await _respond_to_subagent_impl(
        session_id=session_id, answer=answer, decision=decision,
        option_index=option_index, custom_input=custom_input, deny_reason=deny_reason,
        request_id=request_id, approval_principle=approval_principle,
        principle_one_off=principle_one_off, principle_group_scope=principle_group_scope,
    )


@mcp.tool()
async def respond_to_subagents(
    responses: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Answer up to 50 pending requests independently and report each outcome.

    Each item has session_id, request_id and the same answer fields as respond_to_subagent:
    decision, option_index, answer, custom_input or deny_reason (required on every approval deny
    and auto-sent to the worker), plus approval_principle / principle_one_off /
    principle_group_scope for a request the reviewer escalated. One invalid item does not stop
    the others.
    """
    if len(responses) > 50:
        raise ValueError("responses may contain at most 50 entries")
    outcomes = []
    wait_handles = []
    for item in responses:
        try:
            if not isinstance(item, dict):
                raise ValueError("response entry must be an object")
            session_id = item.get("session_id")
            request_id = item.get("request_id")
            if not session_id or not request_id:
                raise ValueError("session_id and request_id are required")
            result = await _respond_to_subagent_impl(
                session_id=str(session_id), request_id=str(request_id),
                answer=item.get("answer"), decision=item.get("decision"),
                option_index=item.get("option_index"), custom_input=item.get("custom_input"),
                deny_reason=item.get("deny_reason"),
                approval_principle=item.get("approval_principle"),
                principle_one_off=bool(item.get("principle_one_off")),
                principle_group_scope=bool(item.get("principle_group_scope")),
            )
            if result.get("wait_handle"):
                wait_handles.append(result["wait_handle"])
            outcomes.append({"session_id": session_id, "request_id": request_id, "ok": True, "result": result})
        except ApprovalPrincipleRequired as exc:
            # Same typed refusal as the HTTP single-respond path (api_parent_respond): the caller
            # must be able to tell `incomplete_command_cannot_approve` / `principle_required` from
            # any other failure by code, not by parsing the sentence.
            outcomes.append({"session_id": item.get("session_id") if isinstance(item, dict) else None,
                             "request_id": item.get("request_id") if isinstance(item, dict) else None,
                             "ok": False, "error": exc.code, "code": exc.code,
                             "reason_code": exc.reason_code, "detail": exc.detail,
                             "message": exc.message})
        except Exception as exc:
            outcomes.append({"session_id": item.get("session_id") if isinstance(item, dict) else None,
                             "request_id": item.get("request_id") if isinstance(item, dict) else None,
                             "ok": False, "error": str(exc)})
    return {"responses": outcomes, "wait_handles": list(dict.fromkeys(wait_handles))}


@mcp.tool()
async def summarize_subagent_transcript(session_id: str) -> Dict[str, Any]:
    """Summarize native records as key_thoughts, recent_actions, latest_conclusion and digest_markdown.
    Terminal borders, spinners and status bars are filtered. A summary alone does not prove completion.
    Never to watch a running worker (wait on wait_url)."""
    return await hub.summarize_transcript(session_id=session_id)


@mcp.tool()
async def read_subagent_screen(
    session_id: str,
    max_lines: int = 80,
    include_raw_tui: bool = False,
) -> Dict[str, Any]:
    """Read status, a transcript summary and sanitized terminal output.
    Set include_raw_tui=true only when raw terminal characters are needed for diagnosis.
    Never just to watch a running worker (wait on wait_url)."""
    transcript_summary = await hub.summarize_transcript(session_id=session_id)
    session = hub.sessions.get(session_id)
    if session:
        raw_txt = session.read_screen(max_lines=max_lines).text
        res: Dict[str, Any] = {
            "session_id": session.session_id,
            "profile_id": session.profile_id,
            "status": session.status,
            "step_count": max(session.step_count, transcript_summary.get("step_count", 0)),
            "current_activity": session.current_activity,
            "pending_question_id": (hub.parent_pending_interaction(session) or {}).get("request_id"),
            "final_response": session.final_response,
            "recent_events": hub.get_worker_events(session_id=session_id, after_seq=0)[-10:],
            "transcript_summary": transcript_summary,
            "sanitized_screen_lines": sanitize_tui_screen_text(raw_txt, max_lines=25, engine=session.engine),
            # K6: the noisy line filter strips the composer, so a parent could not see text that was
            # typed but never sent. Report that one row separately; the sanitising stays as it was.
            "input_line": HubSessionManager._tui_input_line(raw_txt, session.engine),
            # K1: whether the engine is still starting up, so "the text is in the box and Enter did
            # nothing" can be read as the known boot race instead of a broken session.
            "busy_indicator": HubSessionManager._tui_busy_indicator(raw_txt, session.engine),
        }
        if include_raw_tui:
            res["raw_screen_text"] = raw_txt
        return res

    persisted = await hub.db.get_session_record(session_id)
    if not persisted:
        raise ValueError(f"Session '{session_id}' not found.")
    # Archive spec §5: an archived session's screen is the last_screen the final record kept.
    last_screen = persisted.get("last_screen") or ""
    if last_screen:
        raw_txt = last_screen
        sanitized_lines = last_screen.splitlines()[-25:]
    else:
        raw_txt = "\n".join((persisted.get("scrollback_text") or "").splitlines()[-max_lines:])
        sanitized_lines = sanitize_tui_screen_text(
            raw_txt, max_lines=25, engine=persisted.get("engine") or ""
        )
    res = {
        "session_id": session_id,
        "profile_id": persisted.get("profile_id"),
        "status": persisted.get("status"),
        "end_reason": persisted.get("end_reason"),
        "resumable": bool(persisted.get("resumable")),
        "resume_block_reason": persisted.get("resume_block_reason") or "",
        "step_count": max(persisted.get("step_count", 0), transcript_summary.get("step_count", 0)),
        "current_activity": persisted.get("current_activity", ""),
        **turn_response_fields(persisted, transcript_summary),
        "transcript_summary": transcript_summary,
        "sanitized_screen_lines": sanitized_lines,
        # K6: an ended record has no live composer to report; the field stays null so a caller can
        # read it the same way on both paths, and the archived final answer is named as its source.
        "input_line": None,
    }
    if include_raw_tui:
        res["raw_screen_text"] = raw_txt
    return res


@mcp.tool()
async def list_active_sessions(
    include_historical: bool = False,
    limit: int = 25,
    view: str = "compact",
    wait_handle: Optional[str] = None,
    session_ids: Optional[List[str]] = None,
    status_filter: Optional[List[str]] = None,
    mine: bool = False,
) -> Dict[str, Any]:
    """List sessions; compact is the default and full preserves the legacy payload.

    Each compact entry names spawned_by: {"session_id", "title"} when a hub session spawned it,
    {"process", "pid"} for a parent outside the hub, null when unknown (console launches, older
    sessions). mine=true keeps only sessions the calling parent spawned: the same hub session, or
    the same external process (a restarted parent is a new process).

    Concurrency: spawns the limits are holding back are listed too, with status "queued", and a
    launch that already left the queue but is still starting is listed as "starting" (never
    missing for the length of the spawn). Both count towards active_count (they are admitted work,
    not history) and only the waiting ones are counted in queued_count. Every entry -- compact or
    full -- carries status, group, turn_open, and queue (the place in line for a queued one, null
    for a live session or one that is starting). mine=true filters queued entries by the same
    spawned_by rule. Not a progress poll: watch a running worker via wait_url only.
    """
    if view not in {"compact", "full"}:
        raise ValueError("view must be compact or full")
    caller = await _mcp_caller() if mine else None
    if mine and _shared_caller_without_session(caller):
        raise ValueError("mine=true：共享 Codex 后端的 MCP 会话身份不可用")
    if mine and caller is None:
        raise ValueError("mine=true needs a caller the hub can identify (a loopback MCP connection on Windows)")
    active = []
    for session in hub.sessions.values():
        item = session.to_dict()
        item["pending_interaction"] = hub.parent_pending_interaction(session)
        if not item["pending_interaction"]:
            item["pending_question_id"] = None
        item.setdefault("effective_model", getattr(session, "effective_model", None) or getattr(session, "model", None))
        snapshot_only = {"profile_snapshot": getattr(session, "profile_snapshot", None)}
        item["spawned_by"] = _spawned_by_view(snapshot_only)
        if mine and not same_caller(caller, _recorded_caller(snapshot_only)):
            continue
        active.append(item)
    for entry in list(hub.queued_launches.values()):
        # The ticket already mirrors a session record, so one loop gives both surfaces one shape.
        item = entry.to_dict(hub)
        item.setdefault("effective_model", entry.effective_model)
        snapshot_only = {"profile_snapshot": entry.profile_snapshot}
        item["spawned_by"] = _spawned_by_view(snapshot_only)
        if mine and not same_caller(caller, _recorded_caller(snapshot_only)):
            continue
        active.append(item)
    for entry in list(hub._launching_queued.values()):
        # P1-1: a launch that left the queue is still admitted work, listed as "starting" so a
        # parent's own spawn never disappears from its own list for the length of the spawn.
        item = hub._launching_view(entry)
        item.setdefault("effective_model", entry.effective_model)
        snapshot_only = {"profile_snapshot": entry.profile_snapshot}
        item["spawned_by"] = _spawned_by_view(snapshot_only)
        if mine and not same_caller(caller, _recorded_caller(snapshot_only)):
            continue
        active.append(item)
    queued_count = sum(1 for s in active if str(s.get("status") or "") == "queued")
    wanted = set(str(x) for x in session_ids or [])
    if wait_handle:
        handle = str(wait_handle).rstrip("/").rsplit("/", 1)[-1]
        group_ids = set(await _wait_inbox_session_ids(handle))
        wanted = (wanted & group_ids) if wanted else group_ids
    if wanted:
        active = [s for s in active if s.get("session_id") in wanted]
    if status_filter:
        allowed = set(status_filter)
        active = [s for s in active if s.get("status") in allowed]
        queued_count = sum(1 for s in active if str(s.get("status") or "") == "queued")
    def compact(s):
            pending = s.get("pending_interaction") or {}
            prompt = pending.get("prompt") or pending.get("command_or_prompt") or pending.get("command") or ""
            final = s.get("final_response")
            has_final = bool(s.get("has_final_response")) if "has_final_response" in s else bool(final)
            entry = {"session_id": s.get("session_id"), "title": s.get("title"), "agent_type": s.get("profile_id") or s.get("engine"), "model": s.get("effective_model") or s.get("model") or "", "status": s.get("status"), "current_activity": str(s.get("current_activity") or "")[:120], "step_count": s.get("step_count", 0), "final_response_exists": has_final, "final_response_length": len(final or "") if final is not None else 0, "cwd": s.get("cwd"), "updated_at": s.get("last_output_at") or s.get("ended_at") or s.get("created_at"), "spawned_by": s["spawned_by"] if "spawned_by" in s else _spawned_by_view(s), "group": s.get("group") or "", "turn_open": bool(s.get("turn_open")), "queue": s.get("queue")}
            if pending:
                entry["open_request"] = {"request_id": pending.get("request_id"), "kind": pending.get("kind"), "prompt": str(prompt)[:120]}
            entry.update(parent_turn_outcome_fields(s))
            for key in ("routing_review_status", "routing_review_verdict"):
                if key in s:
                    entry[key] = s[key]
            return entry
    if view == "compact":
        historical = []
        if include_historical:
            historical = await hub.db.list_persisted_sessions(limit=limit, include_archived=False, consistent=False)
            # A queued launch owns a row too: it must not show up as an ended session beside itself.
            historical = [s for s in historical if str(s.get("status") or "") != "queued"]
            if wanted:
                historical = [s for s in historical if s.get("session_id") in wanted]
            if status_filter:
                historical = [s for s in historical if s.get("status") in allowed]
            if mine:
                historical = [s for s in historical if same_caller(caller, _recorded_caller(s))]
        await _decorate_sessions(active + historical, compact=True)
        return {"global_seq": hub.global_seq, "active_count": len(active), "queued_count": queued_count, "active_sessions": [compact(s) for s in active], "historical_sessions": [compact(s) for s in historical]}
    result: Dict[str, Any] = {
        "global_seq": hub.global_seq,
        "active_count": len(active),
        "queued_count": queued_count,
        "active_sessions": active,
    }
    if include_historical:
        # Spec §6: list_active_sessions stays "live + ended-in-memory"; archived records are listed
        # by list_archived_sessions.
        persisted = await hub.db.list_persisted_sessions(limit=limit, include_archived=False, consistent=False)
        persisted = [s for s in persisted if str(s.get("status") or "") != "queued"]
        if mine:
            persisted = [s for s in persisted if same_caller(caller, _recorded_caller(s))]
        result["persisted_sessions"] = persisted
    await _decorate_sessions(active + result.get("persisted_sessions", []))
    return result


async def _wait_inbox_session_ids(handle: str) -> List[str]:
    fn = getattr(hub.wait_inbox, "session_ids_for_async", None)
    if fn is not None:
        result = fn(handle)
        return await result if inspect.isawaitable(result) else result
    return hub.wait_inbox.session_ids_for(handle)


COLLECTED_FINALS_DIRNAME = "collected_finals"
_COLLECTED_FINAL_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_COLLECT_PREVIEW_HEAD_WEIGHT = 1200
_COLLECT_PREVIEW_TOTAL_WEIGHT = 2800


def _hub_data_root() -> Path:
    current_hub = globals().get("hub")
    data_dir = getattr(current_hub, "data_dir", None) if current_hub is not None else None
    return Path(data_dir if data_dir is not None else DATA_DIR).resolve()


def _collected_final_filename(session_id: str) -> str:
    raw = str(session_id or "")
    safe = _COLLECTED_FINAL_UNSAFE_RE.sub("_", raw).strip(".")
    if not safe:
        safe = "session"
    if safe != raw or len(safe) > 120:
        digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        safe = f"{safe[:100]}_{digest}"
    return f"{safe}.md"


def _atomic_write_collected_final(session_id: str, text: str) -> Path:
    directory = (_hub_data_root() / COLLECTED_FINALS_DIRNAME).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    target = (directory / _collected_final_filename(session_id)).resolve()
    if target.parent != directory:
        raise ValueError("collected final path escapes the data folder")
    fd, tmp_name = tempfile.mkstemp(prefix=".collected-", suffix=".tmp", dir=str(directory))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tmp_path.open("w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _truncated_final_preview(full: str, full_path: Path, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    path_text = str(full_path)

    def marker(omitted: int) -> str:
        return f"\n...[truncated {omitted} chars; full text at {path_text}]...\n"

    omitted = max(0, len(full) - max_chars)
    head = tail = 0
    for _ in range(4):
        banner = marker(omitted)
        budget = max_chars - len(banner)
        if budget <= 0:
            return full[:max_chars]
        head = (budget * _COLLECT_PREVIEW_HEAD_WEIGHT) // _COLLECT_PREVIEW_TOTAL_WEIGHT
        tail = budget - head
        new_omitted = max(0, len(full) - head - tail)
        if new_omitted == omitted:
            break
        omitted = new_omitted
    banner = marker(max(0, len(full) - head - tail))
    if head + len(banner) + tail > max_chars:
        overflow = head + len(banner) + tail - max_chars
        if tail >= overflow:
            tail -= overflow
        else:
            head = max(0, head - (overflow - tail))
            tail = 0
        banner = marker(max(0, len(full) - head - tail))
    preview = full[:head] + banner + (full[-tail:] if tail > 0 else "")
    if len(preview) > max_chars:
        return preview[:max_chars]
    return preview


@mcp.tool()
async def collect_and_terminate(
    wait_handle: Optional[str] = None,
    session_ids: Optional[List[str]] = None,
    only_completed: bool = True,
    max_chars: int = 3000,
) -> Dict[str, Any]:
    """Collect final answers and close sessions; only_completed=False also closes running sessions.

    A running session closed this way has no answer: its entry says interrupted=true,
    final_response="" and carries a progress block (how far the worker got, as terminate_subagent
    reports it).

    Concurrency: a session still in the spawn queue has no answer and must not be cancelled
    accidentally. only_completed=True therefore leaves it alone (it lands in skipped with
    reason="queued"); only_completed=False does cancel its ticket and returns it with
    interrupted=true, cancelled=true and final_response="".
    """
    if bool(wait_handle) == bool(session_ids):
        raise ValueError("provide exactly one of wait_handle or session_ids")
    if max_chars < 0:
        raise ValueError("max_chars must be non-negative")
    if wait_handle:
        handle = str(wait_handle).rstrip("/").rsplit("/", 1)[-1]
        ids = await _wait_inbox_session_ids(handle)
    else:
        ids = list(dict.fromkeys(str(x) for x in session_ids or []))
    turns = {}
    if wait_handle:
        try:
            turn_fn = getattr(hub.wait_inbox, "turn_ids_for_async", None)
            if inspect.iscoroutinefunction(turn_fn):
                turns = await turn_fn(handle)
            else:
                turns = hub.wait_inbox.turn_ids_for(handle)
        except Exception:
            pass
    for sid in ids:
        member = hub.sessions.get(sid) or hub.queued_launches.get(sid) or hub._launching_queued.get(sid)
        if member and not turns.get(sid):
            turns[sid] = getattr(member, "turn_id", None)
    turns.update(await _persisted_turns([sid for sid in ids if sid not in turns]))
    collected, skipped, cwd_dirs = [], [], set()
    # `cancelled` is a done state: a queue ticket this call cancelled (or that expired) ends its
    # turn without an answer, and `only_completed` must treat it as finished rather than as a member
    # still waiting for one.
    done_states = _SESSION_DONE_STATUSES
    for sid in ids:
        try:
            queued = hub.queued_launches.get(sid)
            if queued is not None:
                if only_completed:
                    # Nothing has run, so there is nothing to collect and nothing to cancel.
                    skipped.append({"session_id": sid, "status": "queued", "reason": "queued"})
                    continue
                if queued.cwd:
                    cwd_dirs.add(str(queued.cwd))
                await hub.close_session(sid, source="mcp")
                collected.append({"session_id": sid, "status": "queued", "interrupted": True,
                                  "cancelled": True, "final_response": "", "full_length": 0,
                                  "truncated": False, "already_closed": False})
                continue
            sess = hub.sessions.get(sid)
            rec = sess.to_dict() if sess else await hub.db.get_session_record(sid)
            if not rec:
                skipped.append({"session_id": sid, "status": "missing"})
                continue
            status = rec.get("status")
            if only_completed and status not in done_states:
                skipped.append({"session_id": sid, "status": status})
                continue
            already_closed = sess is None
            if sess is not None and status in MID_TURN_STATUSES:
                stopped = await _terminate_mid_turn(sess)
                if rec.get("cwd"):
                    cwd_dirs.add(str(rec["cwd"]))
                if stopped["interrupted"]:
                    collected.append({"session_id": sid, "status": status, "interrupted": True,
                                      "final_response": "", "full_length": 0, "truncated": False,
                                      "already_closed": False, "progress": stopped["progress"]})
                    continue
                # The turn ended on its own while it was being stopped: its answer is collected.
                rec, full = sess.to_dict(), stopped.get("final_response") or ""
                status = rec.get("status")
            elif already_closed:
                full = rec.get("final_response") or ""
            else:
                info = await hub.get_subagent_final_response(sid)
                full = info.get("final_response") or ""
                await hub.close_session(sid, source="mcp")
            if rec.get("cwd"):
                cwd_dirs.add(str(rec["cwd"]))
            if len(full) > max_chars:
                entry = {"session_id": sid, "status": status, "final_response": "",
                         "full_length": len(full), "truncated": True,
                         "already_closed": already_closed}
                try:
                    full_path = _atomic_write_collected_final(sid, full)
                except (OSError, UnicodeError) as exc:
                    logger.warning("could not write full final response for %s: %s", sid, exc)
                    entry["final_response"] = full[:max_chars]
                else:
                    entry["full_path"] = str(full_path)
                    entry["final_response"] = _truncated_final_preview(full, full_path, max_chars)
                entry["hint"] = "Call get_subagent_final_response for the rest."
            else:
                entry = {"session_id": sid, "status": status, "final_response": full,
                         "full_length": len(full), "truncated": False,
                         "already_closed": already_closed}
            entry.update(parent_turn_outcome_fields(rec))
            collected.append(entry)
        except Exception as exc:
            collected.append({"session_id": sid, "error": str(exc)})
    from cwd_git_status import collect_git_status
    git_status = await collect_git_status(sorted(cwd_dirs))
    await _decorate_sessions(collected + skipped, turns=turns)
    return {"collected": collected, "skipped": skipped, "git_status": git_status}


# A session in one of these is in the middle of a turn: its newest text is progress, not an answer.
# `recovering` is the Doubao auto-recovery state: the turn a parent is awaiting is still open (its
# process is coming back), so a poll here must not read the crash as the turn's answer either.
MID_TURN_STATUSES = ("starting", "running", "waiting_parent", "recovering")


def _this_turns_answer(session) -> Optional[str]:
    """The answer the current turn produced, if it has one (an earlier turn's answer is not it)."""
    if session.final_response and not session.final_response_from_previous_turn:
        return session.final_response
    return None


async def _close_with_answer(session_id: str, closed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Close a session that is between turns (unless `closed` says it already is) and return its answer."""
    result = closed if closed is not None else await hub.close_session(session_id, source="mcp")
    final_info = await hub.get_subagent_final_response(session_id)
    return {
        "terminated": True,
        "session_id": session_id,
        **({"codex_cancel": result["codex_cancel"]} if "codex_cancel" in result else {}),
        "was_alive": result.get("was_alive"),
        "status": result.get("status"),
        # The consistent get_subagent_final_response read flushed the close.
        "persisted_in_sqlite": True,
        "interrupted": False,
        "final_response": final_info.get("final_response"),
        "final_response_source": final_info.get("final_response_source"),
        "step_count": final_info.get("step_count"),
    }


async def _terminate_mid_turn(session) -> Dict[str, Any]:
    """Stop a session mid-turn and report how far it got, never as its answer.

    The turn can still end on its own while this runs (the summary read and the close both wait):
    then the reply is the normal one, interrupted=false with the answer.
    """
    session_id = session.session_id
    status_before, activity = session.status, session.current_activity
    previous_answer = getattr(session, "previous_turn_answer", None)
    if not previous_answer and session.final_response_from_previous_turn:
        previous_answer = session.final_response
    answer_before = _this_turns_answer(session)
    # Summarised before the close: a running session's summary never becomes its final response.
    try:
        summary = await hub.summarize_transcript(session_id)
    except Exception as exc:
        summary = {"summary_error": str(exc)}
    if session.status not in MID_TURN_STATUSES or _this_turns_answer(session) != answer_before:
        return await _close_with_answer(session_id)
    if "last_assistant_text" in summary:
        last_text = summary.get("last_assistant_text")
    else:
        # Engines without a separate field: their conclusion, unless it is a stored earlier answer.
        last_text = summary.get("latest_conclusion")
    if last_text and last_text in (session.final_response, previous_answer):
        last_text = None
    result = await hub.close_session(session_id, source="mcp")
    if _this_turns_answer(session) != answer_before:
        return await _close_with_answer(session_id, closed=result)
    # A global pending count also includes unrelated sessions. Wait only for
    # the writes accepted through this close, using the bounded SQLite barrier.
    try:
        await hub.db.flush()
        persisted = True
    except PersistenceUnavailable:
        persisted = False
    from cwd_git_status import collect_git_status
    progress = {
        "note": "Stopped mid-turn: this is how far the worker got, not its answer.",
        "status_before": status_before,
        "current_activity": activity,
        "step_count": max(int(session.step_count or 0), int(summary.get("step_count") or 0)),
        "last_assistant_text": last_text,
        "assistant_messages_after_last_text": summary.get("assistant_messages_after_last_text"),
        "recent_actions": list(summary.get("recent_actions") or [])[-8:],
        "last_thought": (list(summary.get("key_thoughts") or []) or [None])[-1],
        "files_changed": list(session.files_changed or [])[-30:],
    }
    if previous_answer:
        progress["previous_turn_answer"] = previous_answer
        progress["previous_turn_id"] = getattr(session, "previous_turn_id", None)
    if summary.get("summary_error"):
        progress["summary_error"] = summary["summary_error"]
    return {
        "terminated": True,
        "session_id": session_id,
        **({"codex_cancel": result["codex_cancel"]} if "codex_cancel" in result else {}),
        "was_alive": result.get("was_alive"),
        "status": result.get("status"),
        "persisted_in_sqlite": persisted,
        "outcome": result.get("status") or "interrupted",
        "interrupted": True,
        "final_response": None,
        "final_response_source": None,
        "progress": progress,
        "git_status": await collect_git_status([str(session.cwd)]) if session.cwd else {},
    }


@mcp.tool()
async def terminate_subagent(session_id: str) -> Dict[str, Any]:
    """
    Stop a subagent process and queue its answer, terminal history and tool trace for persistence.
    Results remain readable with get_subagent_final_response.
    A session stopped mid-turn returns interrupted=true, final_response=null and a progress block
    (last assistant text and how old it is, recent actions, activity, files changed, the cwd's git
    status): how far the worker got, not its answer. If the turn ends on its own during the call,
    the reply is the normal one: interrupted=false with the answer.

    Concurrency: a session still in the spawn queue has no process, so this cancels its queue
    ticket instead of killing anything and answers terminated=true, cancelled=true,
    was_alive=false, status="queued". One whose launch is already in flight is the same case with
    status="starting": the launch is cancelled and closed when its spawn returns.
    """
    queued = hub.queued_launches.get(session_id)
    if queued is not None:
        await hub.close_session(session_id, source="mcp")
        return {
            "terminated": True,
            "session_id": session_id,
            "cancelled": True,
            "was_alive": False,
            "status": "queued",
            "interrupted": True,
            "final_response": None,
            "note": "该会话尚在排队中，未启动：已取消排队，没有进程被终止。",
        }
    if session_id in hub._launching_queued:
        # P1-1: the launch is in flight (out of the queue, process not registered yet). Mark it
        # rather than read a row that is still "queued": the launch closes its own session as soon
        # as the spawn returns, so no process survives a terminate that raced the dequeue.
        await hub.close_session(session_id, source="mcp")
        return {
            "terminated": True,
            "session_id": session_id,
            "cancelled": True,
            "was_alive": False,
            "status": "starting",
            "interrupted": True,
            "final_response": None,
            "note": "该会话正在启动（已出队，进程尚未就绪）：已取消本次启动，进程就绪后立即关闭。",
        }
    session = hub.sessions.get(session_id)
    if not session:
        persisted = await hub.db.get_session_record(session_id)
        if persisted:
            return {
                "terminated": True,
                "session_id": session_id,
                "note": "Session was already closed; its final_response remains available in SQLite.",
                "final_response": persisted.get("final_response"),
            }
        raise ValueError(f"Session '{session_id}' not found.")

    if session.status in MID_TURN_STATUSES:
        return await _terminate_mid_turn(session)
    # K5: the parent agent ended it, so the lifecycle event says 主 Agent, not 用户.
    return await _close_with_answer(session_id)




# Parent MCP app and Hub lifespan
mcp_parent_app = mcp.http_app(path="/mcp", transport="streamable-http")


@asynccontextmanager
async def combined_lifespan(app_instance: FastAPI):
    async with AsyncExitStack() as stack:
        await hub.start()
        stack.push_async_callback(hub.archive_all_sessions_on_shutdown)
        await stack.enter_async_context(mcp_parent_app.lifespan(app_instance))
        git_identity_cache.start()
        try:
            yield
        finally:
            await git_identity_cache.stop()
            await hub.archive_all_sessions_on_shutdown()


app = FastAPI(
    title="MCP Non-Headless Sub-Agent Hub (Bidirectional + Telemetry + SQLite)",
    lifespan=combined_lifespan,
)


API_V2_PREFIX = "/api/v2/"
V2_HTTP_ERRORS = {
    400: "invalid", 401: "unauthenticated", 403: "denied",
    404: "unknown", 405: "invalid", 503: "unavailable",
}


def _v2_http_error(status, headers=None):
    token = V2_HTTP_ERRORS.get(status, "unavailable" if status >= 500 else "invalid")
    return JSONResponse(v2_error(status, token)[1], status_code=status,
                        headers={**(headers or {}), "Cache-Control": "no-store"})


@app.exception_handler(StarletteHTTPException)
async def hub_http_exception(request: Request, exc: StarletteHTTPException):
    if request.scope["path"].startswith(API_V2_PREFIX):
        return _v2_http_error(exc.status_code, exc.headers)
    return await http_exception_handler(request, exc)


@app.exception_handler(PersistenceUnavailable)
async def persistence_unavailable_handler(request: Request, exc: PersistenceUnavailable):
    if request.scope["path"].startswith(API_V2_PREFIX):
        return _v2_http_error(503, {"Retry-After": "1"})
    return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "1"})


def _is_hub_probe(request: Request) -> bool:
    return (request.url.path in {"/health", "/api/hub/info", "/api/hub/shutdown",
                                 "/api/hub/graceful-restart", "/api/hub/restart-status"}
            or (request.method == "GET" and request.url.path in DESKTOP_UPDATE_STATUS_PATHS))


def _is_desktop_update_write(request: Request) -> bool:
    return request.method == "POST" and request.url.path in DESKTOP_UPDATE_WRITE_PATHS


def _is_direct_local_request(request: Request, *, require_origin: bool = False) -> bool:
    if not request.client:
        return False
    try:
        if not ip_address(request.client.host).is_loopback:
            return False
    except ValueError:
        return False
    if any(name == "forwarded" or name.startswith("x-forwarded-") for name in request.headers):
        return False
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    host = _parse_http_origin(f"{request.scope['scheme']}://{hosts[0]}")
    if host is None or not _is_loopback(host[1]):
        return False
    origins = request.headers.getlist("origin")
    if not origins:
        return not require_origin
    return len(origins) == 1 and _parse_http_origin(origins[0]) == host


@app.middleware("http")
async def reject_work_during_shutdown(request: Request, call_next):
    if hub._shutting_down and not (_is_hub_probe(request) or _is_desktop_update_write(request)):
        if request.url.path.startswith(API_V2_PREFIX):
            return _v2_http_error(503)
        if getattr(hub, "_planned_restart", False):
            # A restart, not a stop: the caller should retry, not treat the hub as gone for good.
            return JSONResponse({"detail": "Hub 正在重启", "restarting": True},
                                status_code=503, headers={"Retry-After": "1"})
        return JSONResponse({"detail": "Hub 正在关闭"}, status_code=503,
                            headers={"Retry-After": "1"})
    return await call_next(request)


@app.middleware("http")
async def hold_requests_during_restart_resume(request: Request, call_next):
    # After a deliberate restart (resume_on_start.json) the hub resumes the interrupted sessions
    # once its port is open. Until that is done (at most 30 s) callers wait here instead of
    # seeing those sessions interrupted or racing the resume; the desktop app's probes do not.
    if (hub.restart_resume_gate.is_open or _is_hub_probe(request)
            or (hub._shutting_down and _is_desktop_update_write(request))):
        return await call_next(request)
    if request.url.path.startswith("/api/wait/"):
        # A long poll is the one request that must not hang for the whole resume: answer 503 with
        # Retry-After, and the waiter (tools/hub_wait.py) retries until the resume is done.
        if await hub.restart_resume_gate.wait_bounded(5.0):
            return await call_next(request)
        return JSONResponse({"detail": "Hub 正在恢复会话", "restarting": True},
                            status_code=503, headers={"Retry-After": "1"})
    await hub.restart_resume_gate.wait()
    return await call_next(request)


class LoopbackRequestGuard(BaseLoopbackRequestGuard):
    """Apply the Hub's cache policy to sensitive routes, including guard refusals."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path")
        if scope["type"] == "http" and path.startswith(API_V2_PREFIX):
            headers = Headers(scope=scope)
            hosts, origins = headers.getlist("host"), headers.getlist("origin")
            if path.startswith((API_V2_PREFIX + "commands", API_V2_PREFIX + "dispatch-pauses")):
                if (not self._accepted(scope, hosts, origins)
                        or not v2_commands.exact_origin(scope, hosts, origins, self.allowed_origins)):
                    await v2_commands.response(403, "forbidden")(scope, receive, send)
                    return
                if path.endswith("/"):
                    await v2_commands.response(400, "invalid")(scope, receive, send)
                    return
            if not self._accepted(scope, hosts, origins):
                self._log_refusal(hosts, origins, path)
                await _v2_http_error(403)(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and (
            path in {"/api/routing-critic", "/api/routing-critic/test", "/api/approval-reviewer", "/api/approval-reviewer/test", "/api/hub/restart-result/ack"}
            or (path == "/api/telemetry/events"
                and QueryParams(scope["query_string"]).get("view") == "desktop")
        ):
            async def send_no_store(message: Message) -> None:
                if message["type"] == "http.response.start":
                    MutableHeaders(scope=message)["Cache-Control"] = "no-store"
                await send(message)

            await super().__call__(scope, receive, send_no_store)
        else:
            await super().__call__(scope, receive, send)


# Register the guard last so Host and Origin are checked before the shutdown gates or routes.
app.add_middleware(LoopbackRequestGuard)


@app.post("/api/v2/commands")
@app.get("/api/v2/commands/{command_id}")
@app.get("/api/v2/dispatch-pauses")
async def v2_control(request: Request):
    try:
        return await v2_commands.handle(hub, request, _HUB_API_V2_TOKENS)
    except PersistenceUnavailable:
        return v2_commands.response(503, "unavailable")


async def _v2_get(request: Request, route: str, object_id=None):
    scopes = None
    if "authorization" in request.headers:
        grant = v2_commands.authenticate(request.headers, _HUB_API_V2_TOKENS)
        if grant is None:
            return v2_commands.response(401, "unauthorized")
        scopes = grant["allowed_scopes"]
    async for chunk in request.stream():
        if chunk:
            return v2_commands.response(400, "invalid")
    query = request.query_params
    if len(query.multi_items()) != len(query):
        status, body = v2_error(400, "invalid")
    else:
        try:
            # The existing Hub guard admits loopback clients. Bind any caller credential
            # to continuations without putting it in the cursor or the business log.
            subject = hashlib.sha256(request.headers.get("authorization", "").encode()).hexdigest()
            status, body = await hub.db.v2_read(route, dict(query), subject, object_id, scopes)
        except PersistenceUnavailable:
            status, body = v2_error(503, "unavailable")
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


@app.get("/api/v2/snapshot")
async def v2_snapshot(request: Request):
    return await _v2_get(request, "snapshot")


@app.get("/api/v2/changes")
async def v2_changes(request: Request):
    return await _v2_get(request, "changes")


@app.get("/api/v2/objects/{object_id}")
async def v2_object(request: Request, object_id: str):
    return await _v2_get(request, "objects", object_id)


# ============================================================================
# 3. Durable parent wait URL and independent console telemetry API
# ============================================================================
@app.get("/api/sessions/{session_id}/trace")
async def api_get_session_trace(session_id: str):
    try:
        ticket = hub.queued_launches.get(session_id) or hub._launching_queued.get(session_id)
        if ticket:
            result = hub._console_ticket_view(ticket, launching=session_id in hub._launching_queued)
        else:
            result = await hub.get_subagent_status_and_trace(session_id, console=True)
        live = hub.sessions.get(session_id)
        turns = {session_id: live.turn_id} if live else None
        await _decorate_sessions([result], turns=turns)
        return result
    except ValueError as e:
        return not_found(f"找不到会话 {session_id}")


@app.get("/api/sessions/{session_id}/approval-reviews")
async def api_approval_reviews(session_id: str, limit: int = Query(50, ge=1, le=200)):
    return {"session_id": session_id, "reviews": await hub.db.list_approval_reviews(session_id, limit)}


@app.get("/api/routing-critic")
async def api_get_routing_critic():
    return hub.get_routing_critic_settings()


@app.put("/api/routing-critic")
async def api_put_routing_critic(req: Request):
    if not _is_direct_local_request(req):
        return JSONResponse({"detail": "Direct local request required"}, status_code=403)
    body = await _json_object_body(req, allow_empty=False, reject_duplicates=True)
    if body is None:
        return bad_request("Expected a JSON object with unique fields")
    try:
        return {**hub.save_routing_critic_config(body), "ok": True}
    except ValueError as exc:
        return bad_request(str(exc))
    except OSError:
        return JSONResponse({"detail": "Could not save routing critic settings"}, status_code=503)


@app.post("/api/routing-critic/test")
async def api_test_routing_critic(req: Request):
    if not _is_direct_local_request(req):
        return JSONResponse({"detail": "Direct local request required"}, status_code=403)
    body = await _json_object_body(req, allow_empty=False, reject_duplicates=True)
    if body != {}:
        cfg = hub.routing_critic.config
        return JSONResponse({"ok": False, "latency_ms": 0, "protocol": cfg.protocol,
                             "model": cfg.model, "error_code": "invalid_request"}, status_code=400)
    return await hub.test_routing_critic_config()


@app.get("/api/sessions/{session_id}/routing-review")
async def api_get_routing_review(session_id: str, turn_id: Optional[str] = None):
    try:
        row = await hub.get_routing_review_record(session_id, turn_id, explicit=True)
        if row is None:
            if turn_id is not None or not (
                session_id in hub.sessions or session_id in hub.queued_launches
                or session_id in hub._launching_queued or await hub.db.get_session_record(session_id)
            ):
                return not_found("Routing review not found")
            return {"session_id": session_id, "turn_id": None, "audit": None,
                    "routing_review": {"status": "disabled", "verdict": None,
                                       "reason_code": None, "directive_source": None}}
    except PersistenceUnavailable as exc:
        return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "1"})
    audit = {k: row[k] for k in (
        "agent_type", "engine", "effective_model", "effective_thinking_level", "critic_model",
        "routing_context_digest", "prompt_version", "created_at", "started_at", "finished_at")}
    try:
        fields = json.loads(row.get("truncated_fields_json"))
    except (TypeError, ValueError, RecursionError):
        fields = []
    audit["truncated_fields"] = fields if isinstance(fields, list) else []
    return {"session_id": session_id, "turn_id": row["turn_id"],
            "routing_review": project_review(row), "audit": audit}


@app.get("/api/routing-critic/recent")
async def api_routing_critic_recent(
    req: Request,
    limit: int = Query(50, ge=1, le=200),
    window_hours: int = Query(168, ge=1, le=720),
):
    """Read-only console stats: review coverage, timeouts, verdicts and the newest refusals."""
    if not _is_direct_local_request(req):
        return JSONResponse({"detail": "Direct local request required"}, status_code=403)
    try:
        return await hub.routing_critic_recent(limit=limit, window_hours=window_hours)
    except PersistenceUnavailable as exc:
        return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "1"})


@app.get("/api/approval-reviewer")
async def api_get_approval_reviewer():
    return hub.approval_reviewer_payload()


@app.put("/api/approval-reviewer")
async def api_put_approval_reviewer(req: Request):
    """Validate the whole document first, then commit the key and the profiles file."""
    body = await _json_object_body(req)
    if body is None:
        return bad_request("请求体必须是 JSON 对象。")
    if ("api_key" in body or body.get("clear_saved_key") is True) and not _is_direct_local_request(req):
        return JSONResponse({"detail": "Approval reviewer key changes require a direct local request"},
                            status_code=403)
    try:
        handoffs = hub.save_approval_reviewer_config(body)
    except ValueError as e:
        return bad_request(str(e))
    except RuntimeError:
        return JSONResponse({"ok": False, "detail": "Could not save approval reviewer settings"}, status_code=500)
    payload = {**hub.approval_reviewer_payload(), "ok": True}
    await hub.approval_reviews.publish_revocation(handoffs)
    return payload


@app.post("/api/approval-reviewer/test")
async def api_test_approval_reviewer(req: Request):
    """Probe the saved effective configuration; draft overrides are refused, never merged."""
    body = await _json_object_body(req)
    if body is None or body:
        backend = hub.approval_reviews.config.backend
        return JSONResponse({
            "ok": False, "latency_ms": 0, "protocol": backend.protocol,
            "model": backend.model, "error_code": "invalid_request",
        }, status_code=400)
    return await hub.approval_reviews.probe()


@app.put("/api/sessions/{session_id}/approval-reviewer")
async def api_set_session_approval_reviewer(session_id: str, req: Request):
    body = await _json_object_body(req)
    if body is None:
        return bad_request("请求体必须是 JSON 对象。")
    try:
        return await hub.set_session_approval_reviewer(
            session_id, body.get("enabled"),
            notes=body.get("notes"), max_auto_approvals=body.get("max_auto_approvals"),
        )
    except ValueError as e:
        return bad_request(str(e))


@app.get("/api/sessions/{session_id}/approval-principles")
async def api_list_approval_principles(session_id: str):
    """The standing principles this session's gate applies (its group's shared ones included).

    A parent asks this after an escalation to see what it already vouched for, and a console view
    shows them next to the reviewer switch. Unknown sessions read as an empty list, not a 404:
    an archived session's principles still describe why its later requests were auto-approved.
    """
    return {"session_id": session_id,
            "principles": await hub.approval_principles_for_session(session_id)}


@app.delete("/api/sessions/{session_id}/approval-principles/{principle_id}")
async def api_revoke_approval_principle(session_id: str, principle_id: str):
    """Withdraw one principle; only the owning session (or its group) may revoke it."""
    revoked = await hub.revoke_session_approval_principle(session_id, principle_id)
    if not revoked:
        return not_found(f"找不到会话 {session_id} 下可撤销的原则 {principle_id}")
    return {"ok": True, "session_id": session_id, "principle_id": principle_id, "revoked": True}


@app.get("/api/sessions/{session_id}/final")
async def api_get_session_final(session_id: str):
    try:
        return await hub.get_subagent_final_response(session_id, console=True)
    except ValueError as e:
        return not_found(f"找不到会话 {session_id}")


@app.get("/api/history/sessions")
async def api_list_historical_sessions(limit: int = Query(30)):
    return {"sessions": [_console_persisted_row(row) for row in await hub.db.list_persisted_sessions(limit=limit)]}


@app.get("/api/wait/{wait_handle}")
async def api_wait(wait_handle: str, timeout: float = Query(25.0, ge=0.1, le=300.0), ask_coalesce_ms: int = Query(800, ge=0, le=5000)):
    """Long-poll one opaque handle.  Repeating this URL is the complete parent protocol."""
    try:
        return await hub.wait_with_routing_reviews(wait_handle, timeout, ask_coalesce_ms=ask_coalesce_ms)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/telemetry/events")
async def api_mailbox_events(
    request: Request,
    session_id: str = Query("all"),
    after_seq: int = Query(0),
    view: Optional[str] = Query(None),
):
    if view == "desktop":
        if not _is_direct_local_request(request):
            raise HTTPException(403, "Desktop telemetry requires a direct local request")
        return await hub.desktop_telemetry(after_seq)
    events = hub.get_worker_events(session_id=session_id, after_seq=after_seq)
    return {
        "global_seq": hub.global_seq,
        "events": events,
        "parent_messages": hub.parent_messages.get(session_id, []) if session_id != "all" else hub.parent_messages,
    }


@app.get("/api/telemetry/snapshot")
async def api_telemetry_snapshot():
    """Console-only snapshot; it never advances a parent wait handle."""
    return {"global_seq": hub.global_seq, "events": hub.worker_events[-200:], "sessions": [s.to_dict() for s in hub.sessions.values()],
            "doubao_dispatch_degraded": doubao_dispatch_degraded_payload()}


@app.post("/api/sessions/{session_id}/respond")
async def api_parent_respond(session_id: str, req: Request):
    """Answer a pending request, or deliver ordinary feedback, with the same receipt MCP returns.

    One implementation behind both transports: this delegates to `_respond_to_subagent_impl`, so an
    HTTP caller gets accepted / session / turn identity, the opaque wait handle and the response
    echo exactly as `respond_to_subagent` does. ``text`` stays an alias of ``answer`` for old callers.

    Two audiences share this endpoint: an Agent (``tools/hub_wait.py``) marks its request
    ``agent_entry`` (or ``X-Hub-Agent-Entry: 1``), requiring a concrete ``deny_reason`` (or
    ``custom_input``) on every approval denial — escalated or not — auto-sent to the worker after
    denying (empty or filler reasons are refused with ``deny_reason_required`` before any key is
    pressed), as well as ``approval_principle`` on escalated requests (refused with
    ``principle_required``). A human clicking a card sends no ``agent_entry`` mark and is optional
    for both: bare denials are allowed, any filled ``approval_principle`` is still recorded, and
    any provided ``deny_reason`` (or ``custom_input``) is still automatically sent to the worker
    after denying.
    """
    try:
        body = await req.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="request body must be a JSON object")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="request body must be a JSON object")
    headers = getattr(req, "headers", None)
    header_entry = ""
    if isinstance(headers, Mapping):
        # A real Starlette Headers is a Mapping; a mocked request is not, and asking it would build
        # a coroutine nobody awaits.
        raw = headers.get("x-hub-agent-entry")
        header_entry = raw.strip().lower() if isinstance(raw, str) else ""
    agent_entry = bool(body.get("agent_entry") or header_entry in ("1", "true", "yes"))
    try:
        return await _respond_to_subagent_impl(
            session_id=session_id,
            answer=body.get("answer", body.get("text")),
            decision=body.get("decision"),
            option_index=body.get("option_index"),
            custom_input=body.get("custom_input"),
            deny_reason=body.get("deny_reason"),
            request_id=body.get("request_id"),
            approval_principle=body.get("approval_principle"),
            principle_one_off=bool(body.get("principle_one_off")),
            principle_group_scope=bool(body.get("principle_group_scope")),
            agent_entry=agent_entry,
        )
    except ApprovalPrincipleRequired as e:
        # The parent must be able to tell "you forgot the reasoning" or "missing deny_reason"
        # from any other bad request: the code travels as a field, the sentence as the message.
        return JSONResponse(
            {"error": e.code, "code": e.code, "message": e.message,
             "reason_code": e.reason_code, "detail": e.detail},
            status_code=400,
        )
    except ValueError as e:
        # An unknown session stays a 404 (a delivered Hub answers that way); every other refusal is
        # the caller's mistake and becomes a 400.
        raise HTTPException(status_code=404 if session_id not in hub.sessions else 400, detail=str(e))


# ---------------------------------------------------------------------------
# Session MCP bridge (Scheme B). The worker's tools/hub_mcp_cli.py is the only caller: it sends
# `X-Hub-Mcp-Token` (an HMAC of the session id under a Hub-wide secret) and JSON in, JSON out.
# Both routes sit behind the loopback guard and the shutdown / restart-resume middlewares above.
# ---------------------------------------------------------------------------
@app.post("/api/sessions/{session_id}/mcp")
async def api_session_mcp_action(session_id: str, req: Request):
    """One tool action against the session's own MCP pool: list / ping / tools / call / batch / cancel."""
    token = req.headers.get("x-hub-mcp-token")
    try:
        payload = await req.json()
    except Exception:
        return JSONResponse(mcp_error_result("bad_request", "请求体必须是 JSON 对象"), status_code=400)
    status, body = await hub.handle_session_mcp_action(session_id, token, payload)
    return JSONResponse(body, status_code=status)


@app.get("/api/sessions/{session_id}/mcp/jobs/{job_id}")
async def api_session_mcp_job(
    session_id: str,
    job_id: str,
    req: Request,
    wait_ms: int = Query(0, ge=0, le=60000),
):
    """Collect an async call's result (status="running" answers with a job id)."""
    token = req.headers.get("x-hub-mcp-token")
    status, body = await hub.handle_session_mcp_job(
        session_id, token, job_id, wait_ms=wait_ms)
    return JSONResponse(body, status_code=status)


# ============================================================================
# 4. Web 总控台与 ConPTY 路由
# ============================================================================
class RevalidatingStaticFiles(StaticFiles):
    """Console assets: always revalidate (cheap 304) so an edited module never mixes with a cached one."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", RevalidatingStaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", response_class=HTMLResponse)
@app.get("/ui", response_class=HTMLResponse)
async def serve_console():
    return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})


@app.get("/api/profiles")
async def api_list_profiles(refresh: bool = Query(False)):
    await ensure_profiles_loaded(refresh_discovery=refresh)
    return await profiles_payload()


@app.post("/api/profiles")
async def api_save_profile(req: Request):
    body = await _json_object_body(req)
    if body is None:
        return bad_request("请求体必须是 JSON 对象。")
    try:
        saved = await asyncio.to_thread(hub.save_or_update_profile, body)
    except ProfileExistsError as e:
        return JSONResponse({"ok": False, "code": "profile_exists", "detail": str(e)}, status_code=409)
    except ValueError as e:
        # B8: a validation failure is the client's mistake, not a server fault.
        return bad_request(str(e))
    payload = await profiles_payload()
    payload.update({"ok": True, "profile": saved})
    return payload


@app.get("/api/routing-guide/status")
async def routing_status():
    state = hub.routing_presets
    route = effective_route(state)
    return {"version": state["version"], "id": route["id"], "source": route["source"]}


@app.post("/api/routing-guide")
async def api_save_routing_guide(req: Request):
    """R2: persist the global routing instructions every parent agent reads. 400 on bad input."""
    body = await _json_object_body(req)
    if body is None:
        return bad_request("请求体必须是 JSON 对象。")
    action = body.get("preset_action")
    metadata_only = isinstance(action, dict) and action.get("op") in ("activate", "delete", "order", "policy", "temporary", "restore")
    text = "" if metadata_only else body.get("global_routing_instructions")
    if not isinstance(text, str):
        return bad_request("global_routing_instructions 必须是字符串。")
    try:
        settings = {key: body[key] for key in ("subagent_idle_timeout_minutes",) if key in body}
        if "preset_action" in body:
            if not isinstance(body["preset_action"], dict):
                return bad_request("预设操作必须是对象")
            settings["preset_action"] = body["preset_action"]
        await asyncio.to_thread(hub.save_global_routing_instructions, text, **settings)
    except PresetConflict as e:
        return JSONResponse({"detail": str(e)}, status_code=409)
    except ValueError as e:
        return bad_request(str(e))
    payload = await profiles_payload()
    payload["ok"] = True
    return payload


@app.delete("/api/profiles/{profile_id}")
async def api_delete_profile(profile_id: str):
    try:
        await asyncio.to_thread(hub.delete_profile, profile_id, _defer_queue_ops=True)
    except ValueError as e:
        return bad_request(str(e))
    # P0-2: the tickets of the deleted profile are cancelled on the loop, never in that thread.
    await hub.cancel_queued_for_profile(profile_id, reason="profile_deleted")
    payload = await profiles_payload()
    payload["ok"] = True
    return payload


@app.patch("/api/concurrency")
async def api_patch_concurrency(req: Request):
    body = await _json_object_body(req)
    if body is None:
        return _concurrency_bad_request("请求体必须是 JSON 对象。")
    try:
        await asyncio.to_thread(hub.set_global_concurrency, body)
    except ValueError as e:
        return _concurrency_bad_request(str(e))
    hub._kick_queue()
    return {**await profiles_payload(), "ok": True}


@app.post("/api/engines/{engine}/concurrency")
async def api_set_engine_concurrency(engine: str, req: Request):
    """Save one engine's turn caps: `max_concurrency` and an optional per-group map.

    Body: `{"max_concurrency": 3|null, "model_group_limits": {"google": 2, "x": null}|null}`.
    `null` (or 0, or an empty body) clears a cap: an absent limit means unlimited. The group map
    is a whole-set replacement for this engine, so a group sent as null is cleared and a group
    left out is cleared too -- that is how the console's empty box removes a saved cap. Limits
    are counted in active turns, the engine ceiling applies to every turn of the engine and the
    group ceiling on top of it to the turns sharing that aggregator channel.
    Validation is strict: a bad value (a non-integer, a 0..64 escape, an unknown engine or an
    unknown group) is a 400 carrying the reason in `detail`/`message`; nothing is written.
    Success returns the profile payload (so the console's widgets refresh) plus `ok: true` and
    the fresh `concurrency` document: saved caps, live per-engine/per-group counts, queue depth.
    """
    try:
        body = await _json_object_body(req)
    except Exception:
        body = None
    if body is None:
        return _concurrency_bad_request("请求体必须是 JSON 对象。")
    model_group_limits = body.get("model_group_limits")
    if model_group_limits is not None and not isinstance(model_group_limits, dict):
        return _concurrency_bad_request("model_group_limits 必须是对象（分组名 -> 上限），或 null。")
    try:
        await asyncio.to_thread(
            hub.set_engine_concurrency, engine, body.get("max_concurrency"), model_group_limits
        )
    except (ConcurrencyValidationError, ValueError) as e:
        # Strict input rejection (a value outside 1..64, an unknown engine/group) -- and, as
        # `set_engine_concurrency` re-raises it, a profiles-file lock -- is the client's mistake:
        # a 400 the console shows verbatim, with `detail` for its fetch wrapper and `message` for
        # everything that reads the other one.
        return _concurrency_bad_request(str(e))
    # P0-2: raising a cap frees capacity, so the queue is drained here, on the loop, after the
    # worker thread returned (a kick inside that thread could not have started a drain).
    hub._kick_queue()
    payload = await profiles_payload()
    payload["ok"] = True
    return payload


@app.get("/api/engine-accounts")
@app.post("/api/engine-accounts")
async def api_engine_accounts(req: Request):
    """Local settings only. Never accept a home, executable, credential or arbitrary argv."""
    if not _is_direct_local_request(req, require_origin=req.method == "POST"):
        raise HTTPException(403, "请从本机 Hub 设置中管理登录账号。")
    store = hub.engine_accounts
    # Running and queued sessions per engine and member, counted on the loop, for the usage summary.
    inflight = hub.account_inflight_counts()
    try:
        if req.method == "GET":
            result = await asyncio.to_thread(store.view, inflight=inflight)
        else:
            body = await _json_object_body(req)
            fields = {"engine", "action", "name", "account", "model", "policy", "members", "member", "weight"}
            members = body.get("members") if body else None
            action = body.get("action") if body else None
            if (not body or set(body) - fields
                    or not all(isinstance(v, str) for k, v in body.items() if k not in ("members", "weight"))
                    or ("members" in body) != (action == "pool")
                    or ("policy" in body and action != "policy")
                    # A weight names one pool member and nothing else; no other action takes either key.
                    or (action == "weight") != ("member" in body and "weight" in body)
                    or (action not in ("weight", "clear_cooldown") and "member" in body)
                    or (action != "weight" and "weight" in body)
                    or (action == "weight" and set(body) - {"engine", "action", "member", "weight"})
                    # Clearing a cooldown names exactly one member of that engine and nothing else.
                    or (action == "clear_cooldown" and set(body) != {"engine", "action", "member"})
                    or ("weight" in body and type(body["weight"]) is not int)
                    or (members is not None and not (isinstance(members, list)
                                                     and all(isinstance(m, str) for m in members)))
                    or body.get("engine") not in ("agy", "codex") or not action):
                return bad_request("无效的账号操作。")
            if body["action"] == "bind" and "account" not in body:
                return bad_request("请选择登录账号或系统默认。")
            if body["action"] == "policy" and "policy" not in body:
                return bad_request("请选择账号分配策略或系统默认。")
            if (body["action"] == "bind" and body.get("account")) or (
                    body["action"] == "policy" and body.get("policy")):
                catalog = hub.engines_catalog.get(body["engine"], {})
                if not any(m.get("id") == body.get("model") for m in catalog.get("models", [])):
                    return bad_request("模型目录已变化，请刷新后重试。")
            result = await hub.change_engine_account(**body)
            if isinstance(result, dict) and store.usage_store is not None:
                result["usage"] = await asyncio.to_thread(store.usage_view, hub.account_inflight_counts())
    except ValueError as exc:
        return bad_request(str(exc))
    except OSError:
        return bad_request("无法访问本机账号目录或启动登录终端，请检查权限及 CLI 安装。")
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.post("/api/engines/{engine}/models/toggle")
async def api_toggle_engine_model(engine: str, req: Request):
    body = await _json_object_body(req)
    if body is None:
        return bad_request("请求体必须是 JSON 对象。")
    for field in ("model", "model_id", "note"):
        if body.get(field) is not None and not isinstance(body[field], str):
            return bad_request(f"{field} 必须是字符串。")
    model_id = body.get("model") or body.get("model_id") or ""
    note = body.get("note")
    # R6: a missing `enabled` is a note-only update; the model keeps its current state.
    enabled = body.get("enabled")
    if "enabled" in body and type(enabled) is not bool:
        return bad_request("enabled 必须是布尔值。")
    try:
        eng_info = await asyncio.to_thread(
            hub.toggle_engine_model, engine, model_id, enabled, note
        )
    except ValueError as e:
        return bad_request(str(e))
    return {
        "ok": True,
        "engine": engine,
        "engine_info": eng_info,
        "profiles": hub.profiles,
        "engines_catalog": hub.engines_catalog,
        "routing_guide_markdown": _guide(effective_route(hub.routing_presets)),
        "default_cwd": hub.hub_default_cwd(),
        "hub_port": hub_port(),
    }

@app.post("/api/engines/{engine}/models/toggle-batch")
async def api_toggle_engine_models_batch(engine: str, req: Request):
    """Enable/disable several models at once (one file write): 「全部启用」 and 「只保留默认」."""
    try:
        body = await req.json()
    except Exception:
        return bad_request("请求体必须是 JSON 对象。")
    if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
        return bad_request("enabled 必须是布尔值 true 或 false。")
    models_field = body.get("models")
    if not isinstance(models_field, list) or not all(isinstance(m, str) for m in models_field):
        return bad_request("models 必须是模型标识的字符串数组。")
    try:
        result = await asyncio.to_thread(
            hub.toggle_engine_models_batch, engine, models_field, body["enabled"]
        )
    except ValueError as e:
        return bad_request(str(e))
    payload = await profiles_payload()
    payload.update(result)
    return payload


@app.post("/api/engines/{engine}/model-groups/toggle")
async def api_toggle_engine_model_group(engine: str, req: Request):
    """Enable or disable one aggregator group (`google`, `ollama-cloud`, ...) as a whole."""
    try:
        body = await req.json()
    except Exception:
        return bad_request("请求体必须是 JSON 对象。")
    if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
        return bad_request("enabled 必须是布尔值 true 或 false。")
    group = body.get("group")
    if not isinstance(group, str) or not group.strip():
        return bad_request("group 必须是非空字符串。")
    try:
        result = await asyncio.to_thread(
            hub.toggle_engine_model_group, engine, group, body["enabled"], _defer_queue_ops=True
        )
    except ValueError as e:
        return bad_request(str(e))
    if not body["enabled"]:
        # P0-2: the queue cancellation runs on the loop, after the worker thread wrote the file.
        await hub.cancel_queued_for_group(result.get("engine") or engine, result.get("group") or group,
                                          reason="group_disabled")
    payload = await profiles_payload()
    payload.update(result)
    return payload


@app.post("/api/engines/{engine}/toggle")
async def api_toggle_engine(engine: str, req: Request):
    """Enable or disable one engine; only model policy stays untouched, live sessions keep running."""
    try:
        body = await req.json()
    except Exception:
        return bad_request("请求体必须是 JSON 对象。")
    if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
        return bad_request("enabled 必须是布尔值 true 或 false。")
    try:
        eng_info = await asyncio.to_thread(
            hub.set_engine_enabled, engine, body["enabled"], _defer_queue_ops=True
        )
    except ValueError as e:
        return bad_request(str(e))
    if not body["enabled"]:
        # P0-2: the profile file is written off the loop; the queue is the loop's own structure, so
        # the tickets of this engine are cancelled here, on the loop, not in that worker thread.
        await hub.cancel_queued_for_engine(eng_info.get("engine") or engine, reason="engine_disabled")
    payload = await profiles_payload()
    payload.update({"ok": True, "engine": eng_info.get("engine") or engine.strip().lower(),
                    "engine_info": eng_info})
    return payload


# ---------------------------------------------------------------------------
# Doubao shared-service degradation, as one read-only object the console banner renders.
# The hub only reports it: nothing here (and no endpoint) ever stops `doubao.exe --type=service`.
# The console copies `recovery_command` for a person to run once no Doubao task is active.
# ---------------------------------------------------------------------------
DOUBAO_SERVICE_RECOVERY_COMMAND = (
    "Get-CimInstance Win32_Process -Filter \"Name='doubao.exe'\" | "
    "Where-Object CommandLine -like '*--type=service*' | "
    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
)
# The statuses in which a Doubao session holds (or is about to hold) a turn on the shared service.
DOUBAO_AFFECTED_STATUSES = frozenset({"starting", "recovering", "running", "waiting_parent", "resumed"})
# First time this hub process saw a lifecycle record that carried no native timestamp, by record.
_doubao_degraded_first_seen: Dict[tuple, float] = {}


def _is_doubao_session(session: Any) -> bool:
    return str(getattr(session, "engine", "") or "").strip().lower() == "doubao"


def _doubao_objective_fallback(session: Any) -> Optional[Dict[str, Any]]:
    """The per-session objective fallback warning, only while the watcher still shows it.

    The watcher writes `_doubao_ws_degraded_warning` once per warn key and never clears it, so the
    record alone is history. What is live is the hint suffix on `current_activity`: the watcher adds
    it while the warning is active and strips it on the next update after it clears, and a session
    that stopped running is not degraded any more.
    """
    if not _is_doubao_session(session) or str(getattr(session, "status", "") or "") != "running":
        return None
    warning = getattr(session, "_doubao_ws_degraded_warning", None)
    if not isinstance(warning, dict) or not warning.get("objective_signal"):
        return None
    if not str(getattr(session, "current_activity", "") or "").endswith(DOUBAO_DEGRADED_WARNING_SUFFIX):
        return None
    return warning


def doubao_dispatch_degraded_payload() -> Optional[Dict[str, Any]]:
    """`null` while Doubao's shared service is healthy, else one structured degradation object.

    Two sources, one shape: the shared `cli_dispatch_lifecycle` record (stopped / failed /
    cleanup_failed / enabled=false, cleared by `stage == "ready"`) wins; without it, a running
    session's objective fallback (`Running tool` held past the threshold with no trajectory write
    and no lifecycle event) reports `stage == "objective_fallback"`. `detected_at` is epoch
    seconds like every other console timestamp; `affected_sessions` counts the live Doubao sessions
    that ride on the one shared service right now.
    """
    sessions = [s for s in list(hub.sessions.values()) if _is_doubao_session(s)]
    affected = [
        s.session_id for s in sessions
        if str(getattr(s, "status", "") or "") in DOUBAO_AFFECTED_STATUSES
    ]
    record = getattr(hub, "doubao_dispatch_degraded", None) or {}
    if isinstance(record, dict) and record.get("degraded"):
        stage = str(record.get("stage") or "")
        reason = str(record.get("reason") or "")
        worker = str(record.get("worker") or "")
        stamp = record.get("timestamp")
        detected_text = str(record.get("timestamp_text") or "")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp):
            detected_at = float(stamp)
        else:
            key = (stage, reason, worker, detected_text)
            detected_at = _doubao_degraded_first_seen.setdefault(key, time.time())
            if len(_doubao_degraded_first_seen) > 32:
                for old in list(_doubao_degraded_first_seen)[:-32]:
                    _doubao_degraded_first_seen.pop(old, None)
        enabled = record.get("enabled")
        source = "dispatch_lifecycle"
        if not stage and (enabled is False or enabled == 0):
            stage = "disabled"
    else:
        fallbacks = [
            (s, w) for s in sessions for w in (_doubao_objective_fallback(s),) if w is not None
        ]
        if not fallbacks:
            return None
        session, warning = min(fallbacks, key=lambda pair: float(pair[1].get("at") or 0.0))
        stage = "objective_fallback"
        sustained = float(warning.get("sustained_sec") or 0.0)
        reason = (
            f"Running tool 持续 {sustained:.0f}s 无 trajectory 写入，"
            f"且未收到 cli_dispatch_lifecycle 事件"
            if sustained >= 1.0 else "Running tool 持续无 trajectory 写入，且未收到 cli_dispatch_lifecycle 事件"
        )
        worker = str(warning.get("worker") or "")
        detected_at = float(warning.get("at") or time.time())
        detected_text = ""
        source = "objective_fallback"
    if not detected_text:
        try:
            detected_text = datetime.fromtimestamp(detected_at).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            detected_text = ""
    return {
        "degraded": True,
        "source": source,
        "detected_at": detected_at,
        "detected_at_text": detected_text,
        "stage": stage,
        "reason": reason,
        "worker": worker,
        "affected_sessions": len(affected),
        "affected_session_ids": affected,
        "recovery_command": DOUBAO_SERVICE_RECOVERY_COMMAND,
    }


def _with_git_identity(view: Dict[str, Any]) -> Dict[str, Any]:
    identity = git_identity_cache.lookup(view.get("cwd"))
    root, worktree, label = identity
    project_root = getattr(identity, "project_root", None)
    if project_root is None and root and not worktree:
        project_root = root
    for key, value in zip(
        ("git_root", "worktree_name", "git_repo_label", "git_project_root"),
        (root, worktree, label, project_root),
    ):
        view.setdefault(key, value)
    return view


@app.get("/api/sessions", name="api_list_sessions")
async def api_list_sessions_http(request: Request, response: Response):
    return await api_list_sessions(request, response)


async def api_list_sessions(request: Optional[Request] = None, response: Optional[Response] = None):
    # B11: never block the first poll on discovery; answer from whatever is already loaded.
    persisted = await hub.db.list_persisted_sessions(limit=50, consistent=False)
    # Concurrency: a queued launch writes its own (queued) row so a parent's ticket survives a
    # restart; that row must never also appear as an ended session beside the live ticket.
    persisted = [_console_persisted_row(row) for row in persisted if str(row.get("status") or "") != "queued"]
    payload = {
        "global_seq": hub.global_seq,
        # Live sessions AND spawns the limits are holding in the queue, one shape for both: the
        # console renders a queued ticket with its `queue` block instead of a terminal.
        "sessions": [_with_git_identity(view) for view in hub.live_session_views()],
        "persisted_sessions": persisted,
        "archive_total": await hub.db.count_archived(consistent=False),
        "recent_events": hub.worker_events[-30:],
        "default_cwd": hub.hub_default_cwd(),
        "hub_port": hub_port(),
        # The poll is the console's concurrency feed: saved caps, live counts, queue depth.
        "concurrency": hub.concurrency_payload(),
        # Doubao's shared service degraded to polling fallback, or null; the console banner reads it.
        "doubao_dispatch_degraded": doubao_dispatch_degraded_payload(),
    }
    if request is not None and _is_direct_local_request(request):
        if response is not None:
            response.headers["Cache-Control"] = "no-store"
        payload["restart_result"] = hub.restart_console_result(unacknowledged_only=True)
    return payload


@app.get("/api/sessions/{session_id}")
async def api_get_session(session_id: str):
    # A queued launch has no session object yet; its ticket is a complete, readable view.
    view = hub.get_session_view(session_id)
    if view is not None:
        return _with_git_identity(view)
    rec = await hub.get_archive_record(session_id, inspector=True)
    if rec:
        return _with_git_identity(_console_persisted_row(rec))
    return not_found(f"找不到会话 {session_id}")


# Archive spec §6: the console's archive list, one record, its raw scrollback, revive and delete.
@app.get("/api/archive")
async def api_list_archive(limit: int = Query(50), offset: int = Query(0), q: str = Query("")):
    # R8: a page refreshes up to 200 records with filesystem probes; that must not run on the loop.
    return await hub.list_archive(limit, offset, q)


@app.get("/api/archive/{session_id}")
async def api_get_archive(session_id: str):
    rec = await hub.get_archive_record(session_id)
    if not rec:
        return not_found(f"找不到会话 {session_id}")
    return rec


@app.get("/api/archive/{session_id}/scrollback")
async def api_get_archive_scrollback(session_id: str):
    if await hub.db.get_session_record(session_id) is None:
        return not_found(f"找不到会话 {session_id}")
    return PlainTextResponse(await hub.get_archive_scrollback(session_id) or "")


@app.delete("/api/archive/{session_id}")
async def api_delete_archive(session_id: str):
    try:
        await hub.delete_archive_record(session_id)
    except ValueError as e:
        message = str(e)
        if message.startswith("找不到会话"):
            return not_found(message)
        return bad_request(message)
    return {"ok": True, "session_id": session_id}


@app.post("/api/sessions/{session_id}/resume")
async def api_resume_session(session_id: str, req: Request):
    body: Dict[str, Any] = {}
    try:
        raw = await req.body()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                body = parsed
    except Exception:
        body = {}
    text = body.get("text")
    try:
        result = await hub.resume_subagent(
            session_id,
            text=(str(text) if text is not None else None),
            auto_approval_rules=body.get("auto_approval_rules"),
            source="console",
        )
    except CapacityError as e:
        # Concurrency: a resume that carries text opens a turn, so a full bucket refuses it with
        # the snapshot instead of starting a session the limits cannot hold.
        return JSONResponse(e.to_dict(), status_code=409)
    except ValueError as e:
        # A9: every resume failure is a Chinese 400 (or a 404 for an unknown id), never a 500.
        message = str(e)
        if message.startswith("找不到会话"):
            return not_found(message)
        return bad_request(message)
    session = result["session"]
    return {
        "ok": True,
        "resumed": bool(result.get("resumed")),
        "already_live": bool(result.get("already_live")),
        "resume_count": session.resume_count,
        "delivery": result.get("delivery"),
        **_injection_report(
            session,
            bool((result.get("delivery") or {}).get("injection") == "pending"
                 and session.last_injection is None),
        ),
        "session": _with_git_identity(hub.console_session_view(session)),
    }


@app.put("/api/sessions/{session_id}/approval-rules")
async def api_set_approval_rules(session_id: str, req: Request):
    body = await req.json()
    rules = body.get("auto_approval_rules") if isinstance(body, dict) else None
    try:
        return await hub.set_auto_approval_rules(session_id, rules)
    except ValueError as e:
        return bad_request(str(e))


@app.post("/api/launch-preview")
async def api_launch_preview(req: Request):
    """B7: what a launch would really run. Spawns nothing.

    Also reports whether this launch would start at once or have to queue: `concurrency` is the
    same `at_capacity` / limit / active / queued snapshot the launcher's task box explains.
    """
    body = await req.json()
    await ensure_profiles_loaded()
    try:
        preview = hub.resolve_launch(
            profile_id=body.get("profile_id") or "",
            model=body.get("model"),
            thinking_level=body.get("thinking_level"),
            cwd=body.get("cwd"),
            env=body.get("env"),
            bypass_approvals=body.get("bypass_approvals"),
            approval_mode=body.get("approval_mode"),
            compaction_threshold=body.get("compaction_threshold"),
            extra_args=body.get("extra_args"),
            mcp_servers=body.get("mcp_servers"),
            disabled_mcp_servers=body.get("disabled_mcp_servers"),
            strict_mcp_config=body.get("strict_mcp_config", False),
            extra_roots=body.get("extra_roots"),
            **({"approval_reviewer": body["approval_reviewer"]} if "approval_reviewer" in body else {}),
        )
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=200)
    payload = {"ok": True}
    payload.update(preview)
    # The group is read from the model that would REALLY run: for agy that is the CLI-resolved
    # id, exactly as create_session counts it.
    effective_model = preview.get("model")
    if str(preview.get("engine") or "").strip().lower() == "agy" and preview.get("cli_model"):
        effective_model = preview["cli_model"]
    payload["concurrency"] = hub.preview_concurrency(preview.get("engine") or "", effective_model)
    return payload


@app.get("/api/sessions/{session_id}/transcript-summary")
async def api_session_transcript_summary(session_id: str):
    try:
        return await hub.summarize_transcript(session_id, console=True)
    except ValueError as e:
        return not_found(f"找不到会话 {session_id}")


@app.get("/api/sessions/{session_id}/transcript")
async def api_session_transcript(session_id: str, limit: int = Query(80, ge=10, le=400),
                                 since: str = Query("", max_length=64)):
    """Lightweight engine-neutral transcript feed for the console's default view.

    `since` is the `version` of the caller's last full answer; while nothing changed the answer
    is just `{"unchanged": true, "version": ...}`.
    """
    try:
        return await hub.get_transcript_view(session_id, limit=limit, since=since or None)
    except ValueError as e:
        return not_found(f"找不到会话 {session_id}")


@app.post("/api/sessions")
async def api_create_session(req: Request):
    body = await _json_object_body(req, allow_empty=False)
    if body is None:
        return bad_request("请求体必须是 JSON 对象。")
    queue_if_full = body.get("queue_if_full", False)
    if type(queue_if_full) is not bool:
        return bad_request("queue_if_full 必须是布尔值。")
    profile_id = body.get("profile_id", "pwsh")
    task = body.get("task")
    cwd = body.get("cwd")
    title = body.get("title")
    model = body.get("model")
    thinking_level = body.get("thinking_level")
    env = body.get("env")
    await ensure_profiles_loaded()
    try:
        sess = await hub.create_session(
            profile_id=profile_id,
            task=task,
            cwd=cwd,
            title=title,
            model=model,
            thinking_level=thinking_level,
            env=env,
            bypass_approvals=body.get("bypass_approvals"),
            approval_mode=body.get("approval_mode"),
            compaction_threshold=body.get("compaction_threshold"),
            extra_args=body.get("extra_args"),
            mcp_servers=body.get("mcp_servers"),
            disabled_mcp_servers=body.get("disabled_mcp_servers"),
            strict_mcp_config=body.get("strict_mcp_config", False),
            auto_approval_rules=body.get("auto_approval_rules"),
            auto_approve_once_prefixes=body.get("auto_approve_once_prefixes"),
            approval_reviewer=body.get("approval_reviewer"),
            brief_markdown=body.get("brief_markdown"),
            leaf_worker=body.get("leaf_worker", False),
            owner_ref=body.get("owner_ref"), responder_ref=body.get("responder_ref"),
            scope_refs=body.get("scope_refs"), parent_task_id=body.get("parent_task_id"),
            extra_roots=body.get("extra_roots"),
            queue_if_full=queue_if_full,
            routing_reason=body.get("routing_reason"),
            user_directive=body.get("user_directive"),
            review_token=body.get("review_token"),
            routing_override_reason=body.get("routing_override_reason"),
        )
    except CapacityError as e:
        return JSONResponse(e.to_dict(), status_code=409)
    except RoutingAuditRejected as e:
        # Console launches are never agent launches (launch_source is not taken from the body), so
        # the gate does not apply here today; the mapping keeps the contract if that ever changes.
        return JSONResponse(e.payload, status_code=409)
    except ValueError as e:
        return bad_request(str(e))
    if isinstance(sess, QueuedLaunch):
        return JSONResponse({"session": {**_with_git_identity(hub._console_ticket_view(sess)), **_spawn_review(sess)}},
                            status_code=202)
    return {"session": {**_with_git_identity(hub.console_session_view(sess)), **_spawn_review(sess)}}


@app.post("/api/sessions/{session_id}/input")
async def api_send_input(session_id: str, req: Request):
    sess = hub.sessions.get(session_id)
    if not sess:
        if session_id in hub._launching_queued:
            # P1-1: a launch in flight has no PTY yet; it is not a missing session.
            return JSONResponse(
                {"error": "session_starting", "message": "会话正在启动（已出队，进程尚未就绪）",
                 "session_id": session_id, "queue": None},
                status_code=409,
            )
        return not_found(f"找不到会话 {session_id}")
    body = await req.json()
    text = body.get("text", "")
    try:
        delivery = await hub.deliver_parent_message(session_id=session_id, text=text, also_write_pty=True,
            press_enter=bool(body.get("press_enter", False)), clear_input=bool(body.get("clear_input", False)),
            source="console")
    except ValueError as e:
        return bad_request(str(e))
    return {"ok": delivery.get("delivered") is True or delivery.get("input_cleared") is True
            or delivery.get("reason") == "input_already_empty",
            "delivery": delivery}


@app.post("/api/sessions/{session_id}/message")
async def api_send_message(session_id: str, req: Request):
    """The transcript view's message box: what send_to_subagent does, sent by the console user.

    A live session gets the checked delivery with Enter (TUI submit); an
    ended or archived one is resumed with the text.  Parent wait handles are left alone, as for
    text typed into the TUI.
    """
    try:
        body = await req.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    text = str(body.get("text") or "")
    if not text.strip():
        return bad_request("消息为空")
    opted_in = body.get("intent") == "steer"
    if opted_in and len(text) > PROMPT_TEXT_LIMIT:
        return bad_request(f"消息不能超过 {PROMPT_TEXT_LIMIT} 个字符")
    queued = hub.queued_launches.get(session_id)
    if queued is not None:
        # Concurrency: a queued session has no process to type into; the console shows its line.
        return JSONResponse(
            {
                "error": "session_queued",
                "message": "会话正在排队启动中，尚无法接收消息",
                "session_id": session_id,
                "queue": queued.queue_view(hub),
            },
            status_code=409,
        )
    if session_id in hub._launching_queued:
        # P1-1: out of the line, process not ready. Nothing is typed (there is no PTY yet) and the
        # console is told plainly instead of getting a 404 that reads as "deleted".
        return JSONResponse(
            {
                "error": "session_starting",
                "message": "会话正在启动（已出队，进程尚未就绪），暂无法接收消息",
                "session_id": session_id,
                "queue": None,
            },
            status_code=409,
        )
    session = hub.sessions.get(session_id)
    steer = SteerDelivery(text) if opted_in else None
    options = {"steer": steer} if steer else {}
    try:
        if session is not None and _session_can_receive(session):
            if steer is None and not session.last_task:
                session.last_task = text
            delivery = await hub.deliver_parent_message(session_id=session_id, text=text, also_write_pty=True,
                                                        press_enter=True, source="console", **options)
            resumed = False
        else:
            result = await hub.resume_subagent(session_id, text=text, source="console", **options)
            session = result.get("session") or hub.sessions.get(session_id)
            delivery = result.get("delivery") or {"delivered": bool(result.get("delivered")),
                                                  "injection": result.get("injection") or "none"}
            resumed = bool(result.get("resumed"))
    except SteerInteractionPending as e:
        return JSONResponse(e.to_dict(), status_code=409)
    except CapacityError as e:
        # A resume carrying text opens a turn: refused instead of started, with the snapshot.
        return JSONResponse(e.to_dict(), status_code=409)
    except ValueError as e:
        message = str(e)
        return not_found(message) if message.startswith("找不到会话") else bad_request(message)
    if delivery.get("delivered") is not True and str(delivery.get("reason") or "") == "capacity_full":
        # A message that would open a turn found no slot: nothing was typed, so say so with the
        # capacity block the console's error formatter reads.
        return JSONResponse(
            {
                "error": "capacity_full",
                "message": str(delivery.get("note") or "该引擎的并发已满，这条消息没有发出"),
                "capacity": delivery.get("capacity"),
                "session_id": session_id,
            },
            status_code=409,
        )
    # "pending": typed once the TUI is ready (resume) or handed to the checked background submit.
    accepted = delivery.get("delivered") is True or delivery.get("injection") in ("pending", "argv")
    reply = {"ok": bool(accepted), "resumed": resumed, "delivery": delivery,
             "session": _with_git_identity(hub.console_session_view(session)) if session is not None else None}
    if steer:
        reply["steer_delivery"] = steer.view()
    if not accepted:
        reply["error"] = str(delivery.get("reason") or "消息未送达")
    return reply


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(session_id: str, archive_only: bool = Query(False)):
    """B9: removal never rewrites the final status an ended process already earned.

    K5: this is the console’s own removal (the pane’s 终止 button), so the lifecycle event says the
    user did it; only the MCP terminate_subagent tool passes source="mcp".
    Concurrency: the same route is the queued card's 「取消启动」. A queued ticket has no process,
    so the close cancels it and answers was_alive=false, status="queued", cancelled=true -- what
    the console turns into 「已取消排队」.
    F1: the console archives ended rows from the live list through this same DELETE. `archive_only`
    says "archive, do not terminate": if the row went live again between the poll and this request
    (a resume, a queued or still-starting spawn), the session is left alone and the answer is 409
    `session_live`, so an archive click can never kill a process it does not own.
    """
    result = await hub.close_session(session_id, source="console", archive_only=archive_only)
    if result.get("error") == "session_live":
        return JSONResponse(
            {"detail": "Session has an active process and cannot be archived without terminating.",
             "error": "session_live"},
            status_code=409,
        )
    if not result.get("found"):
        return not_found(f"找不到会话 {session_id}")
    return {
        "ok": True,
        "session_id": session_id,
        **({"codex_cancel": result["codex_cancel"]} if "codex_cancel" in result else {}),
        "was_alive": result.get("was_alive"),
        "status": result.get("status"),
        # Absent for an ordinary close; true only for a queue ticket that was cancelled.
        "cancelled": bool(result.get("cancelled")),
    }


@app.get("/api/sessions/{session_id}/terminal-ticket")
async def api_terminal_ticket(session_id: str):
    """§6.4: one single-use ticket for the console's terminal socket, minted by the core.

    The console cannot reach the core's listener without it, and the token is a bearer credential:
    it travels only in this response body (never in a URL the hub serves, so never in an access-log
    line) and is never logged here. A fresh ticket per call, never cached, because a ticket is
    single use and a suspended tab's has expired.

    A session the hub no longer lists, or one whose core entry is gone (retired, closed for good),
    is a 404 before anything is minted. A listed session that already ended but whose core entry
    still exists does get a ticket: its pane attaches the terminal and shows the final replay, as
    the socket always allowed (`mountPaneBody`). A starting session (no first alive record yet)
    does too.

    r4b #2/kimi 4b #3: the mint reads the core's session table, which can miss its 50 ms deadline
    while a spawn, a retire or a snapshot holds it; the call and its ticket store run in a worker so
    this route never holds the loop, and a deadline answers the retryable 503 the console's backoff
    already waits out. Only a genuine core fault is a 500.
    """
    if hub.sessions.get(session_id) is None:
        return not_found(f"找不到会话 {session_id}")
    core = hub.core
    if core is None:
        # F14: the hub builds its core lazily, but a health-polled or never-launched hub has no
        # terminal to serve. Answering 404 keeps the console's not-found path; no core is built here.
        return not_found(f"找不到会话 {session_id}")
    try:
        ticket = await asyncio.to_thread(core.ws_ticket, session_id)
    except KeyError:
        # The hub still lists the id, but the core's entry is gone: a closed pane, not a retry.
        return not_found(f"找不到会话 {session_id}")
    except TimeoutError:
        # Gaps 8: the table missed its read deadline, which the old `/ws/pty` answered as 1013.
        # The console retries any non-404 answer on its backoff, so say "busy", never 500.
        return JSONResponse({"detail": "终端服务忙，请稍后重试"}, status_code=503,
                            headers={"Retry-After": "1"})
    expires_at = float(ticket.get("expires_at") or 0.0)
    return {
        "url": str(ticket.get("url") or ""),
        "expires_in": max(0, int(math.ceil(expires_at - time.time()))),
    }


# ============================================================================
# 5. Desktop shell (desktop/): hub identity and a token-guarded graceful stop
# ============================================================================
HUB_STARTED_AT = datetime.now().astimezone().isoformat(timespec="seconds")


@app.get("/health")
async def api_health():
    # §6.4: the terminal listener's own state, so a dead accept thread is visible before a pane
    # fails. Null until the core exists: health polls must never build it (F14's lazy start).
    core = hub.core
    terminal_ws = {
        "listening": bool(core.ws_listening()) if core is not None else None,
        "port": int(core.ws_port) if core is not None else None,
    }
    return {
        "ok": True,
        "status": "healthy",
        "service": "SubAgent-NonHeadless-Hub",
        "version": HUB_VERSION,
        "active_sessions": len(hub.sessions),
        "hub_port": hub_port(),
        "started_at": HUB_STARTED_AT,
        "persistence": hub.db.status(),
        "terminal_ws": terminal_ws,
        "doubao_dispatch_degraded": doubao_dispatch_degraded_payload(),
    }


@app.get("/api/hub/info")
async def api_hub_info():
    return {
        "service": "mcp-agent-hub",
        "version": HUB_VERSION,
        "pid": os.getpid(),
        "port": hub_port(),
        "repo": str(BASE_DIR),
        "started_at": HUB_STARTED_AT,
        "shutdown_enabled": bool(_HUB_SHUTDOWN_TOKEN),
    }


async def _stop_hub_like_ctrl_c(planned: Optional[bool] = None) -> None:
    # Persist/archive every live session and unblock long-pollers before uvicorn begins tearing
    # down HTTP/MCP streams, so even if an open stream hits timeout_graceful_shutdown no session
    # record is ever lost. `planned` says this stop is a restart; None lets the hub decide from a
    # pending resume_on_start.json, which is what a stop triggered by a signal does.
    try:
        await hub.archive_all_sessions_on_shutdown(planned=planned)
    except Exception:
        logging.getLogger(__name__).exception("Hub shutdown failed before SIGINT")
    signal.raise_signal(signal.SIGINT)


def _shutdown_token_error(req: Request):
    """None when the caller may stop or restart this hub, else the answer to send it."""
    if not _HUB_SHUTDOWN_TOKEN:
        return not_found("此 Hub 未启用远程停止")
    given = req.headers.get("x-hub-shutdown-token", "")
    if not hmac.compare_digest(given.encode("utf-8"), _HUB_SHUTDOWN_TOKEN.encode("utf-8")):
        return JSONResponse({"detail": "停止令牌无效"}, status_code=403)
    return None


app.include_router(_DESKTOP_UPDATE_BRIDGE.routes(
    token_error=_shutdown_token_error,
    live_session_count=lambda: hub.restart_live_session_count(),
    restart_in_progress=lambda: hub.restart_in_progress,
))
app.include_router(_DESKTOP_THEME_BRIDGE.routes())


@app.post(DESKTOP_APP_REQUEST_PATH)
async def api_desktop_app_request(request: Request):
    return await _DESKTOP_UPDATE_BRIDGE.submit_app_request(request)


def _unique_json_object(pairs: List[tuple[str, Any]]) -> Dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


async def _json_object_body(
    req: Request, *, allow_empty: bool = True, reject_duplicates: bool = False,
) -> Optional[Dict[str, Any]]:
    """Read a JSON object, optionally accepting an empty body as an empty object."""
    raw = await req.body()
    if not raw or not raw.strip():
        return {} if allow_empty else None
    try:
        body = json.loads(raw.decode("utf-8"),
                          object_pairs_hook=_unique_json_object if reject_duplicates else None)
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


RESTART_MODES = ("hub", "replace-exe")


def _restart_fields(body: Dict[str, Any]) -> Dict[str, Any]:
    """The restart request's fields, validated; ValueError says what is wrong."""
    mode = str(body.get("mode") or "hub").strip().lower() or "hub"
    if mode not in RESTART_MODES:
        raise ValueError("mode 只能是 hub 或 replace-exe")
    for name in ("session_ids", "continue_session_ids"):
        value = body.get(name)
        if value is not None and (not isinstance(value, list)
                                  or not all(isinstance(i, str) for i in value)):
            raise ValueError(f"{name} 必须是字符串列表")
    text = body.get("continue_text")
    if text is not None and not isinstance(text, str):
        raise ValueError("continue_text 必须是字符串")
    expected = body.get("expected_live_session_count")
    if expected is not None and (type(expected) is not int or expected < 0):
        raise ValueError("expected_live_session_count 必须是非负整数")
    return {
        "mode": mode,
        "restart_id": str(body.get("restart_id") or "").strip() or None,
        "continue_unfinished_turns": body.get("continue_unfinished_turns", True) is not False,
        "resume_crashed": body.get("resume_crashed") is True,
        "session_ids": body.get("session_ids"),
        "continue_session_ids": body.get("continue_session_ids"),
        "continue_text": text,
        "expected_live_session_count": expected,
    }


def _restart_payload(prepared: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ok": True,
        "restart_id": prepared["restart_id"],
        "mode": prepared["mode"],
        "pid": os.getpid(),
        "port": hub_port(),
        "started_at": HUB_STARTED_AT,
        "sessions": prepared["sessions"],
        "session_count": prepared["session_count"],
    }


async def _prepare_restart_or_error(fields: Dict[str, Any]):
    """(payload, None) once the request is on disk and this stop is a restart, else (None, answer)."""
    if hub.restart_in_progress:
        return None, JSONResponse({"detail": "Hub 已在关闭或重启中"}, status_code=409)
    try:
        prepared = await hub.prepare_graceful_restart(**fields)
    except LiveSessionCountChanged as exc:
        return None, JSONResponse({
            "detail": str(exc),
            "code": "live_session_count_changed",
            "expected_live_session_count": exc.expected,
            "actual_live_session_count": exc.actual,
        }, status_code=409)
    except RuntimeError:
        return None, JSONResponse({"detail": "Hub 已在关闭或重启中"}, status_code=409)
    return _restart_payload(prepared), None


@app.post("/api/hub/graceful-restart")
async def api_hub_graceful_restart(req: Request):
    """The one restart entry: snapshot the live sessions, write the resume request, stop gracefully."""
    denied = _shutdown_token_error(req)
    if denied is not None:
        return denied
    body = await _json_object_body(req)
    if body is None:
        return JSONResponse({"detail": "请求体必须是 JSON 对象"}, status_code=400)
    try:
        fields = _restart_fields(body)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    payload, error = await _prepare_restart_or_error(fields)
    if error is not None:
        return error
    return JSONResponse(payload, status_code=202,
                        background=BackgroundTask(_stop_hub_like_ctrl_c, planned=True))


@app.get("/api/hub/restart-status")
async def api_hub_restart_status():
    """Read-only restart progress, answered even while the hub is stopping or resuming.

    Exempt from the shutdown gate and from the resume hold (like `/health` and `/api/hub/info`),
    and it never carries the shutdown token or any other secret: a shell polls it without one.
    """
    status = hub.restart_status()
    status.update({"started_at": HUB_STARTED_AT, "port": hub_port(), "pid": os.getpid()})
    return status


@app.post("/api/hub/restart-result/ack")
async def api_ack_restart_result(req: Request):
    if not _is_direct_local_request(req, require_origin=True):
        raise HTTPException(403, "Restart acknowledgment requires a same-origin local request")
    content_types = req.headers.getlist("content-type")
    if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/json":
        return bad_request("Content-Type 必须是 application/json。")
    body = await _json_object_body(req, reject_duplicates=True)
    if body is None or body.keys() != {"restart_id"} or not isinstance(body["restart_id"], str):
        return bad_request("请求体必须仅包含字符串 restart_id。")
    if not hub.acknowledge_restart_result(body["restart_id"]):
        return JSONResponse({"ok": False, "error": "stale_restart_id",
                             "detail": "当前没有匹配的 Hub 重启结果。"}, status_code=409)
    return Response(status_code=204)


@app.post("/api/hub/shutdown")
async def api_hub_shutdown(req: Request):
    denied = _shutdown_token_error(req)
    if denied is not None:
        return denied
    body = await _json_object_body(req)
    # Backward compatible with the desktop app's old stop: `{"for_restart": true}` means "restart
    # me, not stop me", and runs the same prepare + planned stop as /api/hub/graceful-restart.
    # Every other body (none, empty, or anything without that flag) is the final stop it always was.
    if body and body.get("for_restart") is True:
        try:
            fields = _restart_fields(body)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        payload, error = await _prepare_restart_or_error(fields)
        if error is not None:
            return error
        return JSONResponse(payload, status_code=200,
                            background=BackgroundTask(_stop_hub_like_ctrl_c, planned=True))
    # The answer goes out first; the stop runs after the response is sent.
    return JSONResponse({"ok": True}, background=BackgroundTask(_stop_hub_like_ctrl_c))


# Mount Parent MCP (/mcp)
for route in mcp_parent_app.routes:
    app.router.routes.append(route)


class TranscriptPollLogFilter(logging.Filter):
    """Leaves the console's transcript polls (several a second per visible pane) out of the access log.

    uvicorn logs each request as (client, method, path with query, HTTP version, status); failed
    polls are still logged.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            method, path, status = args[1], str(args[2]), args[4]
            if method == "GET" and "/transcript?" in path and isinstance(status, int) and status < 400:
                return False
        return True


# uvicorn's logging setup keeps filters already on its loggers.
logging.getLogger("uvicorn.access").addFilter(TranscriptPollLogFilter())

# fastmcp logs each failed tool call through rich: a boxed traceback with syntax-highlighted
# source, rendered synchronously on the event loop. In the live hub on 2026-11-12 one failed
# set_subagent_approval_rules call held the loop for 1.75 s that way (pygments lexing, regex
# compiles, imports). Plain logging writes the same traceback in milliseconds.
fastmcp.settings.enable_rich_logging = False
configure_fastmcp_logging(level=fastmcp.settings.log_level)


if __name__ == "__main__":
    # One client dropping its connection mid-accept must not take the hub off the network
    # (asyncio's Windows loop would close the listening socket); see windows_accept_guard.
    windows_accept_guard.install()
    hub.enable_doubao_service_process_control()
    port = hub_port()
    # B11: startup discovery runs in a thread, so the first /api/sessions poll answers at once.
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level="info",
        timeout_graceful_shutdown=2,
    )
