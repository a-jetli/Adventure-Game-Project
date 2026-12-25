"""Shared, toolkit-free narrative highlighting.

Both back-ends compute the same role-tagged spans over the narrative; only the
*rendering* differs (pygame blits colored glyphs, Textual builds a Rich `Text`).
This module is the single source of that pure regex logic, lifted out of the pygame
UI (now `legacy/ui.py`) in the Textual port. It imports no UI toolkit.

`compute_highlight_spans` returns spans in **application order**; callers fill a
per-position map with first-wins precedence (earlier spans claim a character before
later ones): the tracked entities (name → location → item → descriptor → npc) win
over directions, and within a category list order decides ties.
"""

from __future__ import annotations

import re

# ── semantic roles (neutral names; each back-end maps these to its own color) ───
ROLE_NAME = "name"            # the player
ROLE_LOCATION = "location"    # named places
ROLE_ITEM = "item"            # carried/known items
ROLE_DESCRIPTOR = "descriptor"  # words drawn from place names (dim, no tooltip)
ROLE_NPC = "npc"              # people
ROLE_DANGER = "danger"        # violence / threat
ROLE_MAGIC = "magic"          # the arcane
ROLE_TIME = "time"            # time of day / light
ROLE_INTERACT = "interact"    # usable features
ROLE_DIRECTION = "direction"  # compass headings
ROLE_NATURE = "nature"        # terrain / weather

# Only two kinds of span are emitted now: tracked, inspectable ENTITIES (the player,
# places, items, people, and dim descriptors drawn from place names) and compass
# DIRECTIONS. The old generic keyword groups (danger/magic/nature/time/interact) were
# dropped on purpose: highlighting every "knife" or "door" was noise and produced
# partial-word artifacts ("hoop knife" lit only "knife"). Highlighted now means
# "something you can inspect" - a real game object - plus directions for navigation.
# The ROLE_* constants above stay defined because the TUI maps them to colours; the
# dropped ones simply never appear in the output anymore.

# A direction, optionally trailing a navigation noun, so "west road" / "north gate"
# highlight as ONE span instead of just the bare compass word. Kept deliberately tight:
# a small navigation-noun set, and only when it directly follows the heading.
_DIRECTION_WORDS = (
    "north", "south", "east", "west", "northeast", "northwest", "southeast",
    "southwest", "northward", "southward", "eastward", "westward",
)
_DIRECTION_NOUNS = (
    "road", "roads", "path", "paths", "gate", "gates", "gatehouse", "way", "ways",
    "lane", "lanes", "track", "tracks", "trail", "trails", "bridge", "bridges",
    "stair", "stairs", "steps", "wall", "walls", "hedge", "quarter", "quarters",
    "quay", "dock", "docks", "pier", "ridge", "hall", "passage", "tunnel", "run",
)
_DIRECTION_RE = re.compile(
    r"\b(?:" + "|".join(_DIRECTION_WORDS) + r")(?:\s+(?:"
    + "|".join(_DIRECTION_NOUNS) + r"))?\b",
    re.IGNORECASE,
)

_DESCRIPTOR_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "at", "in", "on", "by", "for", "with", "from",
    "near", "toward", "towards", "above", "below", "off", "into", "over", "under", "through", "across",
    "edge", "road", "path",
}


def extract_location_descriptors(locations: list[str]) -> list[str]:
    """Distinctive words pulled from known place names, used as a dim secondary
    highlight (e.g. 'kettle' from 'Brine Kettle Inn'). Longest-first so the regex
    matching prefers the most specific token."""
    words = set()
    for loc in locations:
        for token in re.findall(r"[a-zA-Z]+", loc.lower()):
            if len(token) < 4:
                continue
            if token in _DESCRIPTOR_STOPWORDS:
                continue
            words.add(token)
    return sorted(words, key=len, reverse=True)


def compute_highlight_spans(
    text: str,
    *,
    player_name: str = "",
    locations: list[str] | None = None,
    items: list[str] | None = None,
    descriptors: list[str] | None = None,
    npcs: list[str] | None = None,
    npc_aliases: dict[str, str] | None = None,
) -> list[tuple[int, int, str, str | None]]:
    """Role-tag spans of `text`. Returns `(start, end, role, key)` tuples in
    application order; `key` is the lowercase entity name for tooltip lookup, or
    `None` for descriptor/keyword spans that carry no entity. Callers apply spans
    first-wins per character position to reproduce precedence."""
    locations = locations or []
    items = items or []
    descriptors = descriptors or []
    npcs = npcs or []
    npc_aliases = npc_aliases or {}
    spans: list[tuple[int, int, str, str | None]] = []

    lowered = text.lower()  # most known names are not in a given passage
    if player_name:
        for m in re.finditer(re.escape(player_name), text, re.IGNORECASE):
            spans.append((m.start(), m.end(), ROLE_NAME, player_name.lower()))
    for loc in locations:
        if len(loc) < 3 or loc.lower() not in lowered:
            continue
        for m in re.finditer(re.escape(loc), text, re.IGNORECASE):
            spans.append((m.start(), m.end(), ROLE_LOCATION, loc.lower()))
    for item in items:
        if len(item) < 3 or item.lower() not in lowered:
            continue
        for m in re.finditer(re.escape(item), text, re.IGNORECASE):
            spans.append((m.start(), m.end(), ROLE_ITEM, item.lower()))
    for descriptor in descriptors:
        if descriptor not in lowered:
            continue
        for m in re.finditer(rf"\b{re.escape(descriptor)}\b", text, re.IGNORECASE):
            spans.append((m.start(), m.end(), ROLE_DESCRIPTOR, None))
    for npc in npcs:
        if len(npc) < 3 or npc.lower() not in lowered:
            continue
        for m in re.finditer(re.escape(npc), text, re.IGNORECASE):
            spans.append((m.start(), m.end(), ROLE_NPC, npc.lower()))
    for alias, canonical in sorted(
        npc_aliases.items(), key=lambda pair: len(pair[0]), reverse=True
    ):
        if len(alias) < 3 or not canonical or alias.lower() not in lowered:
            continue
        for m in re.finditer(rf"(?<!\w){re.escape(alias)}(?!\w)", text, re.IGNORECASE):
            spans.append((m.start(), m.end(), ROLE_NPC, canonical.lower()))
    # Directions last: added after the entity spans so a named place that happens to
    # start with a heading ("West Bridge") is claimed by its location span first
    # (first-wins per character), while a bare "west road" is claimed whole here.
    for m in _DIRECTION_RE.finditer(text):
        spans.append((m.start(), m.end(), ROLE_DIRECTION, None))

    return spans
