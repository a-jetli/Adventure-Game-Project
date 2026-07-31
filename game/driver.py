"""Toolkit-agnostic game driver — the whole game, minus the screen.

`game_thread(ui)` and every helper here talk to the UI only through the
`GameUIProtocol` contract (`game/uikit.py`), so this module imports **no** UI
toolkit and can be reused verbatim by any front-end. The Textual entry
(`game_tui.py`) and the retired pygame entry (`legacy/game_ui.py`) both build a
concrete UI and hand it to `game_thread`.

Extracted from the old `game_ui.py` in the Textual port; the pygame client now
lives in `legacy/`, where `legacy/game_ui.py:main()` holds the only pygame-aware
code (window + 60-FPS loop).
"""

import copy
import os
import queue
import random
import threading
import time
from game import config
from game.engine import EngineState, PlayerCharacter
from game.stats import SessionStats
from game import logs   # for the live data-root paths (GAME_DATA_DIR-aware)
from game.logs import (
    init_logs, write_world_seed, process_response,
    save_session, save_game, load_game, state_from_dict, _state_to_dict,
    list_saves, delete_save,
    format_character_sheet, export_character, list_characters, parse_character_sheet,
    list_templates, load_sheet_source,
)
from game.uikit import PAUSE_SENTINEL, GameUIProtocol
from game.combat import CombatInterface, run_combat
from game.game_logic import (
    handle_local_command, call_llm, update_synopsis, maybe_seal_arc, load_system_prompt,
    format_inventory_display, generate_recap, SEED_INSTRUCTION, _disposition_word,
    format_npc_directory, format_world_map, format_world_chronicle, format_quest_log,
    format_search, write_journal_chapter, run_world_tick, apply_world_tick,
    run_adjudication, run_manifest, run_consolidation, classify_situation,
    PLAY_AS_ACTION,
)
from game import director


session_stats = SessionStats()

# The background chronicler writes a journal chapter on a soft cadence (every
# CHRONICLE_EVERY turns) OR sooner when a significant event lands, but never
# closer together than CHRONICLE_MIN_GAP turns — so the diary reads continuously
# without clustering or costing a call every turn.
CHRONICLE_EVERY = 6
CHRONICLE_MIN_GAP = 3

# The offscreen world-director advances existing threads on a soft cadence or when
# time passes (long travel / rest), never closer than WORLD_TICK_MIN_GAP turns.
WORLD_TICK_EVERY = 8
WORLD_TICK_MIN_GAP = 4

# Ledger compaction: at most one background merge per this many turns, and only
# once a ledger has genuinely grown long. Keeps decades-old ledgers tight without
# ever touching the recent past (only the OLDEST stretch is merged).
CONSOLIDATE_EVERY = 20
WORLD_FACTS_SOFT_CAP = 45   # facts before the world ledger gets compacted
NPC_FACTS_SOFT_CAP = 12     # notes before one person's sheet gets compacted


DEBUG_LOCK = threading.RLock()


# ── debug logging ─────────────────────────────────────────────────────────────
# Path derives from the shared data root (logs.DEBUG_FILE), read live so a per-session
# GAME_DATA_DIR (web demo) keeps each player's debug log in their own tree.

def _debug_log_clear():
    with DEBUG_LOCK:
        os.makedirs(logs.DATA_DIR, exist_ok=True)
        with open(logs.DEBUG_FILE, "w", encoding="utf-8") as f:
            f.write("")


