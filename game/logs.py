import os
import json
import threading
from datetime import datetime
from .schema import LLMResponse
from .engine import (
    EngineState, PlayerCharacter, WeaponData, ArmorData, ConsumableData,
    TrinketData, QuestData, StatusEffect, NPCRecord, WorldFact, ArcSummary, Advancement,
    Capability, Condition, Front, Rumor, ThreadState,
)

FILE_LOCK = threading.RLock()


# ── data root (per-session isolation) ──────────────────────────────────────────
# Every save/log/book/stat path derives from a single root. It defaults to ./logs
# (unchanged for local desktop play), but the web demo launches each browser session
# in its own process with a unique GAME_DATA_DIR (e.g. sessions/<uuid>/), so two
# visitors never collide and one can't read another's saves. `set_data_dir()` lets a
# host (or a test) repoint the whole tree at runtime; all module globals below are
# reassigned, and every function reads them live, so the switch is total.

def set_data_dir(root: str) -> None:
    """Point all save/log/book/stat paths at `root`. Reassigns the module globals so
    functions here (and `logs.X` references elsewhere) pick up the new location."""
    global DATA_DIR, LOGS_DIR, REGIONS_DIR, NPCS_DIR, WORLD_FILE
    global SESSION_FILE, SAVE_FILE, SAVES_DIR, DEBUG_FILE, STATS_FILE
    global CHARACTERS_DIR
    DATA_DIR = LOGS_DIR = root
    REGIONS_DIR = os.path.join(root, "regions")
    NPCS_DIR = os.path.join(root, "npcs")
    CHARACTERS_DIR = os.path.join(root, "characters")  # exportable character sheets
    WORLD_FILE = os.path.join(root, "world.md")
    SESSION_FILE = os.path.join(root, "session.md")
    SAVE_FILE = os.path.join(root, "save.json")    # legacy single-slot path
    SAVES_DIR = os.path.join(root, "saves")         # one file per named slot
    DEBUG_FILE = os.path.join(root, "debug_narrative.txt")  # used by game/driver.py
    STATS_FILE = os.path.join(root, "session_stats.json")   # used by game/stats.py


# Resolve the root once at import from the environment (default ./logs). For the web
# demo, set GAME_DATA_DIR per connection before launching the process.
set_data_dir(os.environ.get("GAME_DATA_DIR", "logs"))

# Bundled, read-only starter sheets that ship WITH the game (source tree, not user
# data) — so they're found regardless of cwd or GAME_DATA_DIR and are NOT repointed
# by set_data_dir(). Kept separate from the user's export dir (CHARACTERS_DIR) so an
# export never collides with a starter and a starter can't be deleted.
TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "assets", "characters")


def init_logs():
    for directory in [LOGS_DIR, REGIONS_DIR, NPCS_DIR, SAVES_DIR, CHARACTERS_DIR]:
        os.makedirs(directory, exist_ok=True)


def write_world_seed(narrative: str, state: EngineState):
    with FILE_LOCK:
        with open(WORLD_FILE, "w", encoding="utf-8") as f:
            f.write("# World Log\n\n")
            f.write(f"**Player:** {state.player.name} | {state.player.background}\n")
            f.write(f"**Session started:** {datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n")
            f.write(f"## Opening\n\n{narrative}\n")


def write_region(location: str, narrative: str, state_snapshot: dict):
    filename = _slugify(location) + ".md"
    filepath = os.path.join(REGIONS_DIR, filename)
    session_turn = state_snapshot["session_turn"]
    time_label = state_snapshot["time_label"]
    with FILE_LOCK:
        if not os.path.exists(filepath):
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(f"# {location}\n\n")
                f.write(f"**First visited:** Turn {session_turn} | {time_label}\n\n")
                f.write(f"## Discovery\n\n{narrative}\n")
        else:
            with open(filepath, "a", encoding="utf-8") as f:
                f.write(f"\n## Turn {session_turn} | {time_label}\n\n{narrative}\n")


