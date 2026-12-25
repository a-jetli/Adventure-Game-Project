import re
import uuid

ID_PREFIXES = {
    "location": "loc", "person": "npc", "creature": "creature", "item": "item", "faction": "faction",
    "fact": "fact", "hook": "hook",
}
KINDS = {prefix: kind for kind, prefix in ID_PREFIXES.items()}


def new_stable_id(kind: str) -> str:
    return f"{ID_PREFIXES[kind]}:{uuid.uuid4().hex}"


def stable_id_kind(value: str | None) -> str | None:
    match = re.fullmatch(r"([a-z]+):[0-9a-f]{32}", value or "")
    return KINDS.get(match.group(1)) if match else None


def normalize_alias(value: str) -> str:
    return " ".join(value.casefold().split())