def _debug_log(turn: int, player_input: str, narrative: str):
    with DEBUG_LOCK:
        os.makedirs(os.path.dirname(logs.DEBUG_FILE), exist_ok=True)
        with open(logs.DEBUG_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n--- Turn {turn} ---\n")
            f.write(f"INPUT: {player_input}\n")
            f.write(f"OUTPUT: {narrative}\n")




# ── helpers ───────────────────────────────────────────────────────────────────

def _known_npcs_for_ui(state: EngineState) -> list[str]:
    npcs = []
    for rec in state.npcs.values():
        if rec.name and rec.name not in npcs:
            npcs.append(rec.name)
    return npcs


def _consumable_effect_label(effect: str) -> str:
    if effect.startswith("heal_"):
        try:
            amount = int(effect.split("_")[1])
            return f"heal +{amount}"
        except Exception:
            return "heal"
    return effect.replace("_", " ")


def _all_items_for_ui(state: EngineState) -> list[str]:
    return (
        [w.name for w in state.weapons] +
        [a.name for a in state.armor] +
        [c.name for c in state.consumables] +
        [t.name for t in state.trinkets]
    )


def _known_places(state: EngineState) -> list[str]:
    """Every place the engine knows of — not just visited ones, but also
    destinations it has heard of (graph endpoints), places it can describe, and
    anywhere a world fact is pinned. So a landmark the player hasn't walked to
    yet still highlights and shows a tooltip."""
    places = set(state.visited_locations)
    places.update(state.location_descriptions.keys())
    places.update(f.location for f in state.world_facts if f.location)
    for src, edges in state.location_graph.items():
        places.add(src)
        places.update(edges.values())
    places.discard("unknown")
    places.discard("")
    return sorted(p for p in places if p)


def _entity_info_for_ui(state: EngineState) -> dict[str, str]:
    """Detail text for the highlighted entities, drawn from live engine state — who
    someone is, where a place connects, what an item is. The pygame UI shows it as a
    hover tooltip; the Textual UI shows it in the Inspect card."""
    info: dict[str, str] = {}

    if state.player.name:
        info[state.player.name] = f"{state.player.name}\nYou — {state.player.background}"

    for rec in state.npcs.values():
        if not rec.name:
            continue
        tags = [t for t in (rec.role, rec.temperament, _disposition_word(rec.disposition)) if t]
        head = f"{rec.name} — {', '.join(tags)}" if tags else rec.name
        body = []
        if rec.location:
            body.append(f"Last known at {rec.location}.")
        if rec.facts:
            body.append(rec.facts[-1])
        info[rec.name] = head + ("\n" + " ".join(body) if body else "")

    # incoming edges (dest -> how you'd approach it), so even an unvisited
    # landmark gets a useful tooltip line.
    incoming: dict[str, tuple[str, str]] = {}
    for src, edges in state.location_graph.items():
        for d, dest in edges.items():
            incoming.setdefault(dest, (src, d))

    for place in _known_places(state):
        lines = []
        desc = state.location_descriptions.get(place)
        if desc:
            lines.append(desc)
        conns = state.connections_from(place)
        if conns:
            lines.append("Paths: " + ", ".join(f"{d} to {p}" for d, p in conns.items()))
        elif place in incoming:
            src, d = incoming[place]
            lines.append(f"Lies {d} of {src}.")
        facts = [f.text for f in state.world_facts if f.location == place]
        if facts:
            lines.append(" ".join(facts[-2:]))
        info[place] = place + ("\n" + "\n".join(lines) if lines else "")

    for w in state.weapons:
        info[w.name] = f"{w.name} (1-{w.damage_range} dmg)" + (f"\n{w.description}" if w.description else "")
    for a in state.armor:
        info[a.name] = f"{a.name} ({a.armor_value} armor)" + (f"\n{a.description}" if a.description else "")
    for c in state.consumables:
        tag = f" ({c.effect})" if c.effect else ""
        info[c.name] = f"{c.name}{tag}" + (f"\n{c.description}" if c.description else "")
    for t in state.trinkets:
        info[t.name] = t.name + (f"\n{t.description}" if t.description else "")

    return info


def _refresh_ui(ui: GameUIProtocol, state: EngineState):
    """Push current engine state into the highlight context, the entity detail
    (a hover tooltip in pygame, the Inspect card in Textual), and the persistent
    status bar. Called whenever state changes."""
    ui.set_context(
        state.player.name,
        _known_places(state),
        _all_items_for_ui(state),
        _known_npcs_for_ui(state),
        info=_entity_info_for_ui(state),
    )
    ui.set_status(
        state.hp, state.max_hp, state.location, state._time_label(),
        state.equipped_weapon.name, state.equipped_armor.name,
    )
    # Active objectives for the sidebar journal card (Textual renders it; pygame no-ops).
    ui.set_quests([
        (q.title, (q.stages[-1] if q.stages else q.description))
        for q in state.quests if q.status == "active"
    ])
    # The sidebar scene: sky/day/weather/purse plus who's here, the ways out, and
    # the latest journal chapter. Optional the same way set_quests is on pygame:
    # gated so older front-ends need no change.
    if hasattr(ui, "set_world_state"):
        buffs = state._effects_string()
        ui.set_world_state(dict(
            day=state.day,
            hour=state.time_of_day,
            weather=state.weather,
            season=state.season_label(),
            coin=state.coin,
            buffs="" if buffs == "none" else buffs,
            people=[(rec.label, _disposition_word(rec.disposition))
                    for rec in state.npcs_at(state.location)],
            exits=list(state.connections_from(state.location).items()),
            chapter=(state.journal[-1].get("title", "") if state.journal else ""),
        ))


# ── local commands ────────────────────────────────────────────────────────────



# ── opening menu ──────────────────────────────────────────────────────────────

def _save_label(meta: dict) -> str:
    """A one-line description of a save slot for menus."""
    when = (meta.get("saved_at") or "")[:16].replace("T", " ")
    bits = [meta.get("name") or meta.get("player", "save")]
    tail = []
    if meta.get("location"):
        tail.append(meta["location"])
    if meta.get("turn"):
        tail.append(f"turn {meta['turn']}")
    if when:
        tail.append(when)
    if tail:
        bits.append("— " + ", ".join(tail))
    return " ".join(bits)


def _unique_slot(name: str) -> str:
    """A save-slot name derived from the character name, avoiding collisions
    with existing slots."""
    base = (name or "adventurer").strip() or "adventurer"
    existing = {s["slot"] for s in list_saves()}
    from game.logs import _slugify
    slug = _slugify(base)
    if slug not in existing:
        return base
    n = 2
    while _slugify(f"{base} {n}") in existing:
        n += 1
    return f"{base} {n}"


def _choose_save(ui: GameUIProtocol, saves: list[dict]) -> str | None:
    options = [(_save_label(s), s["slot"]) for s in saves]
    options.append(("Back", "__back__"))
    choice = ui.show_menu("Load game", options, subtitle="Pick a save to continue.")
    if choice in ("__back__", "quit", "exit", "") or not ui.running:
        return None
    return choice


def _manage_saves(ui: GameUIProtocol):
    while ui.running:
        saves = list_saves()
        if not saves:
            ui.add_system("No saves to manage.")
            return
        options = [(_save_label(s), s["slot"]) for s in saves]
        options.append(("Back", "__back__"))
        choice = ui.show_menu("Manage saves", options, subtitle="Select a save to delete.")
        if choice in ("__back__", "quit", "exit", "") or not ui.running:
            return
        confirm = ui.show_menu(
            "Delete save?",
            [("Yes, delete it", "yes"), ("Cancel", "no")],
            subtitle=f"This permanently removes '{choice}'.",
        )
        if confirm == "yes":
            delete_save(choice)
            ui.add_system(f"Deleted save '{choice}'.")


def run_setup(ui: GameUIProtocol, forced: bool = False) -> bool:
    """First-run / settings flow: pick a provider, enter a key, write .env, and
    reload config so it takes effect this session. Returns True if a usable key
    is configured afterward."""
    if forced:
        ui.add_system(
            "Welcome. Before you can play, the game needs an API key for the model "
            "that narrates the world.\nYou can use OpenAI or any OpenAI-compatible "
            "provider. Your key is written to a local .env file and never leaves "
            "this machine."
        )
    preset_key = ui.show_menu(
        "Choose a provider",
        [(p["label"], k) for k, p in config.PROVIDER_PRESETS.items()] + [("Cancel", "__cancel__")],
        subtitle="Sets the endpoint and default models. You'll enter your key next.",
    )
    if preset_key in ("__cancel__", "__back__", "quit", "exit", "") or not ui.running:
        return not config.needs_setup()
    preset = config.PROVIDER_PRESETS[preset_key]

    ui.add_system(
        f"{preset['label']} selected. Paste your API key and press Enter "
        "(for a local model with no key, just press Enter)."
    )
    key = ui.get_input(allow_empty=True)
    if not ui.running:
        return False
    key = key.strip()
    if not key and preset_key != "ollama":
        ui.add_system("No key entered. You can set one later from Settings.")
        return not config.needs_setup()

    updates = {
        "LLM_API_KEY": key or "ollama",
        "LLM_BASE_URL": preset["LLM_BASE_URL"],
        "MODEL_NARRATIVE": preset["MODEL_NARRATIVE"],
        "MODEL_SUMMARY": preset["MODEL_SUMMARY"],
        "LLM_REASONING_EFFORT": preset["LLM_REASONING_EFFORT"],
    }
    config.write_env(updates)
    config.reload()
    ui.add_system(
        f"Setup saved. Provider: {preset['label']}, model: {config.MODEL_NARRATIVE}. "
        "You can change this later from Settings."
    )
    return not config.needs_setup()


COMMANDS_HELP = (
    "Type anything to act — talk, move, fight, search. New here? Try /tutorial.\n"
    "Quick read-outs:\n"
    "  /inventory · /hp · /coin · /time · /weather · /location · /map\n"
    "  /quests · /threads · /rumors · /people · /chronicle · /recap · /find [word]\n"
    "Do things:\n"
    "  /use [item] · /equip [item] · /read [doc] · /save [name] · /undo · /retry\n"
    "Other:\n"
    "  /sheet · /load · /tutorial · /journal · /settings · /theme · /help · /quit\n"
    "Names, places and items are colour-coded — pick one from the Inspect card in the\n"
    "sidebar to read what it is. Press any key to skip the typewriter; scroll to read\n"
    "back. Esc pauses / backs out of menus."
)


# First-pass tutorial — a stack of read-aloud cards covering every feature. Shown
# via /tutorial, the opening menu's "How to play", and pointed at on a new game.
TUTORIAL_PAGES = [
    ("How to play", (
        "This is your story, told a turn at a time. Type what your character does in\n"
        "plain words — \"I push the door open\", \"I ask the smith about the bridge\",\n"
        "\"I draw my knife and charge\". There's no fixed list for actions; try anything.\n"
        "The world answers honestly and REMEMBERS — the people you meet, the places you\n"
        "go, and what you do all persist and come back later.\n"
        "You set the telling: the New character screen asks a name, then optional\n"
        "background, setting, and tone (the voice the whole story is written in —\n"
        "\"grim and spare\", \"wry and warm\"). Only the name is required. You can also\n"
        "start from a bundled character or import a sheet — see \"Your character\" below."
    )),
    ("Reading the screen", (
        "Top bar: your HP, where you are, the day and hour, your purse, and your gear\n"
        "— always visible.\n"
        "The right sidebar: the World card (with a little sky where the sun and moon\n"
        "cross by the hour and the weather draws itself in), who's here, the ways out,\n"
        "your quests, an Inspect list, and the commands. Highlighted words are things\n"
        "the world is tracking; pick one from Inspect to read what it is.\n"
        "The sidebar is yours to arrange: click a card's header and press Ctrl+↑/↓\n"
        "to move it — the order sticks between sessions. Tips live under the\n"
        "Commands & tips card.\n"
        "Text types itself in; press any key to skip to the end. Scroll up to re-read\n"
        "anything — it won't drag you back down until you act."
    )),
    ("Quick read-outs (instant — they don't cost a turn)", (
        "  /inventory  what you're carrying      /map        places you've been + links\n"
        "  /hp         your health               /people     who you've met & how they feel\n"
        "  /coin       your purse                /chronicle  what you've changed in the world\n"
        "  /time       day, hour & season        /recap      the story so far\n"
        "  /weather    the sky right now         /find [w]   search everything remembered\n"
        "  /location   where you are             /quests     your active objectives\n"
        "  /threads    longer undertakings in motion (an apprenticeship, a job,\n"
        "              an investigation) — /threads drop [n] abandons one\n"
        "  /rumors     talk you've heard — some of it true   /read [doc]  reread any\n"
        "              letter, notice, or paper you carry\n"
        "Act on your gear:   /use [item]    ·    /equip [item]\n"
        "Second thoughts:    /undo  rewinds the last turn   ·   /retry  replays it"
    )),
    ("Your journey & saves", (
        "/journal opens your journey so far — story, quests, people, places, and the\n"
        "world chronicle, all in one place.\n"
        "The game autosaves every turn; /save [name] writes an extra checkpoint and\n"
        "/load jumps to any save mid-game."
    )),
    ("Undertakings", (
        "Some things can't be done in a day: apprenticing under someone, working a\n"
        "paid job, getting to the bottom of a mystery, earning a place in a guild or\n"
        "crew. When you take one on, the game tracks it as an undertaking — it moves\n"
        "step by honest step across sessions, and the world remembers where you left\n"
        "it. Nothing is announced but the start and the end; /threads shows where\n"
        "each one stands, and /threads drop [n] walks away from one. Seeing an\n"
        "undertaking through can teach your character something real — a craft, a\n"
        "working, a standing — that shows up in /sheet and travels with them."
    )),
    ("Your character", (
        "The New character screen offers three ways to begin: fill it in yourself\n"
        "(name plus optional background, setting, and tone), start from a bundled\n"
        "example and tweak it, or import a sheet — paste one in or give a path to a\n"
        "  .md file. A sheet is a simple markdown file: who your character is, their\n"
        "voice, their past deeds, and (optionally) exact stats and gear.\n"
        "You also earn things by playing — a skill you've honed, a reputation you've\n"
        "picked up, or a mark a bad beating left on you. They come from what you\n"
        "actually did, colour how the story treats you, and are never announced.\n"
        "The world can also hang temporary things on you — a fever, a curse, a\n"
        "blessing with one use in it. /hp shows what's riding on you; the story\n"
        "clears it when it's spent, cured, or lifted.\n"
        "/sheet shows your current character; /sheet export writes it to a file under\n"
        "logs/characters/ that you can hand-edit and import into a NEW campaign — the\n"
        "character travels (gear, purse, deeds, and what they've earned); the world\n"
        "always starts fresh."
    )),
    ("Settings & control", (
        "Esc pauses the game (Resume / Journal / Settings / Save & main menu /\n"
        "Save & quit) and backs you out of any menu.\n"
        "  /settings   provider, theme, text speed\n"
        "  /theme      seven looks, from Daybook to Neon Rain\n"
        "  /help       the short command list      /quit   save and exit\n"
        "Up/Down arrows in the input box recall what you typed before.\n"
        "In a fight you get buttons: Attack, Act, Brace, Use Item, Flee. Each enemy\n"
        "shows what it's about to do, and the engine always does exactly that, so a\n"
        "wind-up is your cue to brace or to kill it first. Act lets you type anything\n"
        "at all: a trick, a threat, a working. It has to be something you could\n"
        "actually do, and the world decides how it lands."
    )),
]


def show_tutorial(ui: GameUIProtocol):
    """Walk a first-time player through every feature as a modal popup, paged
    with Next / Back, rather than dumping cards into the transcript."""
    i = 0
    n = len(TUTORIAL_PAGES)
    while 0 <= i < n:
        title, body = TUTORIAL_PAGES[i]
        # Primary action first so Enter always advances (or finishes on the last
        # page); Esc closes from anywhere.
        if i < n - 1:
            options = [("Next", "next")]
            if i > 0:
                options.append(("Back", "back"))
            options.append(("Skip", "close"))
        else:
            options = [("Done", "close")]
            if i > 0:
                options.append(("Back", "back"))
        choice = ui.show_menu(title, options, subtitle=f"Page {i + 1} of {n}",
                              body=body, layout="horizontal")
        if choice == "next":
            i += 1
        elif choice == "back":
            i -= 1
        else:  # "close", Esc ("__back__"), or a closed window
            break


def _theme_picker(ui: GameUIProtocol):
    """Pick a colour theme; applies live and persists to .env. Front-ends that can
    preview (the TUI repaints the whole app as you browse) expose pick_theme; any
    other implements the plain menu path. Toolkit-free either way: the palette is
    shared data and each UI applies the theme its own way via set_theme."""
    from game import palette
    current = ui.get_theme_name()
    if hasattr(ui, "pick_theme"):
        choice = ui.pick_theme()
    else:
        options = [
            (label + (" (current)" if k == current else ""), k)
            for k, label in palette.THEME_LABELS.items()
        ]
        options.append(("Back", "__back__"))
        choice = ui.show_menu("Theme", options, subtitle="Pick a colour theme.")
    if choice in palette.THEMES and choice != current:
        ui.set_theme(choice)
        ui.rehighlight_all()  # recolour accents on text already on screen
        config.write_env({"UI_THEME": choice})
        ui.add_system(f"Theme set to {palette.THEME_LABELS[choice]}.")


def _text_speed_picker(ui: GameUIProtocol):
    """How fast prose types out; applies live and persists to .env."""
    current = ui.get_typewriter_cps()
    speeds = [("Relaxed", 60), ("Standard", 80), ("Brisk", 120), ("Instant", 0)]
    options = [(f"{label} ({cps} cps)" if cps else label, cps) for label, cps in speeds]
    options = [(lbl + (" (current)" if cps == current else ""), cps) for lbl, cps in options]
    options.append(("Back", "__back__"))
    choice = ui.show_menu("Text speed", options, subtitle="How fast the story types out.")
    if isinstance(choice, int):
        ui.set_typewriter_cps(choice)
        config.write_env({"UI_TYPEWRITER_CPS": str(choice)})
        ui.add_system("Text speed updated.")


def settings_menu(ui: GameUIProtocol):
    """In-UI settings: theme, text speed, and provider/key. Reachable from the
    opening menu or via /settings during play."""
    supports_cps = hasattr(ui, "get_typewriter_cps")
    while ui.running:
        options = [("Theme", "theme")]
        if supports_cps:
            cps = ui.get_typewriter_cps()
            options.append((f"Text speed: {cps} cps" if cps else "Text speed: instant",
                            "textspeed"))
        options += [("Provider & API key", "provider"), ("Back", "__back__")]
        choice = ui.show_menu(
            "Settings", options,
            subtitle="Change how the game looks and which model narrates it.",
        )
        if choice in ("__back__", "quit", "exit", "") or not ui.running:
            return
        if choice == "theme":
            _theme_picker(ui)
        elif choice == "textspeed":
            _text_speed_picker(ui)
        elif choice == "provider":
            run_setup(ui)


def _journal_story(state: EngineState) -> str:
    """The Story section body: the chronicler's diary chapters if any have been
    written, otherwise the running synopsis as a fallback."""
    if state.journal:
        return "\n\n".join(f"— {ch['title']} —\n{ch['text']}" for ch in state.journal)
    return state.synopsis.strip() or "It's early yet — your story has barely begun."


def journal_menu(ui: GameUIProtocol, state: EngineState):
    """The 'journey so far' — a browsable record of the run. Pick a section and
    it's shown as a card. Reuses the same read-outs as the people/map/chronicle/
    quests commands; the story spine is the running synopsis."""
    sections = {
        "story": lambda: "Story so far\n" + _journal_story(state),
        "quests": lambda: format_quest_log(state),
        "people": lambda: format_npc_directory(state),
        "places": lambda: format_world_map(state),
        "chronicle": lambda: format_world_chronicle(state),
        "sheet": lambda: "Character sheet\n" + format_character_sheet(state),
    }
    choice = ui.show_menu(
        "Journal",
        [("Story so far", "story"),
         ("Quests", "quests"),
         ("People", "people"),
         ("Places & map", "places"),
         ("Chronicle", "chronicle"),
         ("Character sheet", "sheet"),
         ("Back", "__back__")],
        subtitle="Your journey so far — pick a section to read.",
    )
    if choice in ("__back__", "quit", "exit", "") or not ui.running:
        return
    title, _, body = sections.get(choice, lambda: "")().partition("\n")
    ui.add_panel(title, body)


def _streaming_sink(ui: GameUIProtocol):
    """Build an on_delta callback that swaps the 'thinking' spinner for live
    narrative on the first streamed token. Returns (on_delta, streamed), where
    streamed[0] flips True once any text has begun streaming — so the caller knows
    whether to finalize a streamed block or fall back to add_narrative."""
    streamed = [False]

    def on_delta(text):
        if not streamed[0]:
            ui.stop_loading()
            ui.begin_narrative_stream()
            streamed[0] = True
        ui.append_narrative_stream(text)

    return on_delta, streamed


def _call_turn(ui: GameUIProtocol, client, system_prompt, state, hot_context,
               prompt_text, force_situation=None, attempts=2, director_plan=None):
    """One narrative turn against the model, with retry and graceful failure — an
    API hiccup must never unwind the worker and close the game. Streams via
    _streaming_sink; if an error lands mid-stream the partial block is closed so
    the typewriter can't hang. Returns (response, streamed); response is None only
    after every attempt failed, with the player already told in-game."""
    for attempt in range(attempts):
        on_delta, streamed = _streaming_sink(ui)
        received = []

        def relay(text, _sink=on_delta, _buf=received):
            _buf.append(text)
            _sink(text)

        try:
            response = call_llm(client, system_prompt, state, hot_context, prompt_text,
                                config.MODEL_NARRATIVE, session_stats,
                                force_situation=force_situation, on_delta=relay,
                                director_plan=director_plan)
            return response, streamed
        except Exception:
            if streamed[0]:  # close the dangling stream block
                ui.end_narrative_stream("".join(received) + " —")
            if attempt + 1 < attempts:
                ui.add_system("(the connection stutters — trying that again…)", instant=True)
                time.sleep(1.2)
                ui.start_loading()
    ui.stop_loading()
    ui.add_system("The narrator couldn't be reached — the world holds its breath. "
                  "Check your connection or API key (/settings) and try again; "
                  "nothing was lost.")
    return None, [False]


def _announce_quests(ui: GameUIProtocol, state: EngineState, sc):
    """Surface quest bookkeeping as visible beats — opening and closing only.
    Per-stage progress is deliberately silent (the model logs a stage most turns,
    so a banner each time would be noise; the sidebar shows the latest stage)."""
    if sc.quest_added:
        ui.add_system(f"✦ New quest — {sc.quest_added.title}")
    upd = sc.quest_updated
    if not upd or upd.status not in ("completed", "failed"):
        return
    q = next((q for q in state.quests if q.id == upd.id), None)
    title = q.title if q else upd.id
    ui.add_system(f"✦ Quest {'complete' if upd.status == 'completed' else 'failed'} — {title}")


def _land_turn(ui: GameUIProtocol, state, response, streamed, pending_logs,
               debug_label: str) -> None:
    """Everything a surviving narrative response does to the world and the
    screen, in the one right order: apply the state changes, refresh the UI,
    close the stream (or render whole), banner any quest movement, debug-log,
    and queue the deferred prose log. Shared by the main turn loop and both
    combat epilogues; callers keep their own hot-context line and save call,
    because those genuinely differ per path."""
    conditions_before = {c.name: c for c in state.conditions}
    state.apply_state_changes(response.state_changes)
    _refresh_ui(ui, state)
    area_intro = response.state_changes.location_is_new
    if streamed[0]:
        ui.end_narrative_stream(response.narrative, area_intro=area_intro)
    else:
        ui.add_narrative(response.narrative, area_intro=area_intro)
    _announce_quests(ui, state, response.state_changes)
    # Conditions banner on gain and on end only (diffed against pre-apply state,
    # so a proposal the engine refused - duplicate, over the cap - stays silent).
    for name, cond in conditions_before.items():
        if state.find_condition(name) is None:
            ui.add_system(f"✦ {'Spent' if cond.single_use else 'Lifted'} — {name}")
    for cond in state.conditions:
        if cond.name not in conditions_before:
            ui.add_system(f"✦ Something rides on you now — {cond.name} (/hp shows it)")
    _debug_log(state.session_turn, debug_label, response.narrative)
    pending_logs.append((response, {
        "session_turn": state.session_turn,
        "location": state.location,
        "time_label": state._time_label(),
    }))


def _announce_threads(ui: GameUIProtocol, outcome) -> None:
    """Surface a thread's opening and closing as quiet banners — the same shape
    as quest banners, and like them silent for every in-between step (the step
    guidance shows in the prose, and /threads shows where things stand)."""
    if outcome is None or not outcome.engaged:
        return
    label = outcome.engaged.replace("-", " ")
    if outcome.completed:  # first: opened-and-done-in-one still reads as done
        ui.add_system(f"✦ Seen through — {label}")
    elif outcome.abandoned:
        ui.add_system(f"✦ Let go — {label}")
    elif outcome.opened:
        ui.add_system(f"✦ An undertaking begins — {label} (/threads shows where it stands)")


def _resume_session(ui: GameUIProtocol, client, state, hot_context):
    """The 'welcome back' block shown whenever a save is opened (menu Load, the
    pause menu's Load, or /load): status lines and the inventory card land
    instantly (catching-up context), then the recap generates behind the spinner
    and types out like narration — it's the first prose of the session, and it
    reading like prose beats it appearing as a wall."""
    _refresh_ui(ui, state)
    ui.add_system(f"Welcome back, {state.player.name}. Day {state.day}, "
                  f"turn {state.session_turn}.", instant=True)
    ui.add_system(f"Location: {state.location} | HP: {state.hp}/{state.max_hp}", instant=True)
    inv = format_inventory_display(state)
    inv_title, _, inv_body = inv.partition("\n")
    ui.add_panel(inv_title, inv_body)
    ui.start_loading()
    recap = generate_recap(client, state, hot_context, config.MODEL_SUMMARY, session_stats)
    ui.stop_loading()
    if recap:
        ui.add_system("\nPreviously...", instant=True)
        ui.add_narrative(recap)


def _handle_defeat(ui: GameUIProtocol, client, system_prompt, state, hot_context,
                   current_slot, pending_logs):
    """Combat defeat is a setback, not a Game Over. The player survives at a sliver
    of HP; the LLM narrates the aftermath (captured, robbed, left for dead) on a
    forced 'defeat' beat, and the cost lands in state through the normal schema.
    The story continues from here rather than the app closing."""
    state.hp = max(1, state.max_hp // 5)
    # Surviving a beating leaves something behind — the narrator names the mark on the
    # next turn. Progression isn't only upward.
    state.request_advancement("wound")
    _refresh_ui(ui, state)
    ui.start_loading()
    aftermath, streamed = _call_turn(
        ui, client, system_prompt, state, hot_context[-10:],
        "[You were defeated — narrate the aftermath]", force_situation="defeat")
    ui.stop_loading()
    if aftermath is None:
        ui.add_combat_text("Beaten down and bleeding, you somehow cling to life.")
        return
    _land_turn(ui, state, aftermath, streamed, pending_logs, "[defeat]")
    hot_context.append(f"[Defeat] {aftermath.narrative}")
    save_game(state, hot_context, current_slot)


def _handle_combat_aftermath(ui: GameUIProtocol, client, system_prompt, state, hot_context,
                             current_slot, result, pending_logs):
    """A won or broken-off fight gets a short closing beat, so victory isn't just a
    dice log handed back: spoils land in inventory, a notable outcome is recorded, and
    the scene settles. Mirrors _handle_defeat for the non-defeat outcomes. The combat
    log line is already in hot_context, so the narrator can see how it went, including
    who died, who ran, and who gave up."""
    prompts = {
        "victory": "[The fight is over — you came out on top. Narrate the aftermath and "
                   "any spoils. If anyone broke or surrendered, say where that left them.]",
        "fled": "[You broke off the fight and got clear. Narrate the aftermath and what "
                "running cost.]",
        # Nobody died: they broke. The interesting part is what's left standing there,
        # and that's the player's call to make, not the narrator's.
        "routed": "[Their nerve went and the fight ended without you killing anyone. "
                  "Narrate the aftermath: who ran, and who is still here with their hands "
                  "open. Leave what happens to them in the player's hands. Do not decide "
                  "it for them.]",
    }
    prompt = prompts.get(result, prompts["victory"])
    # Build the plan here rather than inside call_llm so the spoils seed's pick
    # can be committed against the response - otherwise aftermath seeds would
    # never enter the anti-repetition buffer and could repeat fight after fight.
    plan = director.build_turn_plan(state, prompt, "aftermath")
    ui.start_loading()
    aftermath, streamed = _call_turn(ui, client, system_prompt, state,
                                     hot_context[-10:], prompt,
                                     force_situation="aftermath",
                                     director_plan=plan)
    ui.stop_loading()
    if aftermath is None:
        return
    director.commit_plan(state, plan, aftermath.state_changes)
    _land_turn(ui, state, aftermath, streamed, pending_logs, "[aftermath]")
    hot_context.append(f"[Aftermath] {aftermath.narrative}")
    save_game(state, hot_context, current_slot)


def _save_and_quit(ui: GameUIProtocol, state, hot_context, current_slot):
    """Persist everything and end the session. Shared by typed `quit` and the
    pause menu's Save & quit. Sets `ui.running = False`, which both UIs treat as the
    signal to tear down (the worker loop ends → the app exits) — no extra keypress."""
    save_session(hot_context, state)
    save_game(state, hot_context, current_slot)
    session_stats.flush()  # silent diagnostics only — no token/cost readout in-game
    ui.add_system(f"Saved to '{current_slot}'.")
    ui.running = False


def _save_to_menu(ui: GameUIProtocol, state, hot_context, current_slot):
    """Persist and return to the opening menu without ending the session. Shared
    by the pause menu's Save & main menu."""
    save_session(hot_context, state)
    save_game(state, hot_context, current_slot)
    session_stats.flush()


def pause_menu(ui: GameUIProtocol, state: EngineState):
    """Opened by Esc during play. Returns 'resume', 'menu', 'quit', or
    ('load', slot) when the player picks a save to jump to mid-session."""
    while ui.running:
        choice = ui.show_menu(
            "Paused",
            [("Resume", "resume"),
             ("Journal", "journal"),
             ("Load a save", "load"),
             ("Settings", "settings"),
             ("Save & main menu", "menu"),
             ("Save & quit", "quit")],
            subtitle="Esc or Resume returns to the game.",
        )
        if choice == "journal":
            journal_menu(ui, state)
            continue
        if choice == "load":
            saves = list_saves()
            if not saves:
                ui.add_system("No saves yet.")
                continue
            slot = _choose_save(ui, saves)
            if slot:
                return ("load", slot)
            continue
        if choice == "settings":
            settings_menu(ui)
            continue
        if choice == "menu":
            return "menu"
        if choice in ("quit", "exit"):
            return "quit"
        return "resume"  # resume, __back__ (Esc), or empty
    return "resume"


def opening_menu(ui: GameUIProtocol) -> tuple[str, str | None]:
    """Returns (mode, slot): ('new', None), ('load', slot), or ('quit', None)."""
    while ui.running:
        saves = list_saves()
        options = [("New game", "new")]
        if saves:
            options.append(("Load game", "load"))
            options.append(("Manage saves", "manage"))
        options.append(("How to play", "tutorial"))
        options.append(("Settings", "settings"))
        options.append(("Quit", "quit"))
        subtitle = "Choose an option to begin." if saves else "No saves yet. Start a new game."
        choice = ui.show_menu("THE GAME", options, subtitle=subtitle)
        if not ui.running:
            return ("quit", None)

        if choice == "new":
            ui.add_system("Starting new game...")
            return ("new", None)
        if choice == "tutorial":
            show_tutorial(ui)  # modal popup; nothing left in the transcript
            continue
        if choice == "load":
            slot = _choose_save(ui, saves)
            if slot:
                ui.add_system(f"Loading '{slot}'...")
                return ("load", slot)
            continue
        if choice == "manage":
            _manage_saves(ui)
            continue
        if choice == "settings":
            settings_menu(ui)
            continue
        if choice in ("quit", "exit"):
            return ("quit", None)

    return ("quit", None)


# ── combat ────────────────────────────────────────────────────────────────────

class GUICombatInterface(CombatInterface):
    """Drives the docked panel. The engine loop stays synchronous and blocks here for
    every decision; the panel never covers the transcript, so the player can read the
    scene that started the fight while they choose."""

    def __init__(self, ui: GameUIProtocol, title: str, client=None):
        self.ui = ui
        self.title = title
        self.client = client          # only needed for the freeform adjudicator call
        self.session_stats = session_stats
        self._last_target_id: str | None = None

    def show_intro(self):
        self.ui.begin_combat_intro(f"COMBAT — {self.title}", flashes=1, interval=0.18)
        self.ui.wait_for_combat_intro()
        self.ui.open_combat_panel(f"COMBAT — {self.title}")

    def log(self, message: str, animate: bool = False):
        self.ui.add_combat_text(message, animate=animate)
        if animate:
            self.ui.wait_for_text_output()

    def on_player_action_complete(self):
        self.ui.wait_for_text_output()
        time.sleep(0.4)

    def update(self, state: EngineState, enemies):
        self.ui.update_combat_panel(self._snapshot(state, enemies))

    def _snapshot(self, state: EngineState, enemies) -> dict:
        """A plain dict, like set_world_state's scene, so the adjudicator step can add
        charges and status effects without touching the UI protocol."""
        return {
            "enemies": [
                {"id": e.id, "name": e.name, "hp": e.hp, "max_hp": e.max_hp,
                 "intent": e.intent, "status": e.status,
                 "effects": ", ".join(x.name for x in e.effects)}
                for e in enemies
            ],
            "player": {
                "hp": state.hp, "max_hp": state.max_hp,
                "weapon": f"{state.equipped_weapon.name} "
                          f"({state.equipped_weapon.damage_range + state.damage_buff})"
                          f"{state.buff_label('damage')}",
                "armor": f"{state.equipped_armor.armor_value + state.armor_buff}"
                         f"{state.buff_label('armor')}",
                "buffs": "" if state._effects_string() == "none" else state._effects_string(),
            },
        }

    def choose_action(self, state: EngineState, alive, odds: int) -> str:
        # The flee % is shown, not hidden: this game already prints its dice to the
        # player ("rolled 8 - 2 armor"), and running is a decision they should get to
        # make with real information.
        choice = self.ui.get_combat_action(
            [("Attack", "attack"), ("Act", "act"), ("Brace", "brace"),
             ("Use Item", "item"), (f"Flee {odds}%", "flee")])
        # Esc (delivered as "__back__"), quit/exit, or a torn-down UI all read as "flee"
        # — the safe disengage — so a stray Back never falls through as an invalid action
        # that silently hands the enemies a free round.
        if not self.ui.running or choice in ("quit", "exit", "__back__"):
            return "flee"
        return choice

    def choose_target(self, alive):
        # Pre-select whatever you hit last, so staying on one target is Enter-Enter.
        focus = next((i for i, e in enumerate(alive) if e.id == self._last_target_id), 0)
        choice = self.ui.get_combat_action(
            [(e.name, e.id) for e in alive], focus=focus)
        target = next((e for e in alive if e.id == choice), alive[focus])
        self._last_target_id = target.id
        return target

    def get_action_text(self) -> str:
        return self.ui.get_combat_text("describe what you do…")

    def adjudicate(self, state: EngineState, action_text: str, enemies):
        """The one place a fight reaches the model. Costs a call, so it only runs when
        the player actually types something."""
        enemy_block = "\n".join(
            f"- {e.id} | {e.name} | {e.hp}/{e.max_hp} HP | armor {e.armor}"
            + (f" | {', '.join(x.name for x in e.effects)}" if e.effects else "")
            for e in enemies) or "(none standing)"
        state_block = (
            f"{state.player.name}, {state.player.background or 'no background given'}\n"
            f"HP {state.hp}/{state.max_hp} | holding {state.equipped_weapon.name} | "
            f"wearing {state.equipped_armor.name}\n"
            f"Active effects: {state._effects_string()}"
        )
        scene_block = (
            f"Setting: {state.player.setting or 'grounded low fantasy'}\n"
            f"Place: {state.location} | {state._time_label()}"
            + (f" | {state.weather}" if state.weather else "")
        )
        self.ui.start_loading()
        try:
            return run_adjudication(
                self.client, action_text, state_block, enemy_block,
                state._capabilities_string(), scene_block,
                session_stats=self.session_stats)
        finally:
            self.ui.stop_loading()

    def choose_item(self, state: EngineState) -> int | None:
        usable = state.consumables
        options = [(f"{i.name} [{_consumable_effect_label(i.effect)}]", f"item_{idx}")
                   for idx, i in enumerate(usable)]
        options.append(("Cancel", "cancel"))
        item_choice = self.ui.get_combat_action(options)
        if item_choice in ("cancel", "quit", "exit", "__back__"):  # Esc = "__back__"
            return None
        try:
            return int(item_choice.split("_")[1])
        except Exception:
            return None


def _encounter_title(encounters) -> str:
    """What the fight is called: the single foe's name, or a plain count when it's a
    mixed group. The narrator's prose already set the scene."""
    if len(encounters) == 1 and encounters[0].count == 1:
        return encounters[0].name or encounters[0].enemy_type
    total = sum(max(1, e.count) for e in encounters)
    return f"{total} against you"


def run_combat_ui(ui: GameUIProtocol, state: EngineState, encounters, client=None) -> dict:
    title = _encounter_title(encounters)
    ui.add_combat_text(f"═══ COMBAT — {title} ═══", animate=True)
    ui.wait_for_text_output()

    interface = GUICombatInterface(ui, title, client)
    try:
        return run_combat(state, encounters, interface)
    finally:
        # The panel must come down even if the fight raises, or the player is left
        # staring at a dead HUD with no input box.
        ui.close_combat_panel()


# ── game thread ───────────────────────────────────────────────────────────────

def game_thread(ui: GameUIProtocol):
    init_logs()
    system_prompt = load_system_prompt()

    # First run with no key: walk the player through setup before anything else.
    if config.needs_setup():
        if not run_setup(ui, forced=True) or not ui.running:
            ui.running = False
            return

    mode, slot = opening_menu(ui)
    if mode == "quit" or not ui.running:
        ui.running = False
        return

    # Start on a clean transcript so anything shown at the menu (tutorial cards,
    # "theme set", "loading…") doesn't bleed into the game.
    ui.clear()

    # Build the client after any setup/Settings changes have been applied.
    client = config.make_client()
    current_slot = "autosave"
    if mode == "load":
        loaded = load_game(slot)
        if loaded:
            state, hot_context = loaded
            current_slot = slot
            _resume_session(ui, client, state, hot_context)
        else:
            ui.add_system("Save could not be loaded. Starting new game.")
            state, hot_context = new_game(ui, client, system_prompt)
            current_slot = _unique_slot(state.player.name) if state else "autosave"
    else:
        state, hot_context = new_game(ui, client, system_prompt)
        current_slot = _unique_slot(state.player.name) if state else "autosave"

    if state is None:
        # Character creation was quit (running=False → exit) or the opening call
        # failed (running=True → back to the opening menu, don't close the app).
        return "menu" if ui.running else None
    if not ui.running:
        return

    # Write the slot immediately so a new game shows up in Load right away.
    save_game(state, hot_context, current_slot)

    # Background journal writer ("chronicler"). Every so often a separate thread
    # writes the next journal chapter and drops it in a queue. Only the main game
    # thread ever changes game state, and it's the one that takes chapters off the
    # queue and adds them — so the two never touch the state at the same time and we
    # don't need any locking. (The threads are started with daemon=True, which just
    # means they won't keep the program running if you quit mid-write.)
    chronicle_queue: queue.Queue = queue.Queue()
    chronicle_busy = [False]

    def _drain_chronicle():
        applied = False
        while True:
            try:
                ch = chronicle_queue.get_nowait()
            except queue.Empty:
                break
            if ch.get("turn", 0) > state.session_turn:
                continue  # written from a turn that was since rewound — drop it
            state.journal.append(ch)
            applied = True
        if applied:
            save_game(state, hot_context, current_slot)

    def _maybe_chronicle(event: bool = False):
        if chronicle_busy[0]:
            return
        gap = state.session_turn - state.last_chronicle_turn
        # Never cluster entries; otherwise fire on the soft cadence, or early when
        # something noteworthy happened this turn.
        if gap < CHRONICLE_MIN_GAP or (gap < CHRONICLE_EVERY and not event):
            return
        state.last_chronicle_turn = state.session_turn  # steady cadence even if a chapter fails
        chronicle_busy[0] = True
        synopsis, recent, tone, turn = state.synopsis, list(hot_context[-12:]), state.player.tone, state.session_turn
        day = state.day

        def job():
            try:
                ch = write_journal_chapter(client, synopsis, recent, tone, turn, day,
                                           config.MODEL_SUMMARY, session_stats)
                if ch:
                    chronicle_queue.put(ch)
            finally:
                chronicle_busy[0] = False

        threading.Thread(target=job, daemon=True).start()

    # Background "world director": every so often it moves the world along while the
    # player is elsewhere — an NPC acts on a grudge, a tension builds — and only ever
    # touches things that already exist. It posts its changes to a queue the main
    # game thread applies, the same safe hand-off the journal writer uses. The player
    # sees these changes naturally next time they come up; there's no pop-up.
    world_tick_queue: queue.Queue = queue.Queue()
    world_tick_busy = [False]

    def _drain_world_tick():
        applied_any = False
        while True:
            try:
                tick = world_tick_queue.get_nowait()
            except queue.Empty:
                break
            for summary in apply_world_tick(state, tick):
                applied_any = True
                _debug_log(state.session_turn, "[world-tick]", summary)
        if applied_any:
            save_game(state, hot_context, current_slot)

    def _maybe_world_tick(event: bool = False):
        if world_tick_busy[0]:
            return
        # Nothing to advance until there are people or live quests in the world.
        if not state.npcs and not any(q.status == "active" for q in state.quests):
            return
        gap = state.session_turn - state.last_world_tick_turn
        if gap < WORLD_TICK_MIN_GAP or (gap < WORLD_TICK_EVERY and not event):
            return
        state.last_world_tick_turn = state.session_turn  # steady cadence even if it fails
        world_tick_busy[0] = True
        synopsis = state.synopsis
        facts_block = "\n".join(
            f"- {f.text}" + (f" ({f.location})" if f.location else "")
            for f in state.world_facts)
        npcs_block = "\n".join(
            f"- {r.id} | {r.name} [{r.role or 'unknown'}] | at {r.location or 'unknown'} | "
            f"disposition {r.disposition}" + (f" | {r.temperament}" if r.temperament else "")
            + (f" | {r.facts[-1]}" if r.facts else "")
            for r in state.npcs.values())
        quests_block = "\n".join(
            f"- {q.id} | {q.title}" + (f" | {q.stages[-1]}" if q.stages else "")
            for q in state.quests if q.status == "active")
        # The turning year is real to the offscreen world too.
        recent_block = (f"(It is {state.season_label()}, day {state.day}.)\n"
                        + "\n".join(hot_context[-6:]))
        fronts_block = "\n".join(
            f"- {fr.id} | {fr.title} | agenda: {fr.agenda} | steps {fr.clock}/{state.FRONT_CLIMAX}"
            + (" | AT ITS FINAL STEP — must come due or abate now"
               if fr.clock >= state.FRONT_CLIMAX else "")
            + (" | moved recently — leave it this tick"
               if state.session_turn - max(fr.created_turn, fr.last_advanced_turn)
               < state.FRONT_COOLDOWN_TURNS else "")
            + (f" | last sign: {fr.signs[-1]}" if fr.signs else "")
            for fr in state.live_fronts())

        def job():
            try:
                tick = run_world_tick(client, synopsis, facts_block, npcs_block,
                                      quests_block, recent_block, fronts_block,
                                      config.MODEL_SUMMARY, session_stats)
                if tick and tick.developments:
                    world_tick_queue.put(tick)
            finally:
                world_tick_busy[0] = False

        threading.Thread(target=job, daemon=True).start()

    # Ledger compaction ("consolidation"): same background-queue pattern. When the
    # world-fact ledger or one person's notes have grown long, a call merges the
    # OLDEST stretch into fewer lines; the engine applies it only if it genuinely
    # shrank (a compaction that loses ground truth is worse than a long ledger).
    consolidation_queue: queue.Queue = queue.Queue()
    consolidation_busy = [False]

    def _drain_consolidation():
        while True:
            try:
                kind, target, batch, merge = consolidation_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "world":
                ok = state.apply_fact_consolidation(batch, merge.merged)
            else:
                ok = state.apply_npc_consolidation(target, batch,
                                                   [m.text for m in merge.merged])
            if ok:
                _debug_log(state.session_turn, "[consolidate]",
                           f"{kind} {target or ''}: {batch} -> {len(merge.merged)}")
                save_game(state, hot_context, current_slot)

    def _maybe_consolidate():
        if consolidation_busy[0]:
            return
        if state.session_turn - state.last_consolidation_turn < CONSOLIDATE_EVERY:
            return
        # One target per pass: the world ledger first, else the longest sheet.
        if len(state.world_facts) > WORLD_FACTS_SOFT_CAP:
            kind, target, batch = "world", None, 20
            lines = [f.text + (f" (at: {f.location})" if f.location else "")
                     for f in state.world_facts[:batch]]
        else:
            rec = max(state.npcs.values(), key=lambda r: len(r.facts), default=None)
            if rec is None or len(rec.facts) <= NPC_FACTS_SOFT_CAP:
                return
            kind, target, batch = "npc", rec.id, 8
            lines = list(rec.facts[:batch])
        state.last_consolidation_turn = state.session_turn
        consolidation_busy[0] = True

        def job(kind=kind, target=target, batch=batch, lines=lines):
            try:
                merge = run_consolidation(client, lines, config.MODEL_SUMMARY,
                                          session_stats)
                if merge and merge.merged:
                    consolidation_queue.put((kind, target, batch, merge))
            finally:
                consolidation_busy[0] = False

        threading.Thread(target=job, daemon=True).start()

    # /undo & /retry rewind exactly one turn: the save-dict snapshot taken just
    # before the last LLM turn, restored through the same loader saves use.
    turn_snapshot = None
    last_turn_input = ""

    # Prose log writes (region/NPC/world .md files) are deferred one turn so a
    # rewound turn leaves no ghost text behind for retrieval to dig back up. A
    # turn's logs commit when it demonstrably survived: the next action starts,
    # the session ends, or the player jumps to another save.
    pending_logs: list[tuple] = []

    def _commit_logs():
        while pending_logs:
            response, snapshot = pending_logs.pop(0)
            process_response(response, snapshot)  # fast file I/O; done inline so
            # the files are complete before the next turn's retrieval reads them

    def _switch_slot(slot) -> None:
        """Jump to another save mid-session (pause menu Load / the /load command).
        The current timeline is committed and saved first — it happened."""
        nonlocal state, hot_context, current_slot, turn_snapshot
        _commit_logs()
        save_game(state, hot_context, current_slot)
        loaded = load_game(slot)
        if loaded is None:
            ui.add_system("That save couldn't be loaded.")
            return
        state, hot_context = loaded
        current_slot = slot
        turn_snapshot = None  # can't rewind across timelines
        ui.clear()
        _resume_session(ui, client, state, hot_context)

    # main loop
    while ui.running:
        player_input = ui.get_input()
        if not ui.running:
            break

        _drain_chronicle()   # fold in any chapter the chronicler finished
        _drain_world_tick()  # fold in any offscreen developments the director made
        _drain_consolidation()  # fold in any finished ledger compaction

        # Esc during play opens the pause menu rather than quitting.
        if player_input == PAUSE_SENTINEL:
            action = pause_menu(ui, state)
            if action == "quit":
                _commit_logs()
                _save_and_quit(ui, state, hot_context, current_slot)
                break
            if action == "menu":
                _commit_logs()
                _save_to_menu(ui, state, hot_context, current_slot)
                return "menu"  # back to the opening menu, session intact
            if isinstance(action, tuple) and action[0] == "load":
                _switch_slot(action[1])
            continue

        if player_input.lower() in ("quit", "exit", "/quit", "/exit"):
            _commit_logs()
            _save_and_quit(ui, state, hot_context, current_slot)
            break

        # If set, pins the beat for this turn instead of guessing it from the words.
        forced_beat = None

        # EVERY command starts with "/", so ordinary prose ("I check the inventory")
        # can never trip a read-out. Non-slash input always becomes an LLM turn.
        if player_input.startswith("/"):
            cmd = player_input[1:].strip()
            low = cmd.lower()
            first = low.split()[:1]
            # /undo rewinds the last turn; /retry rewinds it AND replays the same
            # input (falls through to the turn handler like /use does).
            if first in (["undo"], ["retry"]):
                ui.add_player_input(player_input)
                if turn_snapshot is None:
                    ui.add_system("Nothing to rewind — no turn taken yet.")
                    continue
                # Discard everything computed from the turn being rewound — queued
                # journal chapters / world ticks AND its uncommitted prose logs —
                # so an undone event can't resurface anywhere.
                for bg_queue in (chronicle_queue, world_tick_queue, consolidation_queue):
                    while True:
                        try:
                            bg_queue.get_nowait()
                        except queue.Empty:
                            break
                pending_logs.clear()
                state, hot_context = state_from_dict(turn_snapshot)
                _refresh_ui(ui, state)
                if first == ["undo"]:
                    turn_snapshot = None  # single-level: can't rewind past this
                    save_game(state, hot_context, current_slot)
                    ui.add_system("Rewound — the last turn never happened.")
                    continue
                player_input = last_turn_input
                ui.add_system("Rewound — trying that again…", instant=True)
            elif first == ["save"]:
                ui.add_player_input(player_input)
                name = cmd[len("save"):].strip() or f"{state.player.name} turn {state.session_turn}"
                slot = _unique_slot(name)
                save_game(state, hot_context, slot)
                ui.add_system(f"Save state written: '{slot}'. "
                              f"(Autosave continues on '{current_slot}'.)")
                continue
            # /use of a *narrative* item plays as a real turn (the LLM narrates it),
            # so it falls through to the turn handler below instead of continuing.
            elif first == ["use"]:
                result = handle_local_command(cmd, state)
                if result is PLAY_AS_ACTION:
                    player_input = cmd  # e.g. "use the torch" -> played as an action
                    forced_beat = "item"  # give item use its own director's note
                else:
                    ui.add_player_input(player_input)
                    ui.add_system(result if isinstance(result, str) else "Nothing happens.")
                    continue
            else:
                ui.add_player_input(player_input)
                if low in ("settings", "options", "config"):
                    settings_menu(ui)
                elif first in (["find"], ["search"]):
                    # Routed here (not handle_local_command) so the search can
                    # also see the recent turns, not just durable memory.
                    result = format_search(state, cmd.partition(" ")[2], hot_context)
                    title, _, body = result.partition("\n")
                    ui.add_panel(title, body)
                elif low == "sheet export":
                    path = export_character(state)
                    ui.add_system(f"Character sheet written to:\n{path}\n"
                                  "Start a new game and choose \"Import a sheet\" to bring "
                                  "this character into another campaign.")
                elif low in ("sheet", "character", "char"):
                    ui.add_panel("Character sheet", format_character_sheet(state))
                    ui.add_system("(/sheet export writes this to a file you can "
                                  "import in a new game.)", instant=True)
                elif low in ("load", "loadgame"):
                    saves = list_saves()
                    if not saves:
                        ui.add_system("No saves yet.")
                    else:
                        slot = _choose_save(ui, saves)
                        if slot:
                            _switch_slot(slot)
                elif first in (["threads"], ["thread"], ["undertakings"]):
                    # Longer undertakings in motion (the Director's threads):
                    # list them plainly, or drop one so nothing can trap the
                    # player in a shape they've lost interest in.
                    parts = cmd.split()
                    if len(parts) >= 2 and parts[1].lower() == "drop":
                        try:
                            idx = int(parts[2]) - 1 if len(parts) >= 3 else -1
                        except ValueError:
                            idx = -1
                        if 0 <= idx < len(state.threads):
                            dropped = state.threads.pop(idx)
                            ui.add_system("✦ Let go — "
                                          f"{dropped.procedure_id.replace('-', ' ')}. "
                                          "The world won't hold it against you.")
                        else:
                            ui.add_system("No such undertaking — /threads lists "
                                          "them by number.")
                    else:
                        rows = director.describe_threads(state)
                        if rows:
                            body = "\n".join(f"{i}. {r}" for i, r in enumerate(rows, 1))
                            body += "\n(/threads drop <number> abandons one)"
                            ui.add_panel("Undertakings", body)
                        else:
                            ui.add_panel("Undertakings",
                                         "Nothing long-running is in motion. Take on "
                                         "something that can't be done in a day — an "
                                         "apprenticeship, a job, a mystery — and it "
                                         "will be tracked here.")
                elif low in ("theme", "themes"):
                    _theme_picker(ui)
                elif low in ("journal", "diary", "journey"):
                    journal_menu(ui, state)
                elif low in ("tutorial", "tutorials", "howto", "how to play"):
                    show_tutorial(ui)
                elif low in ("help", "commands", "?", ""):
                    ui.add_panel("Commands", COMMANDS_HELP)
                else:
                    result = handle_local_command(cmd, state)
                    if isinstance(result, str):
                        if "\n" in result:  # multi-line read-outs get a card
                            title, _, body = result.partition("\n")
                            ui.add_panel(title, body)
                        else:
                            ui.add_system(result)
                    else:
                        ui.add_system(f"Unknown command: /{cmd}. Type /help for the list.")
                continue

        ui.add_player_input(player_input)

        # A new action means the previous turn survived — its prose can be logged.
        _commit_logs()

        # Snapshot the world as it stands, so /undo and /retry can rewind this turn
        # (taken before the roll-up below, so a rewind restores the synopsis too).
        turn_snapshot = _state_to_dict(state, hot_context)
        last_turn_input = player_input

        # Once the recent-turn history gets long, roll the oldest turns up into the
        # running "story so far" summary and keep a good number of recent turns in
        # full. Recent turns kept word-for-word matter most for keeping the story
        # straight, and the extra text is cheap on a small model.
        if len(hot_context) > 16:
            evicted = hot_context[:6]
            state.synopsis = update_synopsis(client, state.synopsis, evicted, config.MODEL_SUMMARY, session_stats)
            hot_context = hot_context[6:]
            # If the synopsis has outgrown its budget, seal that stretch into an
            # immutable arc instead of re-compressing it forever (which is how early
            # detail used to bleed away). The sealed text stays searchable; a short
            # bridge carries the open threads into the next stretch. Deliberately
            # silent: this is memory housekeeping, and the player already has journal
            # chapters as their chapter concept — a second set of titles would only
            # muddy that.
            maybe_seal_arc(client, state, config.MODEL_SUMMARY, session_stats)

        ui.start_loading()

        # The Director's first pass. A free pre-check keeps ordinary turns
        # single-call; only when the player's words hit a procedure's cues (or a
        # running thread has momentum) does the small manifest call run to judge
        # which thread this turn touches and whether a step finished. The engine
        # then moves the pointers itself, validated — the model only ever picks
        # from ids it was shown.
        procedures = director.load_procedures()
        outcome, threads_before = None, None
        run_pass, openable = director.manifest_gate(state, player_input, procedures)
        if run_pass:
            threads_before = copy.deepcopy(state.threads)
            manifest = run_manifest(client, state, hot_context, player_input,
                                    openable, procedures, config.MODEL_NARRATIVE,
                                    session_stats)
            if manifest is not None:
                allowed = {t.procedure_id for t in state.threads} | set(openable)
                thread_id = manifest.thread if manifest.thread in allowed else None
                outcome = director.apply_manifest(state, thread_id,
                                                  manifest.completed_stages,
                                                  manifest.abandoned, procedures)
        situation = forced_beat or classify_situation(player_input, state)
        plan = director.build_turn_plan(state, player_input, situation, outcome,
                                        procedures)

        # Stream the narrative: the first delta swaps the spinner for live text;
        # the (invisible) state JSON streams after the prose. _call_turn retries a
        # failed call and reports in-game, so a hiccup never ends the session.
        response, streamed = _call_turn(ui, client, system_prompt, state,
                                        hot_context[-10:], player_input,
                                        force_situation=situation,
                                        director_plan=plan)
        if response is None:
            # The turn never happened, so neither did the manifest's ledger moves.
            if threads_before is not None:
                state.threads = threads_before
            continue  # already reported; the player can just try again
        # Record which rolled seeds the response actually used (before apply, so a
        # "new NPC" is judged against the registry as the seed saw it).
        director.commit_plan(state, plan, response.state_changes)
        ui.stop_loading()  # no-op if a delta already cleared it
        _land_turn(ui, state, response, streamed, pending_logs, player_input)
        _announce_threads(ui, outcome)

        # Record the turn in memory BEFORE resolving any combat it triggered, so the
        # transcript stays chronological and a defeat aftermath can see this turn.
        hot_context.append(
            f"[Turn {state.session_turn}] Player: {player_input} | {response.narrative}"
        )

        if response.state_changes.combat_triggered and response.state_changes.encounters:
            combat_result = run_combat_ui(ui, state, response.state_changes.encounters, client)
            _debug_log(state.session_turn, "[combat]", f"Result: {combat_result['result']} | {', '.join(combat_result['log'])}")
            if combat_result["result"] == "defeat":
                _handle_defeat(ui, client, system_prompt, state, hot_context,
                               current_slot, pending_logs)
            else:
                # Record the dice log first so the aftermath beat can see how it went,
                # then narrate the close (spoils, consequence) instead of just returning.
                hot_context.append(f"[Combat] {', '.join(combat_result['log'])}")
                _handle_combat_aftermath(ui, client, system_prompt, state, hot_context,
                                         current_slot, combat_result["result"], pending_logs)
            _refresh_ui(ui, state)  # HP/gear may have changed in the fight

        # Autosave to the active slot so a crash or close never loses a turn.
        save_game(state, hot_context, current_slot)

        # Maybe kick off a background journal chapter for the recent arc — sooner
        # when something noteworthy landed this turn (a new place, a quest beat, a fight).
        sc = response.state_changes
        significant_event = bool(
            sc.location_is_new
            or sc.quest_added
            or (sc.quest_updated and sc.quest_updated.status in ("completed", "failed"))
            or sc.combat_triggered
        )
        _maybe_chronicle(event=significant_event)
        # Let the world move when time passes (travel, rest) or on the soft cadence.
        _maybe_world_tick(event=sc.action_type in ("medium", "long") or bool(sc.set_time_of_day))
        _maybe_consolidate()

    # Session over. The quit-word path committed already; this covers the app
    # being closed directly — the final turn is in the autosave, so it happened.
    _commit_logs()


# ── new game ──────────────────────────────────────────────────────────────────

def new_game(ui: GameUIProtocol, client, system_prompt) -> tuple:
    global session_stats
    session_stats = SessionStats()
    _debug_log_clear()

    ui.add_system("Welcome. (New here? Type /tutorial any time for a quick tour.)\n")

    # Character creation is one modal form. Bundled starter sheets and the player's
    # own exports are pre-parsed and offered inside it (pick one to load into the
    # editable fields); the form also resolves an import path-or-paste inline. Every
    # path — blank, template, import — returns ONE thing: a character-sheet dict, so
    # the logic below is shared. The WORLD never carries over; only the character
    # does. Imported/starter identity, voice, stats, and gear apply via the sheet.
    def _parse_file(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return parse_character_sheet(f.read())
        except OSError:
            return None

    templates = [(t["name"], s) for t in list_templates()
                 if (s := _parse_file(t["path"]))]
    templates += [(f"{c['name']} (your export)", s) for c in list_characters()
                  if (s := _parse_file(c["path"]))]

    result = ui.show_new_game_form(templates, load_sheet_source)
    if not result or not ui.running:
        return None, None
    sheet = result["sheet"]
    setting = (result.get("setting") or "").strip()

    name = (sheet.get("name") or "").strip() or "Wanderer"
    ui.add_player_input(name)
    background = sheet.get("background") or "unknown wanderer, generate something fitting the world"
    if sheet.get("deeds"):
        # Deeds ride along as backstory the narrator sees every turn — the past
        # colors the new world without importing any of it.
        background += (" Marks of an earlier tale: "
                       + "; ".join(sheet["deeds"][:6]) + ".")
    tone = sheet.get("tone") or "no preference — use your strongest, most fitting voice"

    # Only STRUCTURED gear/coin already in state should stop the seed from issuing
    # its own — and independently, so setting just a purse doesn't suppress gear the
    # player *described* in their background (that route still works: no structured
    # item means the narrator outfits them from the prose as usual). Max HP isn't
    # kit, so it gates nothing here.
    has_gear = bool(sheet.get("weapons") or sheet.get("armor")
                    or sheet.get("consumables") or sheet.get("trinkets"))
    has_coin = sheet.get("coin") is not None
    if sheet.get("deeds") or has_gear:
        ui.add_system(f"{name} steps out of an earlier tale — their past comes with them.")

    player = PlayerCharacter(name=name, background=background, tone=tone, setting=setting)
    state = EngineState(player=player)
    # Start somewhere in the turning year - not every story opens in spring.
    state.season_offset = random.randrange(state.YEAR_DAYS)
    state.apply_character_sheet(sheet)
    hot_context = []

    ui.set_context(name, [], [], [])
    ui.add_system("Generating world...")

    seed_text = SEED_INSTRUCTION
    if has_gear:
        seed_text += (" The player already carries gear from an earlier tale (in "
                      "engine state) — do NOT issue new starting gear; let what they "
                      "carry and the marks of their past color the scene.")
    if has_coin:
        seed_text += (" The player already has a purse (in engine state) — do NOT "
                      "grant additional starting coin.")

    # Stream the opening scene live — it's the first impression, so don't make the
    # player wait on a blank spinner for the whole thing. If the call fails, the
    # character is NOT lost: offer to try again with the same answers.
    while True:
        ui.start_loading()
        seed_response, streamed = _call_turn(ui, client, system_prompt, state, [],
                                             seed_text, force_situation="opening")
        ui.stop_loading()
        if seed_response is not None:
            break
        choice = ui.show_menu(
            "The opening couldn't be written",
            [("Try again", "retry"), ("Back to main menu", "__back__")],
            subtitle="Your character is kept — nothing you entered is lost.")
        if choice != "retry" or not ui.running:
            return None, None
    state.apply_state_changes(seed_response.state_changes)
    write_world_seed(seed_response.narrative, state)
    snapshot = {
        "session_turn": state.session_turn,
        "location": state.location,
        "time_label": state._time_label(),
    }
    threading.Thread(target=process_response, args=(seed_response, snapshot), daemon=True).start()

    _refresh_ui(ui, state)
    if streamed[0]:
        ui.end_narrative_stream(seed_response.narrative, area_intro=True)
    else:
        ui.add_narrative(seed_response.narrative, area_intro=True)
    hot_context.append(f"[Scene]: {seed_response.narrative}")

    return state, hot_context