def update_region_gist(location: str, gist: str):
    """Maintain a one-line `**Gist:**` description near the top of a region's
    log file, rewritten in place when it changes. Skips if the region file
    doesn't exist yet (the in-memory state still carries the gist for tooltips)."""
    if not gist:
        return
    filepath = os.path.join(REGIONS_DIR, _slugify(location) + ".md")
    line = f"**Gist:** {gist.strip()}"
    with FILE_LOCK:
        if not os.path.exists(filepath):
            return
        lines = open(filepath, "r", encoding="utf-8").read().splitlines()
        for i, l in enumerate(lines):
            if l.startswith("**Gist:**"):
                if lines[i] == line:
                    return  # unchanged
                lines[i] = line
                break
        else:
            title_idx = next((i for i, l in enumerate(lines) if l.startswith("# ")), 0)
            lines.insert(title_idx + 1, line)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def write_npc(npc_id: str, name: str, narrative: str, state_snapshot: dict):
    filename = _slugify(npc_id) + ".md"
    filepath = os.path.join(NPCS_DIR, filename)
    session_turn = state_snapshot["session_turn"]
    location = state_snapshot["location"]
    with FILE_LOCK:
        if not os.path.exists(filepath):
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(f"# {name} ({npc_id})\n\n")
                f.write(f"**First encountered:** Turn {session_turn} | {location}\n\n")
                f.write(f"## First Encounter\n\n{narrative}\n")
        else:
            with open(filepath, "a", encoding="utf-8") as f:
                f.write(f"\n## Turn {session_turn} | {location}\n\n{narrative}\n")


def append_world_facts(facts, state_snapshot: dict):
    """Append newly recorded world facts to a human-readable section of the
    world log. facts is the list of WorldFactItem from the response."""
    if not facts:
        return
    session_turn = state_snapshot["session_turn"]
    with FILE_LOCK:
        with open(WORLD_FILE, "a", encoding="utf-8") as f:
            for wf in facts:
                scope = wf.location or "world"
                f.write(f"- [{scope}] {wf.text} (turn {session_turn})\n")


def save_session(hot_context: list[str], state: EngineState):
    with FILE_LOCK:
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            f.write("# Session Log\n\n")
            f.write("## Engine State\n\n")
            f.write(f"```\n{state.to_prompt_string()}\n```\n\n")
            f.write("## Context\n\n")
            for line in hot_context:
                f.write(f"{line}\n\n")


def process_response(response: LLMResponse, state_snapshot: dict):
    changes = response.state_changes

    if changes.location and (changes.location_is_new or changes.new_log_needed):
        write_region(changes.location, response.narrative, state_snapshot)

    # An NPC's prose log gets this turn's narrative only when the turn actually
    # SAID something about them (a note, a standing shift, an anchor set, a tie)
    # - not for merely standing in the scene. Presence-only appends used to copy
    # the same paragraph into every bystander's file every turn; the meaningful
    # visits plus the first encounter are what retrieval wants back anyway.
    for upd in changes.npcs:
        meaningful = (upd.note or upd.description or upd.voice or upd.temperament
                      or upd.disposition_delta or upd.tie_to or upd.name)
        if upd.present and meaningful:
            write_npc(upd.id, upd.name or upd.id, response.narrative, state_snapshot)

    append_world_facts(changes.world_facts_add, state_snapshot)

    if changes.location_summary:
        loc = changes.location or state_snapshot.get("location")
        if loc and loc != "unknown":
            update_region_gist(loc, changes.location_summary)
    # (There used to be a per-turn "events" file written here for stationary
    # new_log_needed turns. Nothing ever read those files back - retrieval works
    # from region/NPC logs and in-state facts - so the whole surface was cut
    # 2026-07-16 rather than left as write-only disk noise.)


def load_region(location: str) -> str | None:
    filename = _slugify(location) + ".md"
    filepath = os.path.join(REGIONS_DIR, filename)
    with FILE_LOCK:
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                return f.read()
    return None


def load_npc(npc_id: str) -> str | None:
    filename = _slugify(npc_id) + ".md"
    filepath = os.path.join(NPCS_DIR, filename)
    with FILE_LOCK:
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                return f.read()
    return None


def _slot_path(slot: str) -> str:
    return os.path.join(SAVES_DIR, _slugify(slot) + ".json")


