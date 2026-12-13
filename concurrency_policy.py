"""Engine and engine-group concurrency: config parsing, API validation, raw-file updates.

Two constraints stack, and neither replaces the other:

* the **engine** limit caps every live turn of one engine (one CLI process type), and
* the **model group** limit (the aggregator prefix, see ``extract_model_group``) caps the live
  turns that share one upstream channel on top of that engine.  A model that belongs to no group
  is limited by its engine alone.

Metering is one explicit ``turn_open`` per active turn: a turn that is ``waiting_parent`` still
holds its slot, a ``completed`` one has given it back, and a TUI parked at an empty interaction
prompt was never open.  The scheduler that spends these limits lives in the hub; nothing here
touches a session, a clock or a lock, so every rule below is testable in isolation.

Config is read from the top-level ``concurrency`` section of ``agent_profiles.json``:

``{"default": 6, "engines": {"claude": 4}, "model_groups": {"claude": {"zenmux": 2}},
   "max_queue": 200, "queue_timeout_sec": 0}``

Parsing is deliberately forgiving (a hand-edited profile must never stop the hub from starting),
while ``POST /api/engines/{engine}/concurrency`` is strict: an API caller gets a
``ConcurrencyValidationError`` instead of a silently ignored number.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Optional, Tuple

DEFAULT_MAX_QUEUE = 200
MAX_QUEUE_LIMIT = 1000
DEFAULT_QUEUE_TIMEOUT_SEC = 0
MAX_QUEUE_TIMEOUT_SEC = 86400
MAX_CONCURRENCY_VALUE = 64

LOGGER = logging.getLogger(__name__)


class ConcurrencyValidationError(ValueError):
    """A strict rejection of ``POST /api/engines/{engine}/concurrency`` input."""


class CapacityError(RuntimeError):
    """No slot for a spawn right now.

    ``capacity`` is the diagnostic snapshot the API and the MCP call return to the caller (the
    limit that was hit, how many slots are taken, the queue depth), and ``reason`` inside it is
    what the error code is taken from.
    """

    def __init__(self, message: str, *, capacity: Dict[str, Any]) -> None:
        super().__init__(message)
        self.capacity = dict(capacity)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "error": str(self.capacity.get("reason") or "capacity_full"),
            "message": str(self),
            "capacity": dict(self.capacity),
        }


@dataclass(frozen=True)
class ConcurrencyConfig:
    """The parsed ``concurrency`` section: ``None`` means unlimited at that level."""

    default: Optional[int] = None
    engines: Dict[str, int] = field(default_factory=dict)
    model_groups: Dict[str, Dict[str, int]] = field(default_factory=dict)
    max_queue: int = DEFAULT_MAX_QUEUE
    queue_timeout_sec: int = DEFAULT_QUEUE_TIMEOUT_SEC

    def to_dict(self) -> Dict[str, Any]:
        return {
            "default": self.default,
            "engines": copy.deepcopy(dict(self.engines)),
            "model_groups": copy.deepcopy(
                {name: dict(limits) for name, limits in self.model_groups.items()}
            ),
            "max_queue": self.max_queue,
            "queue_timeout_sec": self.queue_timeout_sec,
        }


@dataclass(frozen=True)
class ConcurrencyLimit:
    """The two limits that apply to one (engine, group) pair; either may be unlimited."""

    engine: Optional[int]
    group: Optional[int]

    @property
    def has_limit(self) -> bool:
        return self.engine is not None or self.group is not None


def _warn(logger: Any, message: str) -> None:
    """Log a skipped config entry; a logger passed in is diagnostic only, never load-bearing."""
    target = logger if logger is not None else LOGGER
    try:
        target.warning(message)
    except Exception:  # noqa: BLE001 - logging must not break config parsing
        pass


def _is_int(value: Any) -> bool:
    """True ints only: ``bool`` is an ``int`` subclass and ``True`` must never mean "1 slot"."""
    return isinstance(value, int) and not isinstance(value, bool)


def _clamp_int(
    value: Any,
    *,
    low: int,
    high: int,
    default: int,
    name: str,
    logger: Any,
) -> int:
    if not _is_int(value):
        _warn(
            logger,
            f"concurrency.{name} must be an integer, got {value!r}; using {default}",
        )
        return default
    if value < low:
        _warn(logger, f"concurrency.{name}={value} is below {low}; using {low}")
        return low
    if value > high:
        _warn(logger, f"concurrency.{name}={value} is above {high}; using {high}")
        return high
    return value


def _normalize_limit(value: Any, *, where: str, logger: Any) -> Optional[int]:
    """A lenient limit: ``None``/``0`` mean unlimited, out-of-range ints are truncated."""
    if value is None:
        return None
    if not _is_int(value):
        _warn(logger, f"{where} must be an integer or null, got {value!r}; leaving it unlimited")
        return None
    if value == 0:
        return None
    if value < 0:
        _warn(logger, f"{where}={value} is negative; leaving it unlimited")
        return None
    if value > MAX_CONCURRENCY_VALUE:
        _warn(
            logger,
            f"{where}={value} is above {MAX_CONCURRENCY_VALUE}; truncating to "
            f"{MAX_CONCURRENCY_VALUE}",
        )
        return MAX_CONCURRENCY_VALUE
    return value


def _normalize_engine_name(key: Any) -> Optional[str]:
    if not isinstance(key, str):
        return None
    name = key.strip()
    return name or None


def _normalize_group_name(key: Any) -> Optional[str]:
    """A group is the aggregator prefix: one word, no slash (the slash splits model ids)."""
    name = _normalize_engine_name(key)
    if name is None:
        return None
    if "/" in name or any(char.isspace() for char in name):
        return None
    return name


def normalize_concurrency_config(
    raw: Any,
    *,
    known_engines: Optional[Iterable[str]] = None,
    logger: Any = None,
) -> ConcurrencyConfig:
    """Read the ``concurrency`` section tolerantly; a broken entry is skipped with a warning."""
    if not isinstance(raw, dict):
        if raw is not None:
            _warn(logger, f"concurrency section must be an object, got {type(raw).__name__}; ignoring it")
        return ConcurrencyConfig()

    known = None if known_engines is None else set(known_engines)

    default = _normalize_limit(raw.get("default"), where="concurrency.default", logger=logger)

    engines: Dict[str, int] = {}
    raw_engines = raw.get("engines")
    if raw_engines is not None and not isinstance(raw_engines, dict):
        _warn(
            logger,
            f"concurrency.engines must be an object, got {type(raw_engines).__name__}; ignoring it",
        )
        raw_engines = {}
    for key, value in (raw_engines or {}).items():
        name = _normalize_engine_name(key)
        if name is None:
            _warn(logger, f"concurrency.engines has a blank or non-string engine name ({key!r}); skipping")
            continue
        if known is not None and name not in known:
            _warn(logger, f"concurrency.engines names unknown engine {name!r}; skipping")
            continue
        limit = _normalize_limit(value, where=f"concurrency.engines.{name}", logger=logger)
        if limit is None:
            if value is not None:
                _warn(logger, f"concurrency.engines.{name} does not limit anything; dropping it")
            continue
        engines[name] = limit

    model_groups: Dict[str, Dict[str, int]] = {}
    raw_groups = raw.get("model_groups")
    if raw_groups is not None and not isinstance(raw_groups, dict):
        _warn(
            logger,
            f"concurrency.model_groups must be an object, got {type(raw_groups).__name__}; ignoring it",
        )
        raw_groups = {}
    for engine_key, group_limits in (raw_groups or {}).items():
        engine = _normalize_engine_name(engine_key)
        if engine is None:
            _warn(
                logger,
                f"concurrency.model_groups has a blank or non-string engine name ({engine_key!r}); skipping",
            )
            continue
        if known is not None and engine not in known:
            _warn(logger, f"concurrency.model_groups names unknown engine {engine!r}; skipping")
            continue
        if not isinstance(group_limits, dict):
            _warn(
                logger,
                f"concurrency.model_groups.{engine} must be an object, got "
                f"{type(group_limits).__name__}; skipping",
            )
            continue
        limits: Dict[str, int] = {}
        for group_key, value in group_limits.items():
            group = _normalize_group_name(group_key)
            if group is None:
                _warn(
                    logger,
                    f"concurrency.model_groups.{engine} has an unusable group name ({group_key!r}); "
                    "groups must be non-empty, without '/' or whitespace; skipping",
                )
                continue
            limit = _normalize_limit(
                value, where=f"concurrency.model_groups.{engine}.{group}", logger=logger
            )
            if limit is None:
                if value is not None:
                    _warn(
                        logger,
                        f"concurrency.model_groups.{engine}.{group} does not limit anything; dropping it",
                    )
                continue
            limits[group] = limit
        if limits:
            model_groups[engine] = limits

    max_queue = _clamp_int(
        raw.get("max_queue", DEFAULT_MAX_QUEUE),
        low=0,
        high=MAX_QUEUE_LIMIT,
        default=DEFAULT_MAX_QUEUE,
        name="max_queue",
        logger=logger,
    )
    queue_timeout_sec = _clamp_int(
        raw.get("queue_timeout_sec", DEFAULT_QUEUE_TIMEOUT_SEC),
        low=0,
        high=MAX_QUEUE_TIMEOUT_SEC,
        default=DEFAULT_QUEUE_TIMEOUT_SEC,
        name="queue_timeout_sec",
        logger=logger,
    )

    return ConcurrencyConfig(
        default=default,
        engines=engines,
        model_groups=model_groups,
        max_queue=max_queue,
        queue_timeout_sec=queue_timeout_sec,
    )


def _strict_limit(value: Any, *, field_name: str) -> Optional[int]:
    """``None``/``0`` mean "clear the limit"; anything else must be a real 1..64."""
    if value is None:
        return None
    if not _is_int(value):
        raise ConcurrencyValidationError(
            f"{field_name} 必须是 1 到 {MAX_CONCURRENCY_VALUE} 之间的整数，或 null/0 表示不限；"
            f"收到 {value!r}"
        )
    if value == 0:
        return None
    if value < 1 or value > MAX_CONCURRENCY_VALUE:
        raise ConcurrencyValidationError(
            f"{field_name} 必须在 1 到 {MAX_CONCURRENCY_VALUE} 之间，或 null/0 表示不限；收到 {value}"
        )
    return value


def patch_global_concurrency(raw_data: Dict[str, Any], updates: Dict[str, Any]) -> None:
    """Validate and update just the global fields in the stored concurrency section."""
    if not isinstance(updates, dict) or not updates or updates.keys() - {"default", "max_queue"}:
        raise ConcurrencyValidationError("请求体只能包含 default 和 max_queue，且至少包含一项。")

    existing = raw_data.get("concurrency")
    section = dict(existing) if isinstance(existing, dict) else {}
    if "default" in updates:
        section["default"] = _strict_limit(updates["default"], field_name="default")
    if "max_queue" in updates:
        max_queue = updates["max_queue"]
        if not _is_int(max_queue) or not 0 <= max_queue <= MAX_QUEUE_LIMIT:
            raise ConcurrencyValidationError(f"max_queue 必须是 0 到 {MAX_QUEUE_LIMIT} 之间的整数。")
        section["max_queue"] = max_queue
    raw_data["concurrency"] = section


def validate_engine_concurrency_update(
    engine: str,
    max_concurrency: Any,
    model_group_limits: Any,
    *,
    valid_engines: Iterable[str],
    available_groups: Optional[Iterable[str]] = None,
) -> Tuple[Optional[int], Dict[str, int]]:
    """Validate one engine's new limits and return ``(engine_limit, {group: limit})``."""
    known = [name for name in valid_engines]
    if engine not in known:
        raise ConcurrencyValidationError(
            f"未知引擎 {engine!r}；可用引擎: {', '.join(sorted(known))}"
        )

    engine_limit = _strict_limit(max_concurrency, field_name=f"engines.{engine}.max_concurrency")

    if model_group_limits is None:
        return engine_limit, {}
    if not isinstance(model_group_limits, dict):
        raise ConcurrencyValidationError(
            "model_group_limits 必须是一个对象（分组名 -> 上限），或 null；"
            f"收到 {type(model_group_limits).__name__}"
        )

    groups_known = None if available_groups is None else set(available_groups)
    limits: Dict[str, int] = {}
    for key, value in model_group_limits.items():
        if not isinstance(key, str) or not key.strip():
            raise ConcurrencyValidationError(
                f"model_group_limits 的分组名必须是非空字符串；收到 {key!r}"
            )
        group = key.strip()
        if groups_known is not None and group not in groups_known:
            available = ", ".join(sorted(groups_known)) or "（无）"
            raise ConcurrencyValidationError(
                f"未知模型分组 {group!r}；可用分组: {available}"
            )
        limit = _strict_limit(value, field_name=f"model_groups.{engine}.{group}")
        if limit is None:
            continue
        limits[group] = limit
    return engine_limit, limits


