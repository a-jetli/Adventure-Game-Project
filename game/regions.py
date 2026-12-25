"""Region seeds: what makes one area sound and feel unlike the last.

The model names a region and may only report entering it. Python draws its sounds,
mood, livelihood and habits once and keeps them. A draw depends only on the campaign's
seed and the regions already drawn, so a repeated draw gives the same answer.
"""

from __future__ import annotations

import random
import re
import tomllib
import zlib
from functools import lru_cache
from pathlib import Path

from game.identity import normalize_alias

SEEDS_PATH = Path(__file__).resolve().parents[1] / "prompts" / "region_seeds.toml"
GLOOMY_SHARE, GRIM_GLOOMY_SHARE = 0.2, 0.45
_GRIM = re.compile(r"\b(grim|bleak|dark|noir|gothic|horror|dread|hopeless|brutal)", re.I)


@lru_cache(maxsize=1)
def _lists() -> dict:
    return tomllib.loads(SEEDS_PATH.read_text(encoding="utf-8"))


def campaign_seed(player) -> int:
    """A stable seed for saves made before regions existed."""
    return zlib.crc32(f"{player.name}|{player.background}|{player.setting}".encode()) or 1


def _fresh(rng: random.Random, options: list, used: list, memory: int):
    """Like dealing from a shuffled deck: recent choices are out."""
    recent = set(used[-min(memory, len(options) - 1):])
    return rng.choice([option for option in options if option not in recent])


def draw_region(state) -> dict:
    """The seed the next new region will get."""
    lists, past = _lists(), list(state.regions.values())
    rng = random.Random(f"{state.world_seed}:{len(past)}")
    here = state.regions.get(state.place_region.get(state.location, ""), {})
    share = GRIM_GLOOMY_SHARE if _GRIM.search(state.player.tone or "") else GLOOMY_SHARE
    if here.get("mood") not in lists["moods_gloomy"] and rng.random() < share:
        moods = lists["moods_gloomy"]
    else:
        moods = lists["moods_bright"] + lists["moods_even"]
    habits = []
    for _ in range(2):
        used = [habit for region in past for habit in region["habits"]] + habits
        habits.append(_fresh(rng, lists["habits"], used, 30))
    return {
        "sounds": _fresh(rng, lists["sounds"], [r["sounds"] for r in past], 20),
        "mood": _fresh(rng, moods, [r["mood"] for r in past], 4),
        "livelihood": _fresh(rng, lists["livelihoods"], [r["livelihood"] for r in past], 20),
        "habits": habits,
    }


def enter_place(state, place: str, claimed: str | None) -> None:
    """Settle the region of the place about to be entered, before the player moves.

    Drawing before the move gives the same seed the prompt just offered.
    """
    if place in state.place_region:
        return  # Known places never change region.
    claimed = " ".join((claimed or "").split())
    name = next((known for known in state.regions
                 if normalize_alias(known) == normalize_alias(claimed)), claimed)
    if name and name not in state.regions:
        state.regions[name] = {**draw_region(state), "entered_turn": state.session_turn + 1}
    name = name or state.place_region.get(state.location, "")
    if name:
        state.place_region[place] = name


def _describe(seed: dict, arriving: bool) -> str:
    text = (f"Name syllables: {seed['sounds']}\nMood: {seed['mood']}. "
            f"Many people live by: {seed['livelihood']}.")
    return text + (f"\nLocal customs: {'; '.join(seed['habits'])}." if arriving else "")


def region_prompt(state, may_move: bool) -> str:
    """This turn's naming guidance: the region here, and one ready for the next."""
    name = state.place_region.get(state.location, "")
    blocks = []
    if name:
        seed = state.regions[name]
        blocks.append(f"REGION: {name}\n"
                      + _describe(seed, state.session_turn <= seed["entered_turn"]))
    if may_move:
        blocks.append("IF THIS TURN ENTERS A NEW REGION, set `region` to its name and use this "
                      "instead:\n" + _describe(draw_region(state), True))
    if not blocks:
        return ""
    return "\n".join(blocks) + (
        "\nMake each new name of a person or place by joining or bending those syllables, and "
        "start each one differently. They belong to no real language; do not echo a real culture. "
        "Keep every name already established. If the campaign is set in a real place, use that "
        "place's own names instead. Show mood and customs through what people do, and rarely."
    )