def _state_to_dict(state: EngineState, hot_context: list[str]) -> dict:
    data = {
        "player": {
            "name": state.player.name,
            "background": state.player.background,
            "tone": state.player.tone,
            "setting": state.player.setting,
        },
        "location": state.location,
        "time_of_day": state.time_of_day,
        "day": state.day,
        "weather": state.weather,
        "coin": state.coin,
        "hp": state.hp,
        "max_hp": state.max_hp,
        "weapons": [
            {"name": w.name, "damage_range": w.damage_range, "description": w.description}
            for w in state.weapons
        ],
        "armor": [
            {"name": a.name, "armor_value": a.armor_value, "description": a.description}
            for a in state.armor
        ],
        "consumables": [
            {"name": c.name, "effect": c.effect, "description": c.description}
            for c in state.consumables
        ],
        "trinkets": [
            {"name": t.name, "description": t.description, "text": t.text}
            for t in state.trinkets
        ],
        "quests": [
            {"id": q.id, "title": q.title, "description": q.description,
             "status": q.status, "stages": q.stages}
            for q in state.quests
        ],
        "effects": [
            {"kind": b.kind, "amount": b.amount, "rounds_left": b.rounds_left,
             "label": b.label}
            for b in state.effects
        ],
        "equipped_weapon": {
            "name": state.equipped_weapon.name,
            "damage_range": state.equipped_weapon.damage_range,
            "description": state.equipped_weapon.description
        },
        "equipped_armor": {
            "name": state.equipped_armor.name,
            "armor_value": state.equipped_armor.armor_value,
            "description": state.equipped_armor.description
        },
        "visited_locations": state.visited_locations,
        "npcs": {
            npc_id: {
                "id": r.id, "name": r.name, "role": r.role, "location": r.location,
                "disposition": r.disposition, "description": r.description,
                "voice": r.voice, "temperament": r.temperament,
                "facts": r.facts, "ties": r.ties, "last_seen_turn": r.last_seen_turn,
            }
            for npc_id, r in state.npcs.items()
        },
        "world_facts": [
            {"text": f.text, "location": f.location, "turn": f.turn}
            for f in state.world_facts
        ],
        "location_types": state.location_types,
        "location_graph": state.location_graph,
        "location_descriptions": state.location_descriptions,
        "advancements": [
            {"kind": a.kind, "name": a.name, "description": a.description,
             "earned_turn": a.earned_turn, "earned_day": a.earned_day}
            for a in state.advancements
        ],
        "pending_advancement": state.pending_advancement,
        "pending_advancement_turn": state.pending_advancement_turn,
        "advance_marker_quests": state.advance_marker_quests,
        "advance_marker_day": state.advance_marker_day,
        "capabilities": [
            {"name": c.name, "level": c.level, "description": c.description,
             "drains": c.drains, "charges": c.charges, "max_charges": c.max_charges,
             "earned_turn": c.earned_turn, "earned_day": c.earned_day,
             "last_raised_turn": c.last_raised_turn}
            for c in state.capabilities
        ],
        "charge_marker_day": state.charge_marker_day,
        "conditions": [
            {"name": c.name, "description": c.description,
             "single_use": c.single_use, "saps": c.saps,
             "earned_turn": c.earned_turn, "earned_day": c.earned_day}
            for c in state.conditions
        ],
        "synopsis": state.synopsis,
        "arcs": [
            {"title": a.title, "text": a.text, "turn_start": a.turn_start,
             "turn_end": a.turn_end, "day_start": a.day_start, "day_end": a.day_end}
            for a in state.arcs
        ],
        "arc_started_turn": state.arc_started_turn,
        "arc_started_day": state.arc_started_day,
        "journal": state.journal,
        "last_chronicle_turn": state.last_chronicle_turn,
        "last_world_tick_turn": state.last_world_tick_turn,
        "session_turn": state.session_turn,
        "active_npc": state.active_npc,
        "npc_idle_turns": state.npc_idle_turns,
        "threads": [
            {"procedure_id": t.procedure_id, "done_stages": t.done_stages,
             "opened_turn": t.opened_turn, "last_advanced_turn": t.last_advanced_turn,
             "last_engaged_turn": t.last_engaged_turn}
            for t in state.threads
        ],
        "table_history": state.table_history,
        "turns_in_location": state.turns_in_location,
        "turns_since_new_location": state.turns_since_new_location,
        "turns_since_new_npc": state.turns_since_new_npc,
        "turns_since_quest_activity": state.turns_since_quest_activity,
        "smooth_turns": state.smooth_turns,
        "location_last_seen": state.location_last_seen,
        "seed_streaks": state.seed_streaks,
        "season_offset": state.season_offset,
        "last_season_seen": state.last_season_seen,
        "last_flavor_turn": state.last_flavor_turn,
        "fronts": [
            {"id": f.id, "title": f.title, "agenda": f.agenda, "clock": f.clock,
             "signs": f.signs, "created_turn": f.created_turn,
             "last_advanced_turn": f.last_advanced_turn, "resolved": f.resolved}
            for f in state.fronts
        ],
        "rumors": [
            {"id": r.id, "text": r.text, "source": r.source, "heard_turn": r.heard_turn,
             "status": r.status, "note": r.note}
            for r in state.rumors
        ],
        "last_consolidation_turn": state.last_consolidation_turn,
        "hot_context": hot_context
    }
    return data


