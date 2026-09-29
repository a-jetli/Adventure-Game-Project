"""Stable internal IDs for campaign records.

Names are display data and may change. These IDs are generated once and stay fixed.
"""

from __future__ import annotations

import re
import uuid


ID_PREFIXES = {
    "location": "loc",
    "person": "npc",
    "creature": "creature",
    "item": "item",
    "faction": "faction",
    "fact": "fact",
    "hook": "hook",
    "event": "event",
    "arc": "arc",
    "job": "job",
}

_PREFIX_TO_KIND = {prefix: kind for kind, prefix in ID_PREFIXES.items()}
_STABLE_ID_RE = re.compile(r"^([a-z]+):([0-9a-f]{32})$")


def new_stable_id(kind: str) -> str:
    """Return a new type-prefixed UUID, such as ``loc:<32 hex characters>``."""
    try:
        prefix = ID_PREFIXES[kind]
    except KeyError as exc:
        raise ValueError(f"unknown stable-id kind: {kind}") from exc
    return f"{prefix}:{uuid.uuid4().hex}"


def normalize_alias(value: str) -> str:
    """Normalize a display name for exact alias matching."""
    return " ".join(value.casefold().split())


def stable_id_kind(value: str) -> str | None:
    """Return the record kind encoded in a valid stable ID, otherwise ``None``."""
    match = _STABLE_ID_RE.fullmatch(value or "")
    if match is None:
        return None
    return _PREFIX_TO_KIND.get(match.group(1))


def is_stable_id(value: str, kind: str | None = None) -> bool:
    """Check the ID format and, when supplied, its expected record kind."""
    actual = stable_id_kind(value)
    return actual is not None and (kind is None or actual == kind)
