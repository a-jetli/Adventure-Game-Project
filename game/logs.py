import os
import threading
from .engine import (
    EngineState, PlayerCharacter, WeaponData, ArmorData, ConsumableData, DEFAULT_SETTING,
    TrinketData, QuestData, StatusEffect, NPCRecord, Advancement,
    Capability, Condition, Front, Rumor,
)
from .memory import CampaignStore

FILE_LOCK = threading.RLock()


# ── data root (per-session isolation) ──────────────────────────────────────────
# Every save/export/diagnostic path derives from one root, defaulting to ./data.
# A future web demo can launch each browser session
# in its own process with a unique GAME_DATA_DIR (e.g. sessions/<uuid>/), so two
# visitors never collide and one can't read another's saves. `set_data_dir()` lets a
# host (or a test) repoint the whole tree at runtime; all module globals below are
# reassigned, and every function reads them live, so the switch is total.

def set_data_dir(root: str) -> None:
    """Point all save/log/book/stat paths at `root`. Reassigns the module globals so
    functions here (and `logs.X` references elsewhere) pick up the new location."""
    global DATA_DIR, LOGS_DIR, SAVES_DIR, DEBUG_FILE, STATS_FILE, EXPORTS_DIR, DIAGNOSTICS_DIR
    global CHARACTERS_DIR
    DATA_DIR = root
    EXPORTS_DIR = os.path.join(root, "exports")
    DIAGNOSTICS_DIR = LOGS_DIR = os.path.join(root, "diagnostics")
    CHARACTERS_DIR = os.path.join(EXPORTS_DIR, "characters")
    SAVES_DIR = os.path.join(root, "campaigns")
    DEBUG_FILE = os.path.join(DIAGNOSTICS_DIR, "debug_narrative.txt")
    STATS_FILE = os.path.join(DIAGNOSTICS_DIR, "session_stats.json")


# Resolve the root once at import from the environment (default ./data). For the web
# demo, set GAME_DATA_DIR per connection before launching the process.
set_data_dir(os.environ.get("GAME_DATA_DIR", "data"))

def init_logs():
    for directory in [DIAGNOSTICS_DIR, SAVES_DIR, CHARACTERS_DIR]:
        os.makedirs(directory, exist_ok=True)


def _slot_path(slot: str) -> str:
    return os.path.join(SAVES_DIR, _slugify(slot) + ".sqlite3")


def _state_to_dict(state: EngineState, _unused_recent_transcript: list[str] | None = None) -> dict:
    data = {
        "player": {
            "name": state.player.name,
            "background": state.player.background,
            "tone": state.player.tone,
            "setting": state.player.setting,
            "notes": state.player.notes,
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
                "ties": r.ties, "last_seen_turn": r.last_seen_turn,
            }
            for npc_id, r in state.npcs.items()
        },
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
        "session_turn": state.session_turn,
        "active_npc": state.active_npc,
        "npc_idle_turns": state.npc_idle_turns,
        "season_offset": state.season_offset,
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
        "logging_on": state.logging_on,
    }
    return data


def save_game(state: EngineState, recent_transcript: list[str], slot: str = "autosave"):
    os.makedirs(SAVES_DIR, exist_ok=True)
    with FILE_LOCK:
        store = CampaignStore(_slot_path(slot))
        store.save_state(
            _state_to_dict(state, []),
            player_name=state.player.name,
            current_turn=state.session_turn,
        )


def _resolve_slot_path(slot: str) -> str | None:
    """Path to a current-generation campaign database."""
    path = _slot_path(slot)
    return path if os.path.exists(path) else None


def list_saves() -> list[dict]:
    """Metadata for every current-generation campaign, newest first."""
    entries = []

    def _meta(slot: str, path: str):
        try:
            store = CampaignStore(path)
            meta = store.metadata()
            data = store.load_state()
        except Exception:
            return None
        if not meta or not data:
            return None
        return {
            "slot": slot,
            "name": meta["player_name"] or slot,
            "player": meta["player_name"] or "?",
            "location": data.get("location", "?"),
            "turn": meta["current_turn"],
            "saved_at": meta["updated_at"],
            "path": path,
        }

    with FILE_LOCK:
        if os.path.isdir(SAVES_DIR):
            for fn in sorted(os.listdir(SAVES_DIR)):
                if fn.endswith(".sqlite3"):
                    path = os.path.join(SAVES_DIR, fn)
                    m = _meta(fn[:-8], path)
                    if m:
                        entries.append(m)

    entries.sort(key=lambda e: e["saved_at"], reverse=True)
    return entries


def delete_save(slot: str) -> bool:
    with FILE_LOCK:
        path = _slot_path(slot)
        if os.path.exists(path):
            os.remove(path)
            for suffix in ("-wal", "-shm"):
                sidecar = path + suffix
                if os.path.exists(sidecar):
                    os.remove(sidecar)
            return True
        return False


def load_game(slot: str = "autosave") -> tuple[EngineState, list[str]] | None:
    with FILE_LOCK:
        path = _resolve_slot_path(slot)
        if path is None:
            return None
        store = CampaignStore(path)
        data = store.load_state()
        recent = [turn.prompt_text() for turn in store.recent_turns()]
    if data is None:
        return None
    state, _ = state_from_dict(data)
    return state, recent


def state_from_dict(data: dict) -> tuple[EngineState, list[str]]:
    """Rebuild engine state from the current campaign snapshot."""
    player = PlayerCharacter(
        name=data["player"]["name"],
        background=data["player"]["background"],
        tone=data["player"]["tone"],
        setting=data["player"].get("setting", ""),
        notes=data["player"].get("notes", ""),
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
    npcs = {
        npc_id: NPCRecord(
            id=r["id"], name=r["name"], role=r.get("role", ""),
            location=r.get("location"), disposition=r.get("disposition", 0),
            description=r.get("description", ""), voice=r.get("voice", ""),
            temperament=r.get("temperament", ""),
            ties=r.get("ties", []),
            last_seen_turn=r.get("last_seen_turn", 0),
        )
        for npc_id, r in data.get("npcs", {}).items()
    }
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
        session_turn=data["session_turn"],
        active_npc=active_npc,
        npc_idle_turns=data.get("npc_idle_turns", 0),
        # Old saves started at the year's start and simply sync the marker quietly.
        season_offset=data.get("season_offset", 0),
        fronts=[Front(**f) for f in data.get("fronts", [])],
        rumors=[Rumor(**r) for r in data.get("rumors", [])],
        # Pre-logging saves default off - same grace as coin/day.
        logging_on=data.get("logging_on", False),
    )

    return state, []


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


def format_character_sheet(state, known_facts=()) -> str:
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
    deeds.extend(f["text"] for f in known_facts[:10] if f["status"] == "active")
    lines += ["", "## Deeds & major events"]
    lines += [f"- {d}" for d in deeds] if deeds else ["- (no deeds recorded yet)"]

    lines += [
        "",
        "## Current campaign",
        f"- Setting: {p.setting or DEFAULT_SETTING}",
        f"- Day {state.day}, turn {state.session_turn}, at {state.location}",
    ]
    return "\n".join(lines)


def export_character(state, known_facts=()) -> str:
    """Write the character sheet to characters/<name>.md and return the path.
    Re-exporting the same character updates their sheet in place."""
    os.makedirs(CHARACTERS_DIR, exist_ok=True)
    path = os.path.join(CHARACTERS_DIR, _slugify(state.player.name or "wanderer") + ".md")
    with FILE_LOCK:
        with open(path, "w", encoding="utf-8") as f:
            f.write(format_character_sheet(state, known_facts) + "\n")
    return path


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