def save_game(state: EngineState, hot_context: list[str], slot: str = "autosave"):
    os.makedirs(SAVES_DIR, exist_ok=True)
    data = _state_to_dict(state, hot_context)
    data["slot_name"] = slot
    data["saved_at"] = datetime.now().isoformat()
    with FILE_LOCK:
        with open(_slot_path(slot), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)


def _resolve_slot_path(slot: str) -> str | None:
    """Path to a slot's file, falling back to the legacy single save for the
    default slots so old saves keep loading."""
    path = _slot_path(slot)
    if os.path.exists(path):
        return path
    if slot in ("autosave", "save") and os.path.exists(SAVE_FILE):
        return SAVE_FILE
    return None


def list_saves() -> list[dict]:
    """Metadata for every save slot, newest first. Includes a legacy
    logs/save.json as the 'save' slot if present."""
    entries = []
    seen_paths = set()

    def _meta(slot: str, path: str):
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            return None
        return {
            "slot": slot,
            "name": d.get("slot_name") or d.get("player", {}).get("name", slot),
            "player": d.get("player", {}).get("name", "?"),
            "location": d.get("location", "?"),
            "turn": d.get("session_turn", 0),
            "saved_at": d.get("saved_at", ""),
            "path": path,
        }

    with FILE_LOCK:
        if os.path.isdir(SAVES_DIR):
            for fn in sorted(os.listdir(SAVES_DIR)):
                if fn.endswith(".json"):
                    path = os.path.join(SAVES_DIR, fn)
                    m = _meta(fn[:-5], path)
                    if m:
                        entries.append(m)
                        seen_paths.add(os.path.abspath(path))
        if os.path.exists(SAVE_FILE) and os.path.abspath(SAVE_FILE) not in seen_paths:
            m = _meta("save", SAVE_FILE)
            if m:
                entries.append(m)

    entries.sort(key=lambda e: e["saved_at"], reverse=True)
    return entries


def delete_save(slot: str) -> bool:
    with FILE_LOCK:
        path = _slot_path(slot)
        if os.path.exists(path):
            os.remove(path)
            return True
        # legacy
        if slot in ("autosave", "save") and os.path.exists(SAVE_FILE):
            os.remove(SAVE_FILE)
            return True
        return False


def load_game(slot: str = "autosave") -> tuple[EngineState, list[str]] | None:
    with FILE_LOCK:
        path = _resolve_slot_path(slot)
        if path is None:
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    return state_from_dict(data)


