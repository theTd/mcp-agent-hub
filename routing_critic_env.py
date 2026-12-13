"""Process-wide protected environment names for the routing critic."""
from __future__ import annotations

import os
import threading
from typing import Mapping

BASE_PROTECTED_ENV_NAMES: frozenset[str] = frozenset({
    "HUB_ROUTING_CRITIC_API_KEY",
    "HUB_REVIEWER_API_KEY",
})

_LOCK = threading.Lock()
_REGISTERED: set[str] = set(BASE_PROTECTED_ENV_NAMES)


def _normalized(names: object) -> set[str]:
    if not isinstance(names, (frozenset, set, tuple, list)):
        return set()
    return {name.strip().upper() for name in names
            if isinstance(name, str) and name.strip()}


def register_protected_env_names(names: frozenset[str]) -> None:
    """Monotonically widen the protected set; names are never removed in a process."""
    normalized = _normalized(names)
    if not normalized:
        return
    with _LOCK:
        _REGISTERED.update(normalized)


def protected_env_names() -> frozenset[str]:
    with _LOCK:
        return frozenset(_REGISTERED)


def scrub_env(
    env: Mapping[str, str],
    *,
    additional: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Drop protected variables from a copy, case-insensitively."""
    blocked = set(protected_env_names())
    blocked.update(_normalized(additional))
    return {key: value for key, value in env.items()
            if not isinstance(key, str) or key.upper() not in blocked}


def child_env(
    overrides: Mapping[str, str] | None = None,
    *,
    additional: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """A child environment where neither inherited nor overridden names can re-inject a secret."""
    merged = dict(os.environ)
    if overrides:
        merged.update(overrides)
    return scrub_env(merged, additional=additional)
