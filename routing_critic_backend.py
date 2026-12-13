"""Zero-tool model transport and strict decision validation for the routing critic."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import os
import re
import threading
import unicodedata
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

import httpx

from routing_critic_config import RoutingCriticConfig, validate_config
from routing_critic_context import RoutingPrompt

ALLOWED_VERDICTS: frozenset[str] = frozenset({
    "MATCH", "OVERRIDE", "UNCERTAIN", "WARNING", "HIGH_RISK",
})
ALLOWED_BASIS: frozenset[str] = frozenset({"", "parent_relayed", "reasonable_exception"})
MAX_RESPONSE_BYTES = 512 * 1024  # 512 KiB
MAX_REASON_CHARS = 240
MAX_RECOMMENDATION_CHARS = 200
_STREAM_CHUNK_BYTES = 8192

_FORBIDDEN_FINISH_REASONS = frozenset({"length", "content_filter", "tool_calls"})
_CREDENTIAL_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])sk-", re.IGNORECASE),
    re.compile(r"ghp_", re.IGNORECASE),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN "),
)

# Body keys that mean the model produced something other than a plain answer.
_TOOL_MESSAGE_KEYS = ("tool_calls", "function_call", "tool_call")

# Responses envelopes carry the answer in a "message" item and nothing else; anything
# else is either a tool/refusal (never a decision) or a shape we do not understand.
_RESPONSES_ITEM_TYPES = frozenset({"message", "reasoning"})

# Characters that can rewrite how a projected string is displayed (line/paragraph
# separators and the bidi embedding/override/isolate controls).
_UNSAFE_SEPARATORS = frozenset({
    "\u0085", "\u2028", "\u2029",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
})
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_EXECUTABLE_MARKERS = (
    "<script", "</", "<iframe", "<svg", "<img", "<object", "<embed",
    "<style", "<link", "javascript:", "vbscript:", "data:text/html",
    "onerror=", "onload=", "onclick=",
)


@dataclass(frozen=True)
class RoutingDecision:
    verdict: str
    reason: str
    recommendation: str
    basis: str


class CriticFailure(Exception):
    reason_code: str

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class _DuplicateKey(ValueError):
    pass


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey("duplicate key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid constant: {value}")


def is_valid_utf8_text(value: object) -> bool:
    """True only for a str that survives a UTF-8 round trip (no lone surrogates)."""
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _has_control_chars(value: str) -> bool:
    for character in value:
        if character in _UNSAFE_SEPARATORS:
            return True
        if unicodedata.category(character) in _UNSAFE_CATEGORIES:
            return True
    return False


def is_plain_single_line(value: object) -> bool:
    """True when `value` is valid UTF-8 text with no control, separator or bidi chars."""
    return is_valid_utf8_text(value) and not _has_control_chars(value)


def looks_unsafe(value: str) -> bool:
    lowered = value.lower()
    if any(marker in lowered for marker in _EXECUTABLE_MARKERS):
        return True
    if "bearer " in lowered or re.search(r"<[A-Za-z/!?]", value):
        return True
    if any(pattern.search(value) for pattern in _CREDENTIAL_PATTERNS):
        return True
    return False


def is_safe_plain_text(value: object) -> bool:
    """The single plain-text policy shared by decision parsing and row projection."""
    return is_plain_single_line(value) and not looks_unsafe(value)


def echoes_secret(value: str, sensitive_values: Iterable[str] = ()) -> bool:
    """Detect a resolved credential echoed back, scaled to the secret's own length.

    A long key is caught anywhere in the field; a short one only on a token boundary or
    as the whole field, so a four-character key cannot reject an unrelated word.
    """
    if not isinstance(value, str) or not value:
        return False
    lowered = value.lower()
    stripped = value.strip()
    for item in sensitive_values:
        if not isinstance(item, str):
            continue
        secret = item.strip()
        if not secret:
            continue
        length = len(secret)
        if length >= 6:
            if secret.lower() in lowered:
                return True
        elif length >= 3:
            if stripped == secret:
                return True
            if re.search(
                r"(?<![A-Za-z0-9_])" + re.escape(secret) + r"(?![A-Za-z0-9_])",
                value,
                re.IGNORECASE,
            ):
                return True
        elif stripped == secret:
            return True
    return False


def parse_decision(
    text: str,
    *,
    directive_present: bool,
    sensitive_values: tuple[str, ...] = (),
) -> RoutingDecision:
    """Parse one provider answer; every rejection is a sanitized reason code."""
    try:
        return _parse_decision(
            text, directive_present=directive_present, sensitive_values=sensitive_values)
    except CriticFailure:
        raise
    except RecursionError:
        # Deeply nested JSON must degrade to a reason code, never crash the caller.
        raise CriticFailure("invalid_json") from None
    except (TypeError, ValueError, AttributeError, IndexError, KeyError):
        raise CriticFailure("invalid_schema") from None


def _parse_decision(
    text: object,
    *,
    directive_present: bool,
    sensitive_values: tuple[str, ...],
) -> RoutingDecision:
    if not is_valid_utf8_text(text) or not text.strip():
        raise CriticFailure("invalid_json")
    if "```" in text:
        raise CriticFailure("invalid_json")
    try:
        payload = json.loads(
            text,
            object_pairs_hook=_reject_duplicates,
            parse_constant=_reject_constant,
        )
    except (TypeError, ValueError, RecursionError):
        raise CriticFailure("invalid_json") from None

    if not isinstance(payload, dict):
        raise CriticFailure("invalid_schema")
    if set(payload) != {"verdict", "reason", "recommendation", "basis"}:
        raise CriticFailure("invalid_schema")
    if not all(isinstance(payload[key], str) for key in payload):
        raise CriticFailure("invalid_schema")

    reason = payload["reason"]
    recommendation = payload["recommendation"]
    if len(reason) > MAX_REASON_CHARS or len(recommendation) > MAX_RECOMMENDATION_CHARS:
        raise CriticFailure("invalid_schema")

    secrets = tuple(
        item for item in sensitive_values if isinstance(item, str) and item.strip())
    for value in payload.values():
        if not is_plain_single_line(value):
            raise CriticFailure("unsafe_output")
        if looks_unsafe(value):
            raise CriticFailure("unsafe_output")
        if echoes_secret(value, secrets):
            raise CriticFailure("unsafe_output")

    verdict = payload["verdict"].strip()
    reason = reason.strip()
    recommendation = recommendation.strip()
    basis = payload["basis"].strip()
    if verdict not in ALLOWED_VERDICTS or basis not in ALLOWED_BASIS:
        raise CriticFailure("invalid_schema")

    if verdict == "MATCH":
        if reason or recommendation or basis:
            raise CriticFailure("invalid_schema")
    elif verdict == "OVERRIDE":
        if not reason or recommendation or basis not in {"parent_relayed", "reasonable_exception"}:
            raise CriticFailure("invalid_schema")
        if basis == "parent_relayed" and not directive_present:
            raise CriticFailure("invalid_schema")
    elif verdict == "UNCERTAIN":
        if not reason or recommendation or basis:
            raise CriticFailure("invalid_schema")
    else:  # WARNING and HIGH_RISK
        if not reason or not recommendation or basis:
            raise CriticFailure("invalid_schema")

    return RoutingDecision(
        verdict=verdict, reason=reason, recommendation=recommendation, basis=basis)


def _has_tool_payload(container: Mapping[str, Any]) -> bool:
    for key in _TOOL_MESSAGE_KEYS:
        value = container.get(key)
        if value is not None and not (key == "tool_calls" and value == []):
            return True
    return False


def _extract_chat(data: object) -> str:
    if not isinstance(data, dict):
        raise CriticFailure("invalid_schema")
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise CriticFailure("invalid_schema")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise CriticFailure("invalid_schema")
    if choice.get("finish_reason") in _FORBIDDEN_FINISH_REASONS:
        raise CriticFailure("invalid_schema")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise CriticFailure("invalid_schema")
    if _has_tool_payload(message) or message.get("refusal"):
        raise CriticFailure("invalid_schema")
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in (None, "text", "output_text"):
                raise CriticFailure("invalid_schema")
            if not isinstance(part.get("text"), str):
                raise CriticFailure("invalid_schema")
            parts.append(part["text"])
        text = "".join(parts)
    else:
        raise CriticFailure("invalid_schema")
    if not text.strip():
        raise CriticFailure("invalid_schema")
    return text


def _extract_responses(data: object) -> str:
    if not isinstance(data, dict):
        raise CriticFailure("invalid_schema")
    status = data.get("status")
    if status is not None and status != "completed":
        raise CriticFailure("invalid_schema")

    output = data.get("output")
    texts: list[str] = []
    if output is not None:
        if not isinstance(output, list):
            raise CriticFailure("invalid_schema")
        for item in output:
            if not isinstance(item, dict):
                raise CriticFailure("invalid_schema")
            item_type = item.get("type")
            if item_type not in _RESPONSES_ITEM_TYPES:
                # Tool calls, refusals and any unknown item type are never a decision.
                raise CriticFailure("invalid_schema")
            if _has_tool_payload(item) or item.get("refusal"):
                raise CriticFailure("invalid_schema")
            if item_type != "message":
                # A reasoning item never carries the decision; ignore its text.
                continue
            content = item.get("content")
            if content is None:
                continue
            if not isinstance(content, list):
                raise CriticFailure("invalid_schema")
            buffer: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    raise CriticFailure("invalid_schema")
                part_type = part.get("type")
                if part_type == "refusal":
                    raise CriticFailure("invalid_schema")
                if part_type not in (None, "output_text", "text"):
                    continue
                if not isinstance(part.get("text"), str):
                    raise CriticFailure("invalid_schema")
                buffer.append(part["text"])
            text = "".join(buffer)
            if text.strip():
                texts.append(text)

    top_level = data.get("output_text")
    if texts:
        if len(set(texts)) > 1:
            raise CriticFailure("invalid_schema")
        text = texts[0]
        if isinstance(top_level, str) and top_level.strip() and top_level != text:
            raise CriticFailure("invalid_schema")
        return text
    if isinstance(top_level, str) and top_level.strip():
        return top_level
    raise CriticFailure("invalid_schema")


def _request_body(config: RoutingCriticConfig, prompt: RoutingPrompt) -> dict[str, Any]:
    messages = [
        {"role": "system", "content": prompt.system},
        {"role": "user", "content": prompt.user},
    ]
    if config.protocol == "responses":
        body: dict[str, Any] = {
            "model": config.model,
            "input": messages,
            "text": {"format": {"type": "json_object"}},
            "max_output_tokens": config.max_output_tokens,
            "store": False,
        }
        if config.reasoning_effort is not None:
            body["reasoning"] = {"effort": config.reasoning_effort}
        return body
    body = {
        "model": config.model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "max_completion_tokens": config.max_output_tokens,
    }
    if config.reasoning_effort is not None:
        body["reasoning_effort"] = config.reasoning_effort
    return body


# --- httpx log hygiene -------------------------------------------------------------
#
# httpx logs every request at INFO as "HTTP Request: POST <url> ...".  That line names
# the critic endpoint, so a raw log record would leak the reviewer base URL into the
# application log.  The filter is attached to the "httpx" logger only (root levels are
# never touched), and it only drops records that mention a critic origin which is
# actually in flight, so unrelated httpx traffic keeps logging normally.

_ACTIVE_ORIGINS: dict[str, int] = {}
_ACTIVE_ORIGINS_LOCK = threading.Lock()


class _CriticEndpointLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno > logging.INFO:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        with _ACTIVE_ORIGINS_LOCK:
            active = tuple(_ACTIVE_ORIGINS)
        return not any(origin and origin in message.lower() for origin in active)


_LOG_FILTER = _CriticEndpointLogFilter()
_LOG_FILTER_LOCK = threading.Lock()


def _install_httpx_log_filter() -> None:
    """Attach the filter exactly once per process, however often this module reloads."""
    with _LOG_FILTER_LOCK:
        logger = logging.getLogger("httpx")
        if _LOG_FILTER not in logger.filters:
            logger.addFilter(_LOG_FILTER)


def _endpoint_origin(endpoint: str) -> str:
    try:
        parsed = urlsplit(endpoint)
    except (TypeError, ValueError):
        return ""
    if not parsed.scheme or not parsed.netloc:
        return ""
    authority = parsed.netloc.lower()
    if parsed.scheme in ("https", "http"):
        authority = authority.removesuffix(":443" if parsed.scheme == "https" else ":80")
    return f"{parsed.scheme.lower()}://{authority}"


def _activate_origin(origin: str) -> None:
    if not origin:
        return
    with _ACTIVE_ORIGINS_LOCK:
        _ACTIVE_ORIGINS[origin] = _ACTIVE_ORIGINS.get(origin, 0) + 1


def _deactivate_origin(origin: str) -> None:
    if not origin:
        return
    with _ACTIVE_ORIGINS_LOCK:
        remaining = _ACTIVE_ORIGINS.get(origin, 0) - 1
        if remaining > 0:
            _ACTIVE_ORIGINS[origin] = remaining
        else:
            _ACTIVE_ORIGINS.pop(origin, None)


_install_httpx_log_filter()


def _declared_length(response: httpx.Response) -> int | None:
    raw = response.headers.get("content-length")
    if raw is None:
        return None
    text = raw.strip()
    if not text.isdigit():
        return None
    return int(text)


class RoutingCriticBackend:
    def __init__(
        self,
        *,
        secrets: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
        forbidden_env_names: Iterable[str] = (),
    ) -> None:
        self._secrets = secrets
        self._transport = transport
        self._forbidden_env_names = frozenset(
            str(name).strip().upper() for name in forbidden_env_names if str(name).strip())

    def _validated(self, config: object, forbidden_env_names: Iterable[str] | None) -> RoutingCriticConfig:
        """Re-check every policy at the boundary, before any environment read.

        The coordinator validates on the way in, but this object is also a public entry
        point: a caller can hand it a config built by hand.  Validating here means an
        invalid endpoint, protocol, model, header map or forbidden env name fails with
        ``invalid_config`` and never costs an environment lookup or an HTTP attempt.
        """
        if not isinstance(config, RoutingCriticConfig) or config._malformed_extra_headers:
            raise CriticFailure("invalid_config")
        extra = frozenset(self._forbidden_env_names)
        if forbidden_env_names is not None:
            extra |= frozenset(
                str(name).strip().upper() for name in forbidden_env_names if str(name).strip())
        raw = {
            "enabled": config.enabled,
            "protocol": config.protocol,
            "base_url": config.base_url,
            "model": config.model,
            "api_key_env": config.api_key_env,
            "extra_headers": config.extra_headers,
            "reasoning_effort": config.reasoning_effort,
            "use_env_proxy": config.use_env_proxy,
            "timeout_sec": config.timeout_sec,
            "max_concurrency": config.max_concurrency,
            "max_input_chars": config.max_input_chars,
            "max_output_tokens": config.max_output_tokens,
        }
        try:
            validated = validate_config(raw, forbidden_env_names=extra)
        except (TypeError, ValueError):
            raise CriticFailure("invalid_config") from None
        if not validated.endpoint or not validated.model.strip():
            raise CriticFailure("invalid_config")
        return validated

    async def _post(
        self,
        config: RoutingCriticConfig,
        endpoint: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
    ) -> bytes:
        # A plaintext endpoint is only ever loopback, and a loopback review must not be
        # routed through an environment proxy that could be a remote host.
        url = urlsplit(endpoint)
        trust_env = config.use_env_proxy and url.hostname not in {"localhost", "127.0.0.1", "::1"}
        origin = _endpoint_origin(endpoint)
        request_headers = {"Accept-Encoding": "identity", **dict(headers)}
        _activate_origin(origin)
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                follow_redirects=False,
                trust_env=trust_env,
                timeout=httpx.Timeout(config.timeout_sec),
            ) as client:
                async with client.stream(
                    "POST", endpoint, headers=request_headers, json=dict(body)
                ) as response:
                    status = response.status_code
                    if status in (401, 403):
                        raise CriticFailure("auth_error")
                    if status in (402, 429):
                        raise CriticFailure("quota_exhausted")
                    if status != 200:
                        raise CriticFailure("http_error")
                    encoding = (response.headers.get("content-encoding") or "").strip().lower()
                    if encoding not in ("", "identity"):
                        # A compressed body would let a small Content-Length expand past the cap.
                        raise CriticFailure("http_error")
                    declared = _declared_length(response)
                    if declared is not None and declared > MAX_RESPONSE_BYTES:
                        raise CriticFailure("response_too_large")
                    raw = bytearray()
                    # In-memory transports may supply an already materialized response.
                    if response.is_stream_consumed:
                        if len(response.content) > MAX_RESPONSE_BYTES:
                            raise CriticFailure("response_too_large")
                        return response.content
                    async for chunk in response.aiter_raw(chunk_size=_STREAM_CHUNK_BYTES):
                        if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                            # Abort mid-stream instead of buffering an oversized body.
                            raise CriticFailure("response_too_large")
                        raw.extend(chunk)
                    return bytes(raw)
        finally:
            _deactivate_origin(origin)

    async def review(
        self,
        config: RoutingCriticConfig,
        prompt: RoutingPrompt,
        *,
        directive_present: bool,
        forbidden_env_names: Iterable[str] | None = None,
    ) -> RoutingDecision:
        config = self._validated(config, forbidden_env_names)
        headers, sensitive = self._credentials(config, redact_saved=True)
        text = await self._request_text(config, headers, _request_body(config, prompt), config.timeout_sec)
        return parse_decision(text, directive_present=directive_present, sensitive_values=tuple(sensitive))

    def _credentials(
        self, config: RoutingCriticConfig, *, redact_saved: bool = False,
    ) -> tuple[dict[str, str], list[str]]:
        raw = os.environ.get(config.api_key_env, "")
        from_env = bool(raw.strip())
        if not from_env and self._secrets is not None:
            raw = self._secrets.resolve_key(config)[0]
        if not raw or not raw.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise CriticFailure("missing_key")
        headers = {}
        for name, spec in config.extra_headers.items():
            value = os.environ.get(spec["env"], "")
            if not value.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise CriticFailure("missing_header")
            headers[name] = value.strip()
        sensitive = [raw.strip(), *headers.values()]
        # A resolved DPAPI key is already in sensitive. Only an env override can hide a second key.
        if redact_saved and from_env and self._secrets is not None:
            saved = self._secrets.saved_key_value()
            if saved:
                sensitive.append(saved)
        headers["Authorization"] = f"Bearer {raw.strip()}"
        return headers, sensitive

    async def probe(
        self, config: RoutingCriticConfig, *, forbidden_env_names: Iterable[str] | None = None,
    ) -> None:
        config = self._validated(config, forbidden_env_names)
        headers, _ = self._credentials(config)
        messages = [{"role": "user", "content": "Reply with OK."}]
        body = ({"model": config.model, "input": messages, "store": False}
                if config.protocol == "responses" else {"model": config.model, "messages": messages})
        await self._request_text(config, headers, body, min(float(config.timeout_sec), 20.0))

    async def _request_text(
        self, config: RoutingCriticConfig, headers: Mapping[str, str], body: Mapping[str, Any], timeout: float,
    ) -> str:
        try:
            raw = await asyncio.wait_for(
                self._post(config, config.endpoint, headers, body), timeout=timeout)
        except CriticFailure:
            raise
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise CriticFailure("timeout") from None
        except httpx.TransportError:
            raise CriticFailure("network_error") from None
        except OSError:
            raise CriticFailure("network_error") from None
        except Exception:
            raise CriticFailure("internal_error") from None

        try:
            data = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_reject_duplicates,
                parse_constant=_reject_constant,
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise CriticFailure("invalid_json") from None
        except (TypeError, MemoryError):
            raise CriticFailure("invalid_json") from None

        try:
            if config.protocol == "responses":
                text = _extract_responses(data)
            else:
                text = _extract_chat(data)
            if not text.strip():
                raise CriticFailure("invalid_schema")
            return text
        except CriticFailure:
            raise
        except RecursionError:
            raise CriticFailure("invalid_json") from None
        except (TypeError, ValueError, AttributeError, IndexError, KeyError):
            raise CriticFailure("invalid_schema") from None