def state_from_dict(data: dict) -> tuple[EngineState, list[str]]:
    """Rebuild (state, hot_context) from a save dict — the inverse of
    `_state_to_dict`. Shared by load_game and the in-memory /undo snapshot."""
    player = PlayerCharacter(
        name=data["player"]["name"],
        background=data["player"]["background"],
        tone=data["player"]["tone"],
        setting=data["player"].get("setting", ""),  # old saves predate settings
    )

    weapons = [
        WeaponData(name=w["name"], damage_range=w["damage_range"], description=w.get("description", ""))
        for w in data.get("weapons", [])
    ]
    armor = [
        ArmorData(name=a["name"], armor_value=a["armor_value"], description=a.get("description", ""))
        for a in data.get("armor", [])
    ]
    consumables = [
        ConsumableData(name=c["name"], effect=c["effect"], description=c.get("description", ""))
        for c in data.get("consumables", [])
    ]
    trinkets = [
        TrinketData(name=t["name"], description=t.get("description", ""),
                    text=t.get("text", ""))
        for t in data.get("trinkets", [])
    ]
    quests = [
        QuestData(id=q["id"], title=q["title"], description=q["description"],
                  status=q.get("status", "active"), stages=q.get("stages", []))
        for q in data.get("quests", [])
    ]
    effects = [
        StatusEffect(kind=b["kind"], amount=b["amount"], rounds_left=b["rounds_left"],
                     label=b.get("label", ""))
        # Saves before status effects stored these under "buffs".
        for b in data.get("effects", data.get("buffs", []))
    ]

    active_npc = data.get("active_npc")
    if "npcs" in data:
        npcs = {
            npc_id: NPCRecord(
                id=r["id"], name=r["name"], role=r.get("role", ""),
                location=r.get("location"), disposition=r.get("disposition", 0),
                description=r.get("description", ""), voice=r.get("voice", ""),
                temperament=r.get("temperament", ""),
                facts=r.get("facts", []), ties=r.get("ties", []),
                last_seen_turn=r.get("last_seen_turn", 0),
            )
            for npc_id, r in data["npcs"].items()
        }
    else:
        # For older saves: convert the old simple {name: how-they-feel} map into
        # full NPC records, each keyed by an id made from the name.
        npcs = {}
        for name, disp in data.get("npc_relationships", {}).items():
            npc_id = _slugify(name)
            npcs[npc_id] = NPCRecord(id=npc_id, name=name, disposition=disp)
        if active_npc:
            active_npc = _slugify(active_npc)

    world_facts = [
        WorldFact(text=f["text"], location=f.get("location"), turn=f.get("turn", 0))
        for f in data.get("world_facts", [])
    ]
    location_types = data.get("location_types", {})
    location_graph = data.get("location_graph", {})
    location_descriptions = data.get("location_descriptions", {})

    eq_w = data.get("equipped_weapon", {"name": "fists", "damage_range": 4, "description": ""})
    eq_a = data.get("equipped_armor", {"name": "none", "armor_value": 0, "description": ""})

    state = EngineState(
        player=player,
        location=data["location"],
        time_of_day=data["time_of_day"],
        day=data.get("day", 1),            # old saves predate the calendar
        weather=data.get("weather", ""),
        # None = "not tracked yet": a pre-money save resumes with the purse
        # unestablished so the model can set a fitting amount once, in-fiction,
        # instead of treating a narratively wealthy character as broke.
        coin=data.get("coin"),
        hp=data["hp"],
        max_hp=data["max_hp"],
        weapons=weapons,
        armor=armor,
        consumables=consumables,
        trinkets=trinkets,
        equipped_weapon=WeaponData(name=eq_w["name"], damage_range=eq_w["damage_range"], description=eq_w.get("description", "")),
        equipped_armor=ArmorData(name=eq_a["name"], armor_value=eq_a["armor_value"], description=eq_a.get("description", "")),
        quests=quests,
        effects=effects,
        visited_locations=data["visited_locations"],
        npcs=npcs,
        world_facts=world_facts,
        location_types=location_types,
        location_graph=location_graph,
        location_descriptions=location_descriptions,
        # Pre-progression saves simply have nothing earned yet — same grace as coin/day.
        advancements=[Advancement(**a) for a in data.get("advancements", [])],
        pending_advancement=data.get("pending_advancement"),
        pending_advancement_turn=data.get("pending_advancement_turn", 0),
        advance_marker_quests=data.get("advance_marker_quests", 0),
        advance_marker_day=data.get("advance_marker_day", 1),
        # Pre-capability saves have nothing established yet: same grace as coin/day.
        capabilities=[Capability(**c) for c in data.get("capabilities", [])],
        charge_marker_day=data.get("charge_marker_day", 1),
        # Pre-condition saves simply have nothing riding on them - same grace.
        conditions=[Condition(**c) for c in data.get("conditions", [])],
        synopsis=data.get("synopsis", ""),
        # Pre-arc saves simply have no sealed chapters yet — same grace as coin/day.
        arcs=[ArcSummary(**a) for a in data.get("arcs", [])],
        arc_started_turn=data.get("arc_started_turn", 0),
        arc_started_day=data.get("arc_started_day", 1),
        journal=data.get("journal", []),
        last_chronicle_turn=data.get("last_chronicle_turn", 0),
        last_world_tick_turn=data.get("last_world_tick_turn", 0),
        session_turn=data["session_turn"],
        active_npc=active_npc,
        npc_idle_turns=data.get("npc_idle_turns", 0),
        # The Director's state. Pre-Director saves simply have no threads running
        # and fresh counters — same grace as coin/day. (turns_in_location predates
        # this list but was never persisted before; 0 is the old behaviour.)
        threads=[ThreadState(
            procedure_id=t["procedure_id"], done_stages=t.get("done_stages", []),
            opened_turn=t.get("opened_turn", 0),
            last_advanced_turn=t.get("last_advanced_turn", 0),
            last_engaged_turn=t.get("last_engaged_turn", 0),
        ) for t in data.get("threads", [])],
        table_history=data.get("table_history", {}),
        turns_in_location=data.get("turns_in_location", 0),
        turns_since_new_location=data.get("turns_since_new_location", 0),
        turns_since_new_npc=data.get("turns_since_new_npc", 0),
        turns_since_quest_activity=data.get("turns_since_quest_activity", 0),
        smooth_turns=data.get("smooth_turns", 0),
        location_last_seen=data.get("location_last_seen", {}),
        seed_streaks=data.get("seed_streaks", {}),
        # Old saves started at the year's start and simply sync the marker quietly.
        season_offset=data.get("season_offset", 0),
        last_season_seen=data.get("last_season_seen", -1),
        last_flavor_turn=data.get("last_flavor_turn", 0),
        fronts=[Front(**f) for f in data.get("fronts", [])],
        rumors=[Rumor(**r) for r in data.get("rumors", [])],
        last_consolidation_turn=data.get("last_consolidation_turn", 0),
    )

    hot_context = data["hot_context"]
    return state, hot_context