def concurrency_limit(cfg: ConcurrencyConfig, engine: str, group: str = "") -> ConcurrencyLimit:
    """The limit that applies to a turn, engine override first and group on top."""
    eng_lim = cfg.engines[engine] if engine in cfg.engines else cfg.default
    grp_lim = cfg.model_groups.get(engine, {}).get(group) if group else None
    return ConcurrencyLimit(engine=eng_lim, group=grp_lim)


def _stored_group_limits(model_group_limits: Any) -> Dict[str, int]:
    """The group caps an update really stores: non-blank names with a positive real int.

    Nothing else can survive here.  ``validate_engine_concurrency_update`` already dropped
    ``None``/``0`` entries (they mean "clear"), so a value reaching this point is a cap or garbage;
    garbage is dropped rather than written as a broken number.
    """
    stored: Dict[str, int] = {}
    if not isinstance(model_group_limits, dict):
        return stored
    for key, value in model_group_limits.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            continue
        stored[key.strip()] = int(value)
    return stored


def apply_engine_concurrency_to_raw(
    raw_data: Dict[str, Any],
    engine: str,
    max_concurrency: Optional[int],
    model_group_limits: Dict[str, int],
) -> Dict[str, Any]:
    """Write one engine's limits into a decoded ``agent_profiles.json``, touching nothing else.

    Returns the updated ``concurrency`` section.  ``max_concurrency`` of ``None`` removes the
    engine entry (it falls back to ``default``).

    The group caps are a **whole-set replacement** for this engine: the caller hands the complete
    result of ``validate_engine_concurrency_update`` (which already dropped ``None``/``0`` entries),
    and whatever it does not name is cleared.  Merging instead would make clearing impossible --
    the validator deliberately drops every ``None``/``0`` entry, so a merge could never remove a
    previously saved cap.  An empty result removes the engine's group section entirely.
    """
    existing = raw_data.get("concurrency")
    section: Dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

    engines = section.get("engines")
    engines = dict(engines) if isinstance(engines, dict) else {}
    if max_concurrency is None:
        engines.pop(engine, None)
    else:
        engines[engine] = int(max_concurrency)
    if engines:
        section["engines"] = engines
    else:
        section.pop("engines", None)

    model_groups = section.get("model_groups")
    model_groups = dict(model_groups) if isinstance(model_groups, dict) else {}
    groups = _stored_group_limits(model_group_limits)
    if groups:
        model_groups[engine] = groups
    else:
        model_groups.pop(engine, None)
    if model_groups:
        section["model_groups"] = model_groups
    else:
        section.pop("model_groups", None)

    raw_data["concurrency"] = section
    return section
