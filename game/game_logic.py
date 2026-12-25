import os
import time
import re
import json
from .schema import (
    ActionAdjudication, LLMResponse,
)
from .engine import EngineState, NPCRecord, DEFAULT_SETTING, DEFAULT_TONE
from .stats import CallRecord, usage_counts, usage_reasoning_tokens
from .config import MODEL_NARRATIVE, reasoning_kwargs
from . import config, packet
from .regions import region_prompt
from .api_errors import error_details


# Active writing guidance is the system prompt and per-beat playbook. Blueprints,
# procedures, tables, and pacing files are retained references, not prompt inputs.
# Paths are relative to the project root.
PROMPTS_DIR = "prompts"
SYSTEM_PROMPT_PATH = os.path.join(PROMPTS_DIR, "system_prompt.md")
PLAYBOOK_PATH = os.path.join(PROMPTS_DIR, "playbook.md")
_RESPONSE_SCHEMA_TEXT = json.dumps(
    LLMResponse.model_json_schema(), ensure_ascii=False, separators=(",", ":")
)

# Sent on the first turn to generate the opening scene. Lean on purpose: the
# craft guidance now rides in the injected "opening" beat guidance, so this
# just kicks it off and points at the structural fields to set.
SEED_INSTRUCTION = (
    "Begin the game in the saved campaign setting, tone, and starting situation. "
    "Write the opening scene using the beat guidance. Set "
    "location, location_is_new, location_type, and location_summary, and give the "
    "player any starting gear (inventory) and coin (coin_delta) their background "
    "reasonably implies."
)


def load_system_prompt() -> str:
    with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as f:
        return f.read()


def campaign_system_prompt(rules: str, player) -> str:
    """Attach saved preferences to every narrator call, including the lookup pass."""
    preferences = {
        "setting": player.setting.strip() or DEFAULT_SETTING,
        "tone": player.tone.strip() or DEFAULT_TONE,
        "additional_notes": player.notes.strip(),
    }
    return rules + "\n\nCAMPAIGN PREFERENCES\n" + json.dumps(
        preferences, ensure_ascii=False
    )