def _slugify(text: str) -> str:
    slug = text.lower().strip().replace(" ", "_").replace("/", "_").replace("-", "_")
    # Windows forbids these in filenames (macOS/Linux merely tolerate them) — a
    # location called `St. Anne's Cross: The Shallows` must still write a log.
    for ch in '<>:"\\|?*':
        slug = slug.replace(ch, "_")
    return slug


# ── character sheets (portable between campaigns) ──────────────────────────────
# A character sheet is ONE hand-editable markdown file: who the character is, what
# they carry, and what they've done. `export_character` writes it from live state;
# `parse_character_sheet` reads one back (tolerant — players can write their own
# from scratch, and any missing part just falls to defaults). Only the CHARACTER
# travels: identity, vitality, purse, gear, deeds. The world they played in stays
# behind — a new campaign starts clean (deeds ride along as backstory text).

import re as _re


def format_character_sheet(state) -> str:
    """Render the character sheet markdown from live state."""
    p = state.player

    def gear_line(kind, name, stat, desc, equipped=False):
        tail = " — equipped" if equipped else ""
        if desc:
            tail += f" — {desc}"
        return f"- {kind}: {name} {stat}{tail}"

    lines = [
        f"# {p.name or 'Wanderer'}",
        "",
        f"**Background:** {p.background}",
        f"**Voice:** {p.tone}",
        f"**Vitality:** {state.max_hp} HP",
        f"**Purse:** {state.coin if state.coin is not None else '—'}",
        "",
        "## Gear",
    ]
    for w in state.weapons:
        lines.append(gear_line("Weapon", w.name, f"(1-{w.damage_range} dmg)",
                               w.description, w is state.equipped_weapon))
    for a in state.armor:
        lines.append(gear_line("Armor", a.name, f"({a.armor_value} armor)",
                               a.description, a is state.equipped_armor))
    for c in state.consumables:
        lines.append(gear_line("Consumable", c.name, f"[{c.effect}]", c.description))
    for t in state.trinkets:
        lines.append(f"- Trinket: {t.name}" + (f" — {t.description}" if t.description else ""))
    if lines[-1] == "## Gear":
        lines.append("- (empty-handed)")

    for kind, heading in (("skill", "Skills"), ("reputation", "Reputation"),
                          ("mark", "Marks")):
        got = [a for a in state.advancements if a.kind == kind]
        if got:
            lines += ["", f"## {heading}"]
            lines += [f"- {a.name}" + (f" — {a.description}" if a.description else "")
                      for a in got]

    # What they learned to DO travels too. Charges deliberately don't: they're a
    # today's-reserve number the engine refills, not part of who the character is.
    if state.capabilities:
        lines += ["", "## Capabilities"]
        for c in state.capabilities:
            tag = f" (level {c.level}{', drains' if c.drains else ''})"
            lines.append(f"- {c.name}{tag}"
                         + (f" — {c.description}" if c.description else ""))

    deeds = []
    for q in state.quests:
        if q.status in ("completed", "failed"):
            deeds.append(f"{q.status.capitalize()}: {q.title} — {q.description}")
    for f in state.world_facts[-10:]:
        deeds.append(f.text + (f" ({f.location})" if f.location else ""))
    lines += ["", "## Deeds & major events"]
    lines += [f"- {d}" for d in deeds] if deeds else ["- (no deeds recorded yet)"]

    lines += [
        "",
        "## Last campaign",
        f"- Setting: {p.setting or 'grounded low fantasy'}",
        f"- Ended: day {state.day}, turn {state.session_turn}, at {state.location}",
        "",
        "*(Edit freely — import this sheet from New game → Import a character.)*",
    ]
    return "\n".join(lines)