def load_situation(situation: str) -> str | None:
    """Return the writing note for a beat from playbook.md (a set of `## <id>`
    sections). Read live each call so the file can be edited mid-play."""
    if not situation or not os.path.exists(PLAYBOOK_PATH):
        return None
    target = situation.strip().lower()
    body, capturing = [], False
    with open(PLAYBOOK_PATH, "r", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("## "):
                if capturing:
                    break
                capturing = line[3:].strip().lower() == target
                continue
            if capturing:
                body.append(line.rstrip("\n"))
    return "\n".join(body).strip() or None


# Whole-word cues for classifying the player's beat, checked in priority order.
# The engine guesses the situation so the matching note can be injected before the
# call; the model still adapts if the guess is off. Matched on word boundaries so
# "move" doesn't fire on "remove" or "up" on "pick up".
_BEAT_CUES = [
    ("orientation", ("where am i", "where are we", "which way", "which ways",
                     "exits", "ways out", "how do i get there", "where can i go",
                     "where do i go")),
    ("survey", ("look around", "looks around", "look about", "what do i see",
                "what can i see", "describe", "surroundings", "survey",
                "long look", "slow look", "good look", "take it all in",
                "take in the", "look the place over", "get my bearings",
                "what is here", "whats here", "what's here")),
    # Undirected discovery — the player offers time and curiosity with no target.
    # Its own beat (not survey/movement): the DM drives and must land a real find.
    # Multi-word "wander around/about/off" fires here; a directed "wander north"
    # still falls through to movement's bare "wander" cue below.
    # ("exploring" spelled out: the shared inflection pattern can't drop the -e.)
    ("explore", ("explore", "exploring", "poke around", "poke about", "nose around",
                 "nose about", "scout", "roam", "wander around", "wander about",
                 "wander off", "stretch my legs", "see the sights",
                 "get a feel for", "see what's around", "see whats around",
                 "see what's about", "see whats about", "see what this place",
                 "see what i can find", "look for anything interesting")),
    # Reaching into memory - answered from the record, never with invented lore.
    ("recall", ("do i know", "what do i know", "what do we know", "do i remember",
                "what do i remember", "try to remember", "have i heard",
                "have i seen", "have i ever", "rack my brain", "think back",
                "recall")),
    # Stopping to think - options laid out, the world held still.
    ("plan", ("make a plan", "think through", "think it through", "think it over",
              "think about my", "weigh my options", "what are my options",
              "consider my options", "size up my options", "plan my", "plan our",
              "plan the", "talk it through", "mull it over", "strategize")),
    ("trade", ("buy", "sell", "purchase", "haggle", "barter", "how much",
               "trade for", "what will you give", "browse the wares", "for sale")),
    ("stealth", ("sneak", "hide", "steal", "pickpocket", "pick the lock", "lockpick",
                 "slip past", "creep", "stay hidden", "tiptoe", "snatch", "swipe",
                 "tail", "keep to the shadows", "in the shadows", "unseen",
                 "without being seen", "out of sight", "slink")),
    ("search", ("search", "examine", "inspect", "investigate", "look at", "look in",
                "look inside", "loot", "rummage", "read", "study", "check")),
    ("dialogue", ("talk", "speak", "ask", "tell", "say", "says", "greet", "shout",
                  "whisper", "answer", "reply", "call out")),
    ("rest", ("rest", "sleep", "camp", "make camp", "nap", "bed down", "take watch",
              "wait", "pass the time", "doze")),
    ("action", ("attack", "fight", "hit", "swing", "strike", "stab", "slash",
                "shoot", "fire", "kill", "punch", "kick", "charge", "lunge", "shove",
                "tackle", "throw", "hurl", "sling", "lob", "chase", "flee",
                "dodge", "parry", "ambush", "block", "confront", "square up", "rush")),
    ("travel", ("journey", "set out", "set off", "travel to", "ride to",
                "make my way to", "march to", "head for")),
    ("movement", ("go", "walk", "head", "travel", "enter", "leave", "climb",
                  "cross", "follow", "approach", "north", "south", "east", "west",
                  "upstairs", "downstairs", "toward", "return", "make for",
                  "make my way", "head out", "head over", "press on", "move to",
                  "move toward", "step out", "step into", "wander")),
]


# Precompiled once: matching runs every turn, so don't rebuild ~150 regexes each call.
_BEAT_MATCHERS = [
    (situation, [re.compile(rf"\b{re.escape(c)}\b" if " " in c
                           else rf"\b{re.escape(c)}(?:s|es|ed|ing|d)?\b") for c in cues])
    for situation, cues in _BEAT_CUES
]


def classify_situation(player_input: str, state: EngineState, is_opening: bool = False) -> str:
    """Pick a writing beat from the player's input."""
    if is_opening:
        return "opening"
    text = player_input.lower().strip()
    # "go in search of X" / "in search of X" is travel intent, not searching the
    # room — neutralize the idiom so the bare "search" cue can't hijack the turn
    # into a "lead with the find" beat when the player is actually leaving.
    text = text.replace("in search of", "toward")
    # A "hide" or "tail" behind an article/possessive is the NOUN (an animal skin,
    # a creature's tail) — neutralize it so it can't fire the stealth verb cue, the
    # way "pocket the hide" was misread as sneaking.
    text = re.sub(r"\b(the|a|an|my|your|his|her|its|their) (hide|tail)\b", r"\1 thing", text)
    if '"' in player_input:  # quoted speech is a strong dialogue signal
        return "dialogue"
    for situation, patterns in _BEAT_MATCHERS:
        if any(p.search(text) for p in patterns):
            return situation
    return "small"


# A dash used as a clause break (em dash, en dash, or a double hyphen) gets a
# space on each side so it never renders glued to its neighbours ("Row—halfway").
# Single hyphens in compound words (watch-house, work-worn) are left untouched.
_DASH_BREAK = re.compile(r"\s*(?:—|–|--)\s*")

# The narrative is plain prose, but the model occasionally emits markdown the TUI can't
# render (it shows the raw syntax): a heading line ("## ASK AT THE SHED"), or **bold** /
# *italic* markers. Strip the SYNTAX, keep the words. Leading heading markers only; paired
# emphasis markers wrapping non-space text (so a lone "*" or a hyphen-bullet is untouched).
_MD_HEADING = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+")
_MD_EMPHASIS = re.compile(r"(\*{1,2}|_{1,2})(\S.*?\S|\S)\1")


def normalize_prose(text: str) -> str:
    """Tidy up the model's text for display: strip stray markdown syntax (headings,
    bold/italic markers) so it never shows raw, put spaces around dashes used as clause
    breaks, and squeeze any double spaces back down to one. Running it twice on the same
    text changes nothing the second time."""
    if not text:
        return text
    text = _MD_HEADING.sub("", text)
    text = _MD_EMPHASIS.sub(r"\2", text)
    text = _DASH_BREAK.sub(" — ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def _named_npc_ids(player_input: str, npcs: dict[str, NPCRecord]) -> list[str]:
    """Ids of known NPCs the player named this turn, so we can pull their card
    even if they aren't the active NPC. Matches on the full display name or any
    distinctive (3+ char) word of it."""
    text = player_input.lower()
    tokens = set(re.findall(r"[a-z0-9]+", text))
    matched = []
    for npc_id, rec in npcs.items():
        if any(re.search(rf"(?<!\w){re.escape(alias.casefold())}(?!\w)", text) for alias in rec.aliases):
            matched.append(npc_id)
            continue
        name = rec.name.lower()
        if name and name in text:
            matched.append(npc_id)
            continue
        name_words = [w for w in re.findall(r"[a-z0-9]+", name) if len(w) >= 3]
        if name_words and any(w in tokens for w in name_words):
            matched.append(npc_id)
    return matched


LOOKS_AGAIN_AFTER_TURNS = 25
_LOOKS_CLOSELY = re.compile(
    r"\b(look(s|ing)? (at|over|closely)|study|studies|examine|inspect|describe|looks? like)\b", re.I)


def _focused_npc_ids(state: EngineState, player_input: str) -> list[str]:
    """The person being talked to, then anyone the player named."""
    ids = [state.active_npc, *_named_npc_ids(player_input, state.npcs)]
    return [npc_id for npc_id in dict.fromkeys(ids) if npc_id in state.npcs]


def looks_to_send(state: EngineState, player_input: str) -> list[str]:
    """People in focus whose looks are new, changed, long unseen, or being studied."""
    closely = _LOOKS_CLOSELY.search(player_input) is not None
    due = []
    for npc_id in _focused_npc_ids(state, player_input):
        rec = state.npcs[npc_id]
        away = state.session_turn - rec.last_seen_turn
        if rec.description and (closely or rec.description != rec.shown_description
                                or away >= LOOKS_AGAIN_AFTER_TURNS):
            due.append(npc_id)
    return due


def _npc_card(rec: NPCRecord, npcs: dict[str, NPCRecord] | None = None,
              show_looks: bool = True) -> str:
    lines = [f"{rec.label} (id: {rec.id}) [{rec.role or 'unknown role'}] — disposition {rec.disposition}, last seen turn {rec.last_seen_turn}"]
    if rec.aliases:
        lines.append("  known nicknames: " + ", ".join(rec.aliases))
    if rec.location:
        lines.append(f"  whereabouts: {rec.location}")
    if rec.description and show_looks:
        lines.append(f"  appearance: {rec.description}")
    if rec.voice:
        lines.append(f"  voice: {rec.voice}")
    if rec.temperament:
        lines.append(f"  temperament: {rec.temperament}")
    # Ties, both directions, so the card carries the person's whole web without
    # the model having to hold every other card at once.
    if npcs:
        def label_of(nid):
            other = npcs.get(nid)
            return other.label if other else nid.replace("-", " ")
        for t in rec.ties:
            lines.append(f"  tie: {t['word']} — {label_of(t['other_id'])}"
                         + (f" ({t['note']})" if t.get("note") else ""))
        for other in npcs.values():
            if other.id == rec.id:
                continue
            for t in other.ties:
                if t["other_id"] == rec.id:
                    lines.append(f"  tie: {other.label} holds them {t['word']}"
                                 + (f" ({t['note']})" if t.get("note") else ""))
    return "\n".join(lines)


# Common words that carry no recall signal — dropped before scoring.
_RECALL_STOPWORDS = frozenset("""
the a an and or but of to in on at by for with from into onto off up down out over under
is are was were be been being am do does did doing have has had having will would shall
should can could may might must not no nor so than then that this these those there here
i you he she it we they me him her us them my your his its our their mine yours
who whom whose which what when where why how all any both each few more most other some such
as if about against between through during before after above below again further once
i'm you're it's don't didn't can't won't get got go goes going went come came take took
say said says look looks looked see saw seen want wants make made just like now still even
""".split())


def _stem(word: str) -> str:
    """Cheap suffix strip so inflections match (dock/docks/docked/docking). Only
    trims when a solid stem remains, so short words pass through untouched."""
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def _content_tokens(text: str) -> list[str]:
    """Break text into lowercase stemmed words of 3+ letters, dropping common
    filler words (the, and, you, ...). What's left are the words worth matching."""
    return [_stem(t) for t in re.findall(r"[a-z0-9]+", text.lower())
            if len(t) >= 3 and t not in _RECALL_STOPWORDS]


def build_retrieval_context(state: EngineState, player_input: str) -> str:
    """Assemble deterministic current context from authoritative engine state."""
    blocks = []

    # Established geography out of here — keep layout consistent on return.
    conns = state.connections_from(state.location)
    if conns:
        lines = [f"- {d} → {place}" for d, place in conns.items()]
        blocks.append("CONNECTIONS FROM HERE (established layout — stay consistent):\n" + "\n".join(lines))

    # PEOPLE HERE — everyone the engine thinks is at this location right now, so the
    # model knows who's around even if the player hasn't named them. Capped by
    # recency in a crowded hub; the directory (/people) still lists everyone.
    roster = state.npcs_at(state.location)
    omitted_here = max(0, len(roster) - 8)
    if omitted_here:
        roster = sorted(roster, key=lambda r: -r.last_seen_turn)[:8]
    if roster:
        lines = []
        for rec in roster:
            temper = f"; {rec.temperament}" if rec.temperament else ""
            lines.append(f"- {rec.label} (id: {rec.id}) [{rec.role or 'unknown role'}] (disposition {rec.disposition}{temper})")
        if omitted_here:
            lines.append(f"- (and {omitted_here} others about, in /people)")
        blocks.append("PEOPLE HERE (present at this location):\n" + "\n".join(lines))

    # NPC CARD(S) — deep recall for whoever is in focus or named this turn.
    looks = looks_to_send(state, player_input)
    for npc_id in _focused_npc_ids(state, player_input):
        rec = state.npcs[npc_id]
        card = _npc_card(rec, state.npcs, show_looks=npc_id in looks)
        blocks.append(f"NPC CARD — {rec.label}:\n{card}")

    # Rumors in the air: talk, explicitly not truth. The narrator holds the line
    # that some prove false, and only play may close one.
    open_rumors = state.open_rumors()[-8:]
    if open_rumors:
        lines = [f"- [{r.id}] {r.text}" + (f" (heard from {r.source})" if r.source else "")
                 for r in open_rumors]
        blocks.append(
            "RUMORS THE PLAYER HAS HEARD (talk, not truth — some are false or twisted; "
            "decide a rumor's truth only when play genuinely tests it, consistent with "
            "everything established, and set rumor_resolved that turn):\n"
            + "\n".join(lines))

    # Fronts whose signs the player's words are touching: the hidden truth behind
    # a butterfly effect, so a player who noticed the pattern gets a COHERENT
    # answer instead of an improvised one. Framed as unseen machinery - the model
    # reveals only what the present action would genuinely uncover.
    query_tokens = set(_content_tokens(player_input))
    front_lines = []
    for fr in state.fronts:
        blob = " ".join([fr.title, fr.agenda] + fr.signs)
        if len(query_tokens & set(_content_tokens(blob))) >= 2:
            status = ("has come due/abated" if fr.resolved
                      else f"{fr.clock} steps taken, still in motion")
            front_lines.append(f"- {fr.title}: moving toward {fr.agenda} ({status}). "
                               f"Signs left so far: {'; '.join(fr.signs) or 'none yet'}")
    if front_lines:
        blocks.append(
            "UNSEEN CURRENTS (the machinery behind signs the player may be probing — "
            "they do NOT know any of this; reveal only what their present action "
            "would genuinely uncover, and never name it as a system):\n"
            + "\n".join(front_lines))

    return "\n\n".join(blocks) if blocks else "No additional current context."


# Special marker value handed back for a /use of a story-only item: the main loop
# should play it as a normal turn so the model can narrate it. (This is different
# from returning None, which means "I didn't recognize that command".)
PLAY_AS_ACTION = object()


def handle_local_command(cmd: str, state: EngineState, store=None):
    """Resolve a slash command (leading '/' already stripped) to a read-out string.
    Commands are matched EXACTLY on their first word — there's no fuzzy intent
    detection, because the slash makes intent explicit and avoids false positives
    where ordinary prose ('I check the inventory') would trip a read-out.

    Returns: a string to show, PLAY_AS_ACTION for a /use of a narrative item
    (the loop plays it as an LLM turn), or None for an unrecognized command."""
    low = cmd.lower().strip()
    word = low.split()[0] if low else ""

    if word in ("inventory", "inv", "i"):
        return format_inventory_display(state)
    if word in ("hp", "health", "status", "conditions"):
        out = f"{state.player.name}: {state.hp}/{state.max_hp} HP"
        if state.conditions:
            out += "\nRiding on you:"
            for c in state.conditions:
                tags = [t for t, on in (("one use", c.single_use), ("saps", c.saps)) if on]
                out += f"\n- {c.name}" + (f" ({', '.join(tags)})" if tags else "")
                if c.description:
                    out += f" — {c.description}"
                if c.heals_day:
                    out += f" (heals on day {c.heals_day})"
        return out
    if word in ("time", "clock", "day", "season"):
        return f"Day {state.day}, {state._time_label()} ({state.season_label()})"
    if word in ("weather", "sky"):
        return f"Weather: {state.weather or 'nothing worth remarking on'}"
    if word in ("coin", "purse", "money", "gold"):
        if state.coin is None:
            return "Purse: — (not tallied yet; it'll be set when money first matters)"
        return f"Purse: {state.coin}"
    if word in ("location", "where"):
        return f"Location: {state.location}"
    if word in ("map", "paths"):
        return format_world_map(state)
    if word in ("quests", "quest", "questlog"):
        return format_quest_log(state)
    if word in ("people", "who", "npcs"):
        identities = ({rec.id: store.resolve_alias(rec.id, kind="person")
                       or store.resolve_alias(rec.name, kind="person")
                       for rec in state.npcs.values()} if store else {})
        return format_npc_directory(state, store.known_facts() if store else (), identities)
    if word in ("chronicle", "world", "facts", "history"):
        return format_world_chronicle(store.known_facts() if store else ())
    if word in ("journal", "recap"):
        lines = format_journal(store) if store else ""
        return "Journal\n" + lines if lines else "Nothing in the journal yet."
    if word in ("rumors", "rumor", "talk"):
        return format_rumors(state)
    if word == "read":
        return format_read(state, cmd[len("read"):].strip())
    if word == "equip":
        item_name = cmd[len("equip"):].strip().lower()
        for w in state.weapons:
            if w.name.lower() == item_name:
                state.equipped_weapon = w
                return f"Equipped: {w.label}"
        for a in state.armor:
            if a.name.lower() == item_name:
                state.equipped_armor = a
                return f"Equipped: {a.label}"
        return f"'{item_name}' not found in inventory."

    if word == "use":
        item_name = cmd[len("use"):].strip()
        match = next((c for c in state.consumables if c.name.lower() == item_name.lower()), None)
        if match is not None:
            # Mechanical effects (heal/harm/maxhp/buff) resolve locally, no API call.
            result = state.apply_consumable_effect(match)
            if result is not None:
                state.consumables.remove(match)
                return result
            # Narrative-only consumable: play it as a real turn so the LLM narrates
            # the effect (and decides whether it's consumed).
            return PLAY_AS_ACTION
        # Not a consumable — a trinket (a charm, a key, a horn) used out in the world
        # has no engine effect, so it also falls through to a narrated turn rather
        # than dead-ending. Anything not actually carried is rejected.
        if any(t.name.lower() == item_name.lower() for t in state.trinkets):
            return PLAY_AS_ACTION
        return f"'{item_name}' isn't something you can use."

    return None


def _spare_names(items, equipped_name: str) -> list[str]:
    """Names of owned items minus the one that's currently equipped. The equipped
    weapon/armor also lives in the owned list (it's auto-equipped on pickup), so
    the Bag should show only the spares — otherwise one sword reads as two."""
    out, skipped = [], False
    for it in items:
        if not skipped and it.name == equipped_name:
            skipped = True
            continue
        out.append(it.name)
    return out


def format_inventory_display(state: EngineState) -> str:
    def names(parts):
        return ", ".join(parts) if parts else "none"

    lines = [
        "Inventory",
        f"Purse: {state.coin if state.coin is not None else '—'}",
        "Equipment:",
        f"- Weapon: {state.equipped_weapon.label}",
        f"- Armor:  {state.equipped_armor.label}",
        "Bag (spares):",
        f"- Weapons: {names(_spare_names(state.weapons, state.equipped_weapon.name))}",
        f"- Armor: {names(_spare_names(state.armor, state.equipped_armor.name))}",
        f"- Consumables: {names([c.name for c in state.consumables])}",
        f"- Trinkets: {names([t.name + (' [written — /read]' if t.text else '') for t in state.trinkets])}",
    ]
    return "\n".join(lines)


def format_quest_log(state: EngineState) -> str:
    if not state.quests:
        return "Quest Log\nNo quests."
    active = [q for q in state.quests if q.status == "active"]
    completed = [q for q in state.quests if q.status == "completed"]
    failed = [q for q in state.quests if q.status == "failed"]
    lines = ["Quest Log"]
    if active:
        lines.append("Active:")
        for q in active:
            lines.append(f"  [{q.title}] {q.description}")
            if q.stages:
                lines.append(f"      progress: {q.stages[-1]}")
    if completed:
        lines.append("Completed:")
        for q in completed:
            lines.append(f"  [{q.title}] {q.description}")
    if failed:
        lines.append("Failed:")
        for q in failed:
            lines.append(f"  [{q.title}] {q.description}")
    return "\n".join(lines)


def _disposition_word(score: int) -> str:
    """A readable label for an NPC's standing toward the player."""
    if score <= -6:
        return "hostile"
    if score <= -2:
        return "wary"
    if score <= 1:
        return "neutral"
    if score <= 5:
        return "friendly"
    return "loyal"


def format_npc_directory(state: EngineState, known_facts=(), identities=None) -> str:
    """The people the player has met: who, where, how they stand, what's known."""
    if not state.npcs:
        return "People\nYou haven't met anyone worth remembering yet."
    lines = ["People you've met"]
    for rec in sorted(state.npcs.values(), key=lambda r: -r.last_seen_turn):
        temper = f", {rec.temperament}" if rec.temperament else ""
        role = f", {rec.role}" if rec.role else ""
        where = f" — at {rec.location}" if rec.location else ""
        lines.append(f"  {rec.label} ({_disposition_word(rec.disposition)}{temper}{role}){where}")
        notes = [f for f in known_facts if f["subject_id"] == (identities or {}).get(rec.id)]
        if notes:
            fact = notes[0]
            lines.append("      " + fact["text"] + (" [disputed]" if fact["status"] == "disputed" else ""))
    return "\n".join(lines)


def format_world_map(state: EngineState) -> str:
    """The paths the player has walked, as a directional map."""
    if not state.location_graph:
        return "Map\nNo paths charted yet — explore and the way between places will be remembered."
    lines = ["Map — paths you've walked"]
    for place in sorted(state.location_graph):
        here = "  (you are here)" if place == state.location else ""
        lines.append(f"{place}{here}")
        for direction, dest in state.location_graph[place].items():
            lines.append(f"    {direction} → {dest}")
    return "\n".join(lines)


def format_rumors(state: EngineState) -> str:
    """Talk the player has heard: the open threads of the grapevine, then how the
    tested ones actually fell out."""
    if not state.rumors:
        return ("Rumors\nNothing worth repeating yet — talk lives where people "
                "gather, and it finds those who listen.")
    lines = ["Rumors — talk you've heard"]
    open_r = state.open_rumors()
    if open_r:
        for r in open_r:
            src = f" — heard from {r.source}" if r.source else ""
            lines.append(f"  ? {r.text}{src}")
    resolved = [r for r in state.rumors if r.status != "open"]
    if resolved:
        lines.append("Settled:")
        for r in resolved:
            mark = "true" if r.status == "true" else "false"
            lines.append(f"  [{mark}] {r.text}" + (f" — {r.note}" if r.note else ""))
    return "\n".join(lines)


def format_read(state: EngineState, target: str) -> str:
    """Reread anything written the player carries. No target lists the documents;
    a target shows the document's full written body, exactly as it was penned."""
    docs = [t for t in state.trinkets if t.text]
    if not target:
        if not docs:
            return "Read\nNothing in your pack carries writing."
        return ("Read — writing you carry\n"
                + "\n".join(f"- {t.name}" for t in docs)
                + "\n(/read <name> to read one)")
    t = target.lower()
    match = (next((d for d in docs if d.name.lower() == t), None)
             or next((d for d in docs if t in d.name.lower()), None))
    if match is None:
        return f"Read\nNothing readable called '{target}' in your pack."
    return f"{match.name}\n{match.text}"


def format_journal(store, limit: int = 1000) -> str:
    return "\n".join(f"Turn {number}: {recap}" for number, recap in store.recaps(limit))


def format_world_chronicle(known_facts=()) -> str:
    """Player-visible facts only. Hidden and hinted records never enter this view."""
    if not known_facts:
        return "Chronicle\nNo known facts recorded yet."
    lines = ["Chronicle"]
    for fact in known_facts:
        status = " [disputed]" if fact["status"] == "disputed" else ""
        lines.append(f"- {fact['subject_name']}: {fact['text']}{status}")
    return "\n".join(lines)


def _stream_completion(client, request_kwargs, on_delta, on_first_content=None, deadline=None, control=None):
    """Run a Structured-Outputs request in streaming mode, pushing the growing
    `narrative` field only after the leading mode says `narrate`, then return the
    final parsed completion."""
    emitted = 0
    received_content = False
    # include_usage makes the API emit a final usage chunk, so get_final_completion
    # carries token counts (otherwise streamed turns would record 0 and gut stats).
    with client.chat.completions.stream(**request_kwargs, stream_options={"include_usage": True}) as stream:
        if control:
            control.bind(stream)
        try:
            for event in stream:
                if control:
                    control.check()
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("narrator wait limit exceeded")
                if event.type != "content.delta":
                    continue
                if not received_content:
                    received_content = True
                    if on_first_content is not None:
                        on_first_content()
                parsed = event.parsed
                narrative = None
                if isinstance(parsed, dict):
                    if parsed.get("mode") == "narrate":
                        narrative = parsed.get("narrative")
                elif parsed is not None:
                    if getattr(parsed, "mode", None) == "narrate":
                        narrative = getattr(parsed, "narrative", None)
                if isinstance(narrative, str) and len(narrative) > emitted:
                    on_delta(narrative[emitted:])
                    emitted = len(narrative)
            if control:
                control.check()
            return stream.get_final_completion()
        finally:
            if control:
                control.unbind()


def build_prompt_sections(state, player_input, situation, context=None,
                          transcript=(), allow_context_request=True,
                          note_block: str = "",
                          prioritize_retrieved: bool = False) -> list[packet.SectionSpec]:
    """Lay out one narrator prompt in the target order.

    Stable rules come first (they live in the system message), then the slowly
    changing campaign index, then the recent transcript, then current state, and
    the player's own words last. Current state sits AFTER the transcript on
    purpose: it changes every turn, and putting it earlier would invalidate the
    reusable prompt prefix each time.
    """
    # Thread records change during play. Left in the index, they would invalidate the
    # cached transcript that follows, so they travel with current state instead.
    threads, index_blocks = packet.split_blocks(
        context.index if context else (), packet.THREADS_HEADING)
    transcript_blocks = tuple(context.transcript) if context else tuple(transcript)
    essential, world_blocks = packet.split_blocks(
        context.world if context else (), packet.ESSENTIAL_HEADINGS)
    retrieved = context.retrieved if context else ""
    # Saved writing must not be reconstructed from the model's prior paraphrases.
    reading = re.search(r"\b(read|notice|card|letter|document|memo|notebook|writing|written)\b",
                        player_input, re.IGNORECASE)
    input_words = set(_content_tokens(player_input))
    named_documents, other_documents = [], []
    for item in state.trinkets:
        if not item.text:
            continue
        if (item.name.casefold() in player_input.casefold()
                or reading and input_words & set(_content_tokens(item.name))):
            named_documents.append(packet.format_document(item.name, item.text))
        elif reading:
            other_documents.append(packet.format_document(item.name, item.text))

    memory_instruction = (
        "Choose mode `request_memory` whenever a missing established detail could "
        "change this turn. Request readily rather than guessing, omitting a relevant "
        "callback, or steering around the gap to finish immediately. No lookup is "
        "needed for supplied facts or new details you are free to invent. "
        "If current state settles the player's question, answer from it; do not "
        "look up incidental history just to decorate that answer. "
        "Storage cannot tell you an unplayed future outcome. Develop that from the "
        "established situation instead of requesting a record that does not exist. "
        "Use the exact entity, event, or arc IDs shown "
        "above before using short search queries. Leave narrative empty and make no "
        "state changes. Request source excerpts only for exact wording, uncertain "
        "chronology, or when a summary appears insufficient. Otherwise choose mode "
        "`narrate`, set context_request to null, and answer normally."
        if allow_context_request else
        "This is the final pass. Choose mode `narrate`, use the retrieved memory "
        "above, and set context_request to null."
    )
    closing = f"""Continue the scene in the saved campaign setting and tone.
The engine suggested {situation}; treat this as a focus hint, not a length limit.
Address the whole player input, including its separate actions and questions.
Give substantial scenes room for description, character, and useful developments.
Follow the campaign notes and length preferences without quoting them.
Develop plausible offered leads while preserving established history and leaving
the player's speech and decisions to them. Choose an ending that fits this scene.
Before finalizing state_changes, check the player's physical destination. If this
turn takes them into another room or place, set location to that final named place,
even when dialogue is the main focus. Use the known room name when movement reaches
a person whose room is recorded; do not leave location null after entering it."""
    if getattr(context, "pacing", "") and situation not in {"opening", "defeat", "aftermath"}:
        closing = context.pacing + "\n\n" + closing
    if named_documents or other_documents:
        closing += (
            "\nFor reading or quoting, use the WRITTEN DOCUMENT blocks above. One marked "
            "full is the complete saved text, including all recorded sides and footers. "
            "One marked PARTIAL was cut, and others may not fit at all: never present "
            "those as complete"
            + (", and request the item ID when the rest matters. "
               if allow_context_request else ". ")
            + "Do not reconstruct writing from previous narration or add missing dates. "
            "If earlier prose claimed words absent from the saved text, correct that "
            "claim. Preserve the saved wording when an exact reading is requested."
        )

    return [
        packet.SectionSpec(
            name="index",
            title="CAMPAIGN INDEX — what older memory exists and how to ask for it:",
            blocks=index_blocks,
            empty_text="Nothing has been summarized yet; every turn so far is below.",
        ),
        packet.SectionSpec(
            name="transcript",
            title="RECENT TURNS — the source record, oldest first:",
            blocks=transcript_blocks,
            drop="head",   # the oldest turn leaves the prompt first
            empty_text="No completed turns yet.",
        ),
        packet.SectionSpec(
            name="state",
            blocks=(
                f"ENGINE STATE:\n{state.to_prompt_string()}",
                *essential,
                *named_documents,
                f"CURRENT CONTEXT:\n{build_retrieval_context(state, player_input)}",
                *threads,
                *world_blocks,
                *other_documents,
            ),
            # engine state, deadlines, and record IDs always ship
            pinned=tuple(range(1 + len(essential))),
        ),
        packet.SectionSpec(
            name="memory",
            title="RETRIEVED MEMORY:",
            blocks=(retrieved,),
            pinned=(0,),   # shorten recall from its tail, never drop it whole
            empty_text="No stored memory was requested.",
        ),
        packet.SectionSpec(
            name="input",
            budget=packet.INPUT_BUDGET,
            blocks=(
                note_block,
                f"MEMORY RULE:\n{memory_instruction}",
                f"PLAYER INPUT:\n{player_input}",
                closing,
            ),
            drop="head",       # beat guidance goes before the memory rule
            pinned=(2, 3),     # never drop the player's words or the closing note
        ),
    ]


def build_beat_guidance(state, player_input, situation) -> str:
    """The per-beat writing note, plus anything the engine owes this turn.

    Sits immediately before the player's input because the model attends hardest
    to what it reads last. Procedures, random tables, and pacing counters are
    deliberately not part of this: the target architecture does not load them.
    """
    note = load_situation(situation)
    blocks = [f"BEAT GUIDANCE ({situation}, advisory):\n{note}"] if note else []
    # The beat is classified before the response, so we can't yet know whether a
    # move lands somewhere new. Attach the arrival note to movement/travel beats so
    # the model has the depth to paint a first arrival when the move opens onto one.
    if situation in ("movement", "travel"):
        arrival_note = load_situation("arrival")
        if arrival_note:
            blocks.append("IF THIS MOVE OPENS ONTO SOMEWHERE NEW, run it as an arrival "
                          f"instead of a quick move:\n{arrival_note}")
    region = region_prompt(state, situation in ("opening", "arrival", "movement", "travel", "explore"))
    if region:
        blocks.append(region)
    # The engine has decided the player earned something permanent (it counts the
    # milestones so this can't be talked into existence); the narrator's only job is
    # to NAME it from what they've actually been doing.
    if state.pending_advancement == "deed":
        blocks.append(
            "EARNED SOMETHING: their deeds have added up to a lasting change. Set "
            "`advancement` this turn — kind 'skill' for something they've genuinely "
            "gotten better at, or 'reputation' for how people have started to know "
            "them. Draw it from what THIS player has actually been doing, not a "
            "generic perk; keep the name short and concrete ('Steady hands', 'Known "
            "on the docks'). Let it show in the prose — a beat where it lands — "
            "without announcing it as a reward or naming any game mechanic.")
    elif state.pending_advancement == "wound":
        blocks.append(
            "IT COST THEM: they were beaten and lived. Set `advancement` this turn "
            "with kind 'mark' — a lasting scar, ache, limp, or fear they carry out of "
            "it. Short and concrete ('Wary of deep water', 'A shoulder that aches in "
            "cold'). Work it into the prose as something they notice, never as a "
            "reward or a stat.")
    return "\n\n".join(blocks)


def call_llm(client, system_prompt, state, player_input, model=MODEL_NARRATIVE,
             session_stats=None, force_situation: str | None = None, on_delta=None,
             context=None, transcript=(),
             allow_context_request: bool = True,
             prioritize_retrieved: bool = False, deadline=None, control=None) -> LLMResponse:
    # force_situation lets the engine set the beat directly (e.g. a defeat
    # aftermath) instead of guessing it from the player's words.
    situation = force_situation or classify_situation(
        player_input, state, is_opening=(player_input == SEED_INSTRUCTION))
    system_prompt = campaign_system_prompt(system_prompt, state.player)
    prompt = packet.build_context_packet(
        system_prompt,
        build_prompt_sections(
            state, player_input, situation,
            context=context, transcript=transcript,
            allow_context_request=allow_context_request,
            note_block=build_beat_guidance(state, player_input, situation),
            prioritize_retrieved=prioritize_retrieved,
        ),
        system_overhead=_RESPONSE_SCHEMA_TEXT,
        reclaim_order=(packet.REQUEST_RECLAIM_ORDER if prioritize_retrieved
                       else packet.RECLAIM_ORDER),
    )

    t_start = time.perf_counter()
    first_narrative_ms = None
    first_content_ms = None
    failure_type = None
    input_tokens = 0
    output_tokens = 0
    cached_input_tokens = 0
    reasoning_tokens = 0
    result = None
    diagnostics = {}
    usage = None

    request_kwargs = dict(
        model=model,
        max_completion_tokens=4000,
        messages=prompt.messages(mark_cache=config.supports_cache_marks()),
        response_format=LLMResponse,
        **reasoning_kwargs(),
    )
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("narrator wait limit exceeded")
        request_kwargs["timeout"] = min(config.REQUEST_TIMEOUT_SECONDS, remaining)

    def log(success: bool, failure: str | None) -> None:
        if session_stats is None:
            return
        session_stats.record(CallRecord(
            turn=state.session_turn, player_input=player_input[:120],
            success=success, failure_type=failure,
            retry_succeeded=False, input_tokens=input_tokens,
            output_tokens=output_tokens, latency_ms=(time.perf_counter() - t_start) * 1000,
            model=model, cached_input_tokens=cached_input_tokens,
            estimated_input_tokens=prompt.total_tokens,
            prompt_sections=prompt.report(),
            stream_requested=on_delta is not None,
            first_narrative_ms=first_narrative_ms,
            first_content_ms=first_content_ms,
            reasoning_tokens=reasoning_tokens,
            usage_available=usage is not None,
            response_mode=getattr(result, "mode", None),
            call_stage=("memory_followup" if prioritize_retrieved else situation
                        if situation in {"opening", "aftermath", "defeat"} else "initial"),
            **diagnostics,
        ))

    def first_content():
        nonlocal first_content_ms
        first_content_ms = (time.perf_counter() - t_start) * 1000

    def relay(delta):
        nonlocal first_narrative_ms
        if delta and first_narrative_ms is None:
            first_narrative_ms = (time.perf_counter() - t_start) * 1000
        on_delta(delta)

    try:
        if control:
            control.check()
        # Structured Outputs: the API constrains generation to the LLMResponse
        # schema. Application validators still check references and field combinations;
        # schema compliance does not guarantee semantic correctness.
        # The leading mode field decides whether the response is narration or a private
        # memory request. Narrative streams only after mode is `narrate`.
        if on_delta is not None:
            completion = _stream_completion(client, request_kwargs, relay, first_content, deadline, control)
        else:
            completion = client.chat.completions.parse(**request_kwargs)
        if control:
            control.check()
        usage = getattr(completion, "usage", None)  # may be absent on a stream
        diagnostics = error_details(completion)
        input_tokens, output_tokens, cached_input_tokens = usage_counts(usage)
        reasoning_tokens = usage_reasoning_tokens(usage)
        msg = completion.choices[0].message
        result = msg.parsed
        if result is None:
            failure_type = "refusal" if getattr(msg, "refusal", None) else "incomplete"
    except Exception as exc:
        diagnostics = error_details(exc)
        usage = getattr(getattr(exc, "completion", None), "usage", None)
        if usage is not None:
            input_tokens, output_tokens, cached_input_tokens = usage_counts(usage)
            reasoning_tokens = usage_reasoning_tokens(usage)
        log(False, failure_type or type(exc).__name__)
        raise

    log(result is not None, failure_type)
    if result is None:
        raise RuntimeError(f"structured output failed: {failure_type}")
    if not allow_context_request and result.mode != "narrate":
        raise RuntimeError("the final narrator pass requested more memory")
    result.narrative = normalize_prose(result.narrative)
    return result


ADJUDICATOR_SYSTEM_PROMPT = (
    "You are the judge of one described action in a fight, in a solo text RPG. The "
    "player typed something freeform: a trick, a threat, a stunt, a working. Decide "
    "what actually happens and hand back a verdict.\n\n"
    "YOU JUDGE THE FICTION. THE ENGINE OWNS THE NUMBERS. You never set damage, "
    "duration, or a level: you say how well it worked (verdict) and how big it was "
    "(intensity), and the engine turns that into numbers. A number from you would be "
    "thrown away.\n\n"
    "HOW TO JUDGE:\n"
    "- Weigh the attempt against the WORLD, not against how good it sounded. The same "
    "sentence lands differently in a downpour, in a crowded room, against something "
    "already burning, or on stone. Terrain, weather, cover, and what the target IS all "
    "count.\n"
    "- The CAN DO list records special capabilities and their reserves. An unlisted "
    "special power cannot be claimed into existence. Ordinary actions do not require "
    "an entry: judge a bluff, a shove, using cover, or throwing sand against the scene, "
    "tools, and background. Set capability_used to null for ordinary attempts and "
    "only name a capability that is actually listed.\n"
    "- Anyone can TRY anything. Never refuse an attempt, never scold, never break the "
    "fiction to explain a rule. An attempt that can't work just doesn't work, in the "
    "world's own terms.\n"
    "- Physics and plausibility bind harder than enthusiasm. Ambition is not power: a "
    "novice reaching for something huge gets `partial` or `fizzles`, not `major`.\n"
    "- `backfires` is for a real misjudgment (an explosion in a closed space, a bluff "
    "to someone who knows better), not bad luck. Use it sparingly; it hurts the player.\n"
    "- `submit` is for talking, frightening, or shaming someone out of the fight. Use it "
    "whenever it fits; the engine decides whether they're beaten enough for it to land, "
    "so you don't have to.\n"
    "- `yield` is the player giving up the fight: surrendering, begging off, throwing "
    "down. Use it only when they clearly mean to stop.\n"
    "- Scale honestly. `major` is rare and costly. Most good ideas are `moderate`.\n\n"
    "GENRE: whatever the setting is. The same judgment serves a hedge-witch's working, a "
    "netrunner's ICE-breaker, a jammed clockwork limb, a thrown lantern, or a lie. Name "
    "effects in the world's own words (effect_label), never in generic game terms.\n\n"
    "NARRATION: a brief action beat, present tense, second person. Apply the saved "
    "Setting, Tone, and Campaign notes supplied in THE FIGHT, including humor or "
    "sparseness when requested. It is printed to the player exactly as you write it. "
    "Narrate what happens, "
    "not what you decided. Never mention verdicts, tiers, rules, or numbers."
)


def run_adjudication(client, action_text: str, state_block: str, enemy_block: str,
                     capability_block: str, scene_block: str = "",
                     model=MODEL_NARRATIVE, session_stats=None) -> ActionAdjudication | None:
    """Judge one freeform combat action. The ONE call combat makes, and only when the
    player does something creative: the plain buttons never come through here.

    Uses MODEL_NARRATIVE on purpose. This is judgment, not bookkeeping, so its quality
    should track the narrative model and improve when that gets bumped.

    Returns None on any failure; the caller treats that as the round slipping away
    rather than as a free hit, so a dead API can't be farmed for damage."""
    user_message = (
        f"THE FIGHT:\n{scene_block or '(no notable surroundings recorded)'}\n\n"
        f"THE PLAYER:\n{state_block}\n\n"
        f"REGISTERED SPECIAL CAPABILITIES (ordinary attempts need no entry):\n"
        f"{capability_block}\n\n"
        f"ENEMIES (use these exact ids for target_id):\n{enemy_block}\n\n"
        f"WHAT THE PLAYER JUST DESCRIBED DOING:\n{action_text}\n\n"
        "Judge it."
    )
    t_start = time.time()
    try:
        completion = client.chat.completions.parse(
            model=model,
            max_completion_tokens=600,
            messages=[
                {"role": "system", "content": ADJUDICATOR_SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            response_format=ActionAdjudication,
            **reasoning_kwargs(),
        )
    except Exception:
        return None
    latency_ms = (time.time() - t_start) * 1000
    if session_stats is not None:
        usage = getattr(completion, "usage", None)
        input_tokens, output_tokens, cached_input_tokens = usage_counts(usage)
        session_stats.record(CallRecord(
            turn=-1, player_input="[adjudicate]", success=True, failure_type=None,
            retry_succeeded=False,
            input_tokens=input_tokens, output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            latency_ms=latency_ms, model=model,
        ))
    return completion.choices[0].message.parsed