def export_character(state) -> str:
    """Write the character sheet to characters/<name>.md and return the path.
    Re-exporting the same character updates their sheet in place."""
    os.makedirs(CHARACTERS_DIR, exist_ok=True)
    path = os.path.join(CHARACTERS_DIR, _slugify(state.player.name or "wanderer") + ".md")
    with FILE_LOCK:
        with open(path, "w", encoding="utf-8") as f:
            f.write(format_character_sheet(state) + "\n")
    return path


def _read_sheet_names(directory: str, skip_underscore: bool = False) -> list[dict]:
    """[{name, path}] for every .md sheet in `directory`, alphabetical. Name comes
    from the sheet's own `# ` heading so a hand-renamed file still reads right.
    `skip_underscore` drops `_`-prefixed files (author references, not entries)."""
    out = []
    if not os.path.isdir(directory):
        return out
    for fn in sorted(os.listdir(directory)):
        if not fn.endswith(".md") or (skip_underscore and fn.startswith("_")):
            continue
        path = os.path.join(directory, fn)
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        m = _re.search(r"^# +(.+?)\s*$", text, _re.MULTILINE)
        if m:
            out.append({"name": m.group(1), "path": path})
    return out


def list_characters() -> list[dict]:
    """Importable sheets the player exported earlier (the user data dir)."""
    return _read_sheet_names(CHARACTERS_DIR)


def list_templates() -> list[dict]:
    """Bundled starter sheets shipped with the game (read-only). `_`-prefixed
    files (e.g. _TEMPLATE.md) are skipped — they're hand-author references."""
    return _read_sheet_names(TEMPLATES_DIR, skip_underscore=True)


def load_sheet_source(source: str) -> dict | None:
    """Resolve an import source into a parsed sheet dict. `source` is either a path
    to a `.md` file OR the pasted contents of a sheet. Returns None if it can't be
    read or parsed (only the `# Name` heading is required). Used by the new-game
    import flow to validate a file path or a paste in one call."""
    source = (source or "").strip()
    if not source:
        return None
    # A short single-line source that names a readable file → read it; anything
    # multi-line (or long) is treated as the pasted sheet itself.
    if "\n" not in source and len(source) < 512:
        candidate = os.path.expanduser(source)
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    source = f.read()
            except OSError:
                return None
    return parse_character_sheet(source)


def parse_character_sheet(text: str) -> dict | None:
    """Parse a sheet back into a plain dict for `EngineState.apply_character_sheet`
    and character creation. Tolerant of hand-written sheets: only the `# Name`
    heading is required; unknown lines are ignored, missing parts default."""
    m = _re.search(r"^# +(.+?)\s*$", text, _re.MULTILINE)
    if not m:
        return None
    sheet: dict = {"name": m.group(1), "background": "", "tone": "", "max_hp": 0,
                   "coin": None, "weapons": [], "armor": [], "consumables": [],
                   "trinkets": [], "deeds": [], "advancements": [], "capabilities": [],
                   "equipped_weapon": None, "equipped_armor": None}
    # "## Skills" / "## Reputation" / "## Marks" → earned things that travel.
    _ADV_SECTIONS = {"skills": "skill", "reputation": "reputation", "marks": "mark"}

    def tail_parts(tail):
        """'— equipped — a stoppered vial' → (equipped?, description)."""
        parts = [p.strip() for p in _re.split(r"\s+—\s+|\s+--\s+", " " + tail) if p.strip()]
        equipped = any(p.lower() == "equipped" for p in parts)
        desc = "; ".join(p for p in parts if p.lower() != "equipped")
        return equipped, desc

    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            section = line[3:].strip().lower()
            continue
        kv = _re.match(r"^\*\*([A-Za-z /]+):\*\*\s*(.*)$", line)
        if kv:
            key, val = kv.group(1).strip().lower(), kv.group(2).strip()
            if key == "background":
                sheet["background"] = val
            elif key in ("voice", "tone", "voice / tone"):
                sheet["tone"] = val
            elif key == "vitality":
                n = _re.search(r"\d+", val)
                sheet["max_hp"] = int(n.group()) if n else 0
            elif key == "purse":
                n = _re.search(r"\d+", val)
                sheet["coin"] = int(n.group()) if n else None
            continue
        if not line.startswith("- "):
            continue
        item = line[2:]
        w = _re.match(r"(?i)^weapons?:\s*(.+?)\s*\(1-(\d+)\s*dmg\)(.*)$", item)
        if w:
            equipped, desc = tail_parts(w.group(3))
            sheet["weapons"].append({"name": w.group(1), "damage_range": int(w.group(2)),
                                     "description": desc})
            if equipped:
                sheet["equipped_weapon"] = w.group(1)
            continue
        a = _re.match(r"(?i)^armou?r:\s*(.+?)\s*\((\d+)\s*armor\)(.*)$", item)
        if a:
            equipped, desc = tail_parts(a.group(3))
            sheet["armor"].append({"name": a.group(1), "armor_value": int(a.group(2)),
                                   "description": desc})
            if equipped:
                sheet["equipped_armor"] = a.group(1)
            continue
        c = _re.match(r"(?i)^consumables?:\s*(.+?)\s*\[([^\]]*)\](.*)$", item)
        if c:
            _, desc = tail_parts(c.group(3))
            sheet["consumables"].append({"name": c.group(1), "effect": c.group(2).strip(),
                                         "description": desc})
            continue
        t = _re.match(r"(?i)^trinkets?:\s*(.+?)(?:\s+—\s+(.*))?$", item)
        if t:
            sheet["trinkets"].append({"name": t.group(1).strip(),
                                      "description": (t.group(2) or "").strip()})
            continue
        if section in _ADV_SECTIONS:
            name, _, desc = item.partition(" — ")
            if name.strip():
                sheet["advancements"].append({"kind": _ADV_SECTIONS[section],
                                              "name": name.strip(),
                                              "description": desc.strip()})
            continue
        if section.startswith("capabilit"):
            # "- Ice-breaking (level 2, drains) — cut her teeth on Ndaki's rig"
            # Hand-written sheets can write just "- Ice-breaking": level defaults to 1,
            # no pool, no description.
            head, _, desc = item.partition(" — ")
            c = _re.match(r"(?i)^(.*?)\s*(?:\(\s*level\s*(\d+)\s*(,\s*drains)?\s*\))?\s*$",
                          head.strip())
            name = (c.group(1) if c else head).strip()
            if name:
                sheet["capabilities"].append({
                    "name": name,
                    "level": max(1, int(c.group(2))) if (c and c.group(2)) else 1,
                    "drains": bool(c and c.group(3)),
                    "description": desc.strip(),
                })
            continue
        if section.startswith("deeds") and "(no deeds" not in item:
            sheet["deeds"].append(item)
    return sheet
