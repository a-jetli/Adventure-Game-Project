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

import os
import random
import threading
import time
from game import config
from game.api_errors import retryable, retry_delay, failure_message
from game.engine import EngineState, PlayerCharacter, DEFAULT_SETTING, DEFAULT_TONE
from game.identity import normalize_alias
from game.stats import SessionStats
from game import logs   # for the live data-root paths (GAME_DATA_DIR-aware)
from game.logs import (
    init_logs, load_game, _state_to_dict, state_from_dict,
    list_saves, delete_save,
    format_character_sheet,
)
from game.uikit import PAUSE_SENTINEL, GameUIProtocol
from game.uikit import CallControl
from types import SimpleNamespace
from game.combat import CombatInterface, run_combat
from game.game_logic import (
    handle_local_command, call_llm, load_system_prompt,
    format_inventory_display, SEED_INSTRUCTION, _disposition_word,
    run_adjudication, classify_situation, looks_to_send, format_journal,
    PLAY_AS_ACTION,
)
from game.memory import CampaignStore, MemoryValidationError
from game.schema import LLMResponse, NarratorMemoryProposals
from game.session import GameSession

# Optional debug/judging tooling (see the top-level debugging/ package). Imported
# defensively so game/ stays self-contained and runnable if debugging/ is stripped:
# a null stand-in makes every trace call a no-op in that case.
try:
    from debugging import trace
except ImportError:
    class _NoTrace:
        def active(self):
            return False

        def __getattr__(self, _):
            return lambda *a, **k: None
    trace = _NoTrace()


session_stats = SessionStats(durable=True)

def _trace_path(slot: str) -> str:
    """Per-slot trace file for a logged save, namespaced by slot so no cross-save bleed."""
    return os.path.join(logs.DIAGNOSTICS_DIR, "traces", logs._slugify(slot) + ".md")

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
    for src, edges in state.location_graph.items():
        places.add(src)
        places.update(edges.values())
    places.discard("unknown")
    places.discard("")
    return sorted(p for p in places if p)


def _entity_info_for_ui(state: EngineState, store=None) -> dict[str, str]:
    """Inspect descriptions from saved engine records plus player-known world facts."""
    info: dict[str, str] = {}

    if state.player.name:
        info[state.player.name] = f"{state.player.name}\nYou — {state.player.background}"

    for rec in state.npcs.values():
        if not rec.name:
            continue
        tags = [t for t in (rec.role, rec.temperament, _disposition_word(rec.disposition)) if t]
        head = f"{rec.name} — {', '.join(tags)}" if tags else rec.name
        body = []
        if rec.description:
            body.append(rec.description)
        if rec.location:
            body.append(f"Last known at {rec.location}.")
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
        info[place] = place + ("\n" + "\n".join(lines) if lines else "")

    for w in state.weapons:
        info[w.name] = w.label + (f"\n{w.description}" if w.description else "")
    for a in state.armor:
        info[a.name] = a.label + (f"\n{a.description}" if a.description else "")
    for c in state.consumables:
        tag = f" ({c.effect})" if c.effect else ""
        info[c.name] = f"{c.name}{tag}" + (f"\n{c.description}" if c.description else "")
    for t in state.trinkets:
        info[t.name] = t.name + (f"\n{t.description}" if t.description else "")

    if store is not None:
        facts = store.known_facts()
        targets = [
            (rec.name, _resolve_npc_entity(store, rec))
            for rec in state.npcs.values() if rec.name
        ] + [
            (name, store.resolve_alias(name, kind="location"))
            for name in _known_places(state)
        ]
        for name, entity_id in targets:
            if not entity_id or name not in info:
                continue
            notes = [f for f in facts if f["subject_id"] == entity_id][:2]
            if notes:
                info[name] += "\n" + "\n".join(
                    f["text"] + (" [disputed]" if f["status"] == "disputed" else "")
                    for f in notes
                )
    return info


def _resolve_npc_entity(store, rec) -> str | None:
    return (
        store.resolve_alias(rec.id, kind="person")
        or store.resolve_alias(rec.name, kind="person")
    )


def _npc_aliases_for_ui(state: EngineState, store=None) -> dict[str, str]:
    """Map unique saved NPC aliases to canonical names without guessing collisions."""
    taken = {
        normalize_alias(name)
        for name in (
            [state.player.name]
            + _known_places(state)
            + _all_items_for_ui(state)
            + _known_npcs_for_ui(state)
        )
        if name
    }
    owners = {}
    for rec in state.npcs.values():
        for alias in rec.aliases:
            key = normalize_alias(alias)
            if len(key) >= 3 and key not in taken:
                owners[key] = rec if owners.get(key, rec) is rec else None

    aliases = {}
    for key, rec in owners.items():
        if rec is None or not rec.name:
            continue
        if store is not None and store.resolve_alias(key) != _resolve_npc_entity(store, rec):
            continue
        aliases[key] = rec.name
    return aliases


def _refresh_ui(ui: GameUIProtocol, state: EngineState, store=None):
    """Push current engine state into the highlight context, the entity detail
    (a hover tooltip in pygame, the Inspect card in Textual), and the persistent
    status bar. Called whenever state changes."""
    ui.set_context(
        state.player.name,
        _known_places(state),
        _all_items_for_ui(state),
        _known_npcs_for_ui(state),
        info=_entity_info_for_ui(state, store),
    )
    if hasattr(ui, "set_npc_aliases"):
        ui.set_npc_aliases(_npc_aliases_for_ui(state, store))
    ui.set_status(
        state.hp, state.max_hp, state.location, state._time_label(),
        state.equipped_weapon.name, state.equipped_armor.name,
    )
    # Active objectives for the sidebar quest card.
    ui.set_quests([
        (q.title, (q.stages[-1] if q.stages else q.description))
        for q in state.quests if q.status == "active"
    ])
    # The sidebar scene: day/weather/purse plus who's here and the ways out.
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
        ))


# ── local commands ────────────────────────────────────────────────────────────

def _run_local_mutation(
    ui: GameUIProtocol, state: EngineState, session: GameSession,
    player_input: str, cmd: str,
):
    """Run mechanical /use and /equip commands with immediate save and rollback."""
    before = _state_to_dict(state, [])
    result = handle_local_command(cmd, state, session.store)
    if result is PLAY_AS_ACTION:
        return PLAY_AS_ACTION
    ui.add_player_input(player_input)
    if _state_to_dict(state, []) != before:
        try:
            session.save()
        except Exception:
            _restore_state(state, before)
            _refresh_ui(ui, state, session.store)
            ui.add_system("The change could not be saved, so it was rolled back.")
            return None
        _refresh_ui(ui, state, session.store)
    ui.add_system(result if isinstance(result, str) else "Nothing happens.")
    return None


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
    if not os.path.exists(logs._slot_path(base)):
        return base
    n = 2
    while os.path.exists(logs._slot_path(f"{base} {n}")):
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
            "provider. Your key is saved in a local .env file and sent to your "
            "chosen provider to authenticate requests."
        )
    preset_key = ui.show_menu(
        "Choose a provider",
        [(p["label"], k) for k, p in config.PROVIDER_PRESETS.items()] + [("Cancel", "__cancel__")],
        subtitle="Sets the endpoint and default models. You'll enter your key next.",
    )
    if preset_key in ("__cancel__", "__back__", "quit", "exit", "") or not ui.running:
        return not config.needs_setup()
    preset = config.PROVIDER_PRESETS[preset_key]

    key = ui.read_api_key()
    if key is None or not ui.running:
        return not config.needs_setup()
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
    "  /quests · /rumors · /people · /chronicle · /journal\n"
    "Do things:\n"
    "  /use [item] · /equip [item] · /read [doc] · /save [name]\n"
    "Other:\n"
    "  /sheet · /load · /tutorial · /settings · /theme · /help · /quit\n"
    "While thinking: read-only commands still work; /cancel stops the request.\n"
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
        "The Your story screen has free-text fields for name, background, setting,\n"
        "tone, and extra notes. All are optional. Gray examples aren't submitted.\n"
        "A blank setting means medieval fantasy. No class or preset character is chosen."
    )),
    ("Reading the screen", (
        "Top bar: your HP, where you are, the day and hour, your purse, and your gear\n"
        "— always visible.\n"
        "The right sidebar: World shows the place, time, and weather. Inspect sits\n"
        "just below it, followed by who's here, the ways out,\n"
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
        "  /time       day, hour & season        /weather    the sky right now\n"
        "  /location   where you are             /quests     your active objectives\n"
        "  /rumors     talk you've heard — some of it true   /read [doc]  reread any\n"
        "              letter, notice, or paper you carry\n"
        "Act on your gear:   /use [item]    ·    /equip [item]"
    )),
    ("Saves", (
        "The game autosaves every turn. /save [name] writes an extra campaign copy,\n"
        "and /load jumps to any save mid-game."
    )),
    ("Your character", (
        "The Your story screen lets you start from scratch\n"
        "with your own name, background, setting, tone, and notes. Describe any\n"
        "starting gear in your background. There's no class picker or sheet import.\n"
        "You also earn things by playing — a skill you've honed, a reputation you've\n"
        "picked up, or a mark a bad beating left on you. They come from what you\n"
        "actually did, colour how the story treats you, and are never announced.\n"
        "The world can also hang temporary things on you — a fever, a curse, a\n"
        "blessing with one use in it. /hp shows what's riding on you; the story\n"
        "clears it when it's spent, cured, or lifted.\n"
        "/sheet shows your current character without exporting a file."
    )),
    ("Settings & control", (
        "Esc pauses the game (Resume / Load a save / Settings / Save & main menu /\n"
        "Save & quit) and backs you out of any menu.\n"
        "  /settings   provider, theme, text speed\n"
        "  /theme      choose a color theme\n"
        "  /help       the short command list      /quit   save and exit\n"
        "Up/Down arrows in the input box recall what you typed before.\n"
        "In a fight you get buttons: Attack, Act, Brace, Use Item, Flee. Each enemy\n"
        "shows what it's about to do, and the engine always does exactly that, so a\n"
        "wind-up is your cue to brace or to kill it first. Act lets you type anything\n"
        "at all: a trick, a threat, a working, or giving up. It has to be something you could\n"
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


def _apply_theme(ui: GameUIProtocol, key: str) -> None:
    """Set a theme live and persist it. Shared by the picker and `/theme <name>`."""
    from game import palette
    ui.set_theme(key)
    ui.rehighlight_all()  # recolour accents on text already on screen
    config.write_env({"UI_THEME": key})
    ui.add_system(f"Theme set to {palette.THEME_LABELS[key]}.")


def _resolve_theme(arg: str) -> str | None:
    """Map a typed theme name to a theme key: an exact key, else a case-insensitive
    prefix of the key or a word in its label ("light", "daybook", "neon" all resolve).
    Returns None when nothing matches. First match wins on an ambiguous prefix."""
    from game import palette
    a = (arg or "").strip().lower()
    if not a:
        return None
    if a in palette.THEMES:
        return a
    for k, label in palette.THEME_LABELS.items():
        if k.startswith(a) or label.lower().startswith(a) or a in label.lower():
            return k
    return None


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
        _apply_theme(ui, choice)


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


def _read_only_commands(state, store=None):
    saved = store.load_state() if store else None
    snapshot, _ = state_from_dict(saved or _state_to_dict(state, []))
    facts = tuple(store.known_facts()) if store else ()
    identities = {}
    if store:
        for npc in snapshot.npcs.values():
            for name in (npc.id, npc.name):
                identities[name] = store.resolve_alias(name, kind="person")
    view = SimpleNamespace(known_facts=lambda: facts,
                           resolve_alias=lambda name, **_: identities.get(name))
    allowed = {"inventory", "inv", "i", "hp", "health", "status", "conditions",
               "time", "clock", "day", "season", "weather", "sky", "coin", "purse",
               "money", "gold", "location", "where", "map", "paths", "quests", "quest",
               "questlog", "people", "who", "npcs", "chronicle", "world", "facts",
               "history", "rumors", "rumor", "talk", "read"}
    def read(cmd):
        word = cmd.strip().lower().split(maxsplit=1)[0] if cmd.strip() else "help"
        if word in {"help", "commands", "?"}:
            return COMMANDS_HELP + "\nWhile thinking: read-only commands or /cancel."
        if word in {"sheet", "character", "char"}:
            return format_character_sheet(snapshot, facts)
        return handle_local_command(cmd, snapshot, view) if word in allowed else None
    return read


def _call_turn(ui, client, system_prompt, state, prompt_text, **kwargs):
    control = CallControl()
    store = kwargs.pop("store", None)
    begin = getattr(ui, "begin_call", None)
    if begin:
        begin(control, _read_only_commands(state, store))
    try:
        return _call_turn_impl(ui, client, system_prompt, state, prompt_text,
                               control=control, **kwargs)
    finally:
        end = getattr(ui, "end_call", None)
        if end:
            end(control)


def _call_turn_impl(ui: GameUIProtocol, client, system_prompt, state,
               prompt_text, force_situation=None, attempts=2,
               context=None, allow_context_request=True, stream=True,
               prioritize_retrieved=False, deadline=None, control=None):
    """One narrative turn against the model, with retry and graceful failure — an
    API hiccup must never unwind the worker and close the game. Streams via
    _streaming_sink; if an error lands mid-stream the partial block is closed so
    the typewriter can't hang. Returns (response, streamed); response is None only
    after every attempt failed, with the player already told in-game."""
    deadline = deadline if deadline is not None else time.monotonic() + config.TURN_WAIT_SECONDS
    last_error = TimeoutError("narrator wait limit exceeded")
    for attempt in range(min(attempts, 2)):
        if time.monotonic() >= deadline or not getattr(ui, "running", True):
            break
        on_delta, streamed = _streaming_sink(ui)
        def relay(text, _sink=on_delta):
            if not getattr(ui, "running", True):
                raise InterruptedError("game closed")
            _sink(text)

        try:
            control.check()
            response = call_llm(client, system_prompt, state, prompt_text,
                                config.MODEL_NARRATIVE, session_stats,
                                force_situation=force_situation,
                                on_delta=relay if stream else None,
                                context=context,
                                allow_context_request=allow_context_request,
                                prioritize_retrieved=prioritize_retrieved,
                                deadline=deadline, control=control)
            control.check()
            return response, streamed
        except Exception as exc:
            last_error = exc
            if streamed[0]:
                discard = getattr(ui, "discard_narrative_stream", None)
                if discard:
                    discard()
                else:
                    ui.end_narrative_stream("")
            if control.cancelled.is_set() or attempt + 1 >= min(attempts, 2) or not retryable(exc):
                break
            delay = retry_delay(exc)
            if delay > 10 or time.monotonic() + delay >= deadline:
                break  # Never retry sooner than the provider requested.
            ui.add_system("Temporary connection trouble. Trying once more...", instant=True)
            if control.cancelled.wait(delay):
                break
            ui.start_loading()
    ui.stop_loading()
    if getattr(ui, "running", True):
        message = ("Cancelled. Nothing from this request was applied." if control.cancelled.is_set()
                   else failure_message(last_error))
        ui.add_system(message + " Your input is kept; edit or send it again.")
        restore = getattr(ui, "restore_input", None)
        if restore and force_situation not in {"opening", "aftermath", "defeat"}:
            restore(prompt_text)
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


def _combine_memory_proposals(*groups) -> NarratorMemoryProposals:
    return NarratorMemoryProposals(
        new_entities=[item for group in groups for item in group.new_entities],
        aliases=[item for group in groups for item in group.aliases],
        facts=[item for group in groups for item in group.facts],
        hooks=[item for group in groups for item in group.hooks],
        relations=[item for group in groups for item in group.relations],
    )


def _restore_state(state: EngineState, snapshot: dict) -> None:
    restored, _ = state_from_dict(snapshot)
    state.__dict__.clear()
    state.__dict__.update(restored.__dict__)


def _land_turn(ui: GameUIProtocol, state, response, streamed, debug_label: str,
               counts_as_turn: bool = True) -> None:
    """Everything a surviving narrative response does to the world and the
    screen, in the one right order: apply the state changes, refresh the UI,
    close the stream (or render whole), banner any quest movement, debug-log,
    and queue the deferred prose log. Shared by the main turn loop and both
    combat epilogues; callers keep their own hot-context line and save call,
    because those genuinely differ per path."""
    conditions_before = {c.name: c for c in state.conditions}
    state.apply_state_changes(response.state_changes, counts_as_turn=counts_as_turn)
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


def _resume_session(ui: GameUIProtocol, client, state, recent_transcript, store=None):
    """Show current state and the last saved turn without another model call."""
    _refresh_ui(ui, state, store)
    ui.add_system(f"Welcome back, {state.player.name}. Day {state.day}, "
                  f"turn {state.session_turn}.", instant=True)
    ui.add_system(f"Location: {state.location} | HP: {state.hp}/{state.max_hp}", instant=True)
    inv = format_inventory_display(state)
    inv_title, _, inv_body = inv.partition("\n")
    ui.add_panel(inv_title, inv_body)
    journal = format_journal(store, limit=6) if store else ""
    if journal:
        ui.add_panel("Recently", journal)
    if recent_transcript:
        ui.add_system("Last completed turn:", instant=True)
        ui.add_narrative(recent_transcript[-1], instant=True)


_AFTERMATH_PROMPTS = {
    "victory": "[The fight is over. You came out on top. Narrate the aftermath and "
               "any spoils. If anyone broke or surrendered, say where that left them.]",
    "fled": "[You broke off the fight and got clear. Narrate the aftermath and what "
            "the combat log shows changed. Do not invent an additional injury "
            "or lost possession merely because you fled.]",
    # Nobody died: they broke. The interesting part is what's left standing there,
    # and that's the player's call to make, not the narrator's.
    "routed": "[Their nerve went and the fight ended without you killing anyone. "
              "Narrate the aftermath: who ran, and who is still here with their hands "
              "open. Leave what happens to them in the player's hands. Do not decide "
              "it for them.]",
    "yielded": "[You gave up the fight and they let you live. Narrate what the winners "
               "do now. Leave the player's response to the player.]",
    "defeat": "[You were defeated. Narrate the aftermath.]",
}
_BEATING_NOTE = (" It was a beating, not a killing: nobody died, anyone down is out "
                 "cold, and a loss means knocked down, not left for dead.")
_INJURY_NOTE = " The fight left them injured: name the injury in `condition`."


def _handle_combat_aftermath(ui: GameUIProtocol, client, system_prompt, state, result,
                             context, session, stakes: str = "lethal",
                             injured: bool = False):
    """Every fight gets a short closing beat, so a result isn't just a dice log handed
    back: spoils land, a notable outcome is recorded, the scene settles. A defeat is a
    setback, not a Game Over: the player survives at a sliver of HP and the narrator
    says what it cost. The combat log line is already in the turn's transcript block,
    so the narrator can see who went down, who ran, and who gave up.

    Python decides whether the fight left an injury and how long it lasts; the reply
    only names it, and a plain name stands in when it doesn't."""
    defeat = result == "defeat"
    if defeat:
        state.hp = max(1, state.max_hp // 5)
        if stakes == "lethal":
            # Surviving a killing fight leaves something permanent; the narrator names
            # the mark on the next turn.
            state.request_advancement("wound")
        _refresh_ui(ui, state)
    prompt = _AFTERMATH_PROMPTS.get(result, _AFTERMATH_PROMPTS["victory"])
    prompt = prompt[:-1] + (_BEATING_NOTE if stakes == "beating" else "") \
        + (_INJURY_NOTE if injured else "") + "]"
    situation = "defeat" if defeat else "aftermath"

    def finish(text="", proposals=None, grant=None):
        if injured:
            cond = state.injure(stakes, grant.name if grant else "",
                                grant.description if grant else "")
            if cond is not None:
                ui.add_system(f"✦ Something rides on you now — {cond.name} (/hp shows it)")
            _refresh_ui(ui, state)
        return text, proposals or NarratorMemoryProposals()

    ui.start_loading()
    aftermath, streamed = _call_turn(ui, client, system_prompt, state, prompt,
                                     force_situation=situation, context=context,
                                     allow_context_request=False, store=session.store)
    ui.stop_loading()
    if aftermath is None:
        if defeat:
            ui.add_combat_text("Beaten down, you somehow get back up." if stakes == "beating"
                               else "Beaten down and bleeding, you somehow cling to life.")
        return finish()
    if aftermath.context_request is not None:
        return finish()
    try:
        session.prepare_memory(aftermath.memory_proposals)
    except MemoryValidationError:
        if streamed[0]:
            ui.discard_narrative_stream()
        ui.add_system("The aftermath contained invalid memory links and was discarded.")
        return finish()
    grant = aftermath.state_changes.condition if injured else None
    if grant is not None:
        aftermath.state_changes.condition = None  # landed below as the injury
    before = _state_to_dict(state, [])
    try:
        _land_turn(ui, state, aftermath, streamed, f"[{situation}]", counts_as_turn=False)
    except ValueError:
        _restore_state(state, before)
        if streamed[0]:
            ui.discard_narrative_stream()
        _refresh_ui(ui, state)
        ui.add_system("The aftermath's proposed changes were rejected; the combat result is kept.")
        return finish()
    trace.turn(state, "[defeat aftermath]" if defeat else "[combat aftermath]", situation,
               aftermath, stats=session_stats)
    return finish(aftermath.narrative, aftermath.memory_proposals, grant)


def pause_menu(ui: GameUIProtocol, state: EngineState):
    """Opened by Esc during play. Returns 'resume', 'menu', 'quit', or
    ('load', slot) when the player picks a save to jump to mid-session."""
    while ui.running:
        choice = ui.show_menu(
            "Paused",
            [("Resume", "resume"),
             ("Load a save", "load"),
             ("Settings", "settings"),
             ("Save & main menu", "menu"),
             ("Save & quit", "quit")],
            subtitle="Esc or Resume returns to the game.",
        )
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

class FightInterrupted(Exception):
    """The window closed mid-fight. The last saved round stands and resumes on reopen."""


class GUICombatInterface(CombatInterface):
    """Drives the docked panel. The engine loop stays synchronous and blocks here for
    every decision; the panel never covers the transcript, so the player can read the
    scene that started the fight while they choose."""

    def __init__(self, ui: GameUIProtocol, title: str, client=None, on_checkpoint=None):
        self.ui = ui
        self.title = title
        self.client = client          # only needed for the freeform adjudicator call
        self.session_stats = session_stats
        self._last_target_id: str | None = None
        self.lines: list[str] = []  # every fight line shown, so a resume can replay them
        self.on_checkpoint = on_checkpoint
        self.resumed = False

    def _require_open(self):
        # A closed window must not read as a choice: "flee" here would end, and save,
        # a fight the player never finished.
        if not self.ui.running:
            raise FightInterrupted

    def show_intro(self):
        if not self.resumed:
            self.ui.begin_combat_intro(self.title, flashes=1, interval=0.18)
            self.ui.wait_for_combat_intro()
        self.ui.open_combat_panel(self.title)

    def log(self, message: str, animate: bool = False):
        self.lines.append(message)
        self.ui.add_combat_text(message, animate=animate)
        if animate:
            self.ui.wait_for_text_output()

    def checkpoint(self, progress: dict):
        if self.on_checkpoint:
            self.on_checkpoint({**progress, "lines": list(self.lines)})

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
                "weapon": state.equipped_weapon.label + state.buff_label("damage"),
                "armor": state.equipped_armor.grade + state.buff_label("armor"),
                "buffs": "" if state._effects_string() == "none" else state._effects_string(),
            },
        }

    def choose_action(self, state: EngineState, alive, odds: int) -> str:
        # The flee % is shown, not hidden: running is a decision the player should get
        # to make with real information.
        choice = self.ui.get_combat_action(
            [("Attack", "attack"), ("Act", "act"), ("Brace", "brace"),
             ("Use Item", "item"), (f"Flee {odds}%", "flee")])
        self._require_open()
        # Esc (delivered as "__back__") or quit/exit reads as "flee", the safe
        # disengage, so a stray Back never falls through as an invalid action that
        # silently hands the enemies a free round.
        if choice in ("quit", "exit", "__back__"):
            return "flee"
        return choice

    def choose_target(self, alive):
        # Pre-select whatever you hit last, so staying on one target is Enter-Enter.
        focus = next((i for i, e in enumerate(alive) if e.id == self._last_target_id), 0)
        choice = self.ui.get_combat_action(
            [(e.name, e.id) for e in alive], focus=focus)
        self._require_open()
        target = next((e for e in alive if e.id == choice), alive[focus])
        self._last_target_id = target.id
        return target

    def get_action_text(self) -> str:
        text = self.ui.get_combat_text("describe what you do…")
        self._require_open()
        return text

    def adjudicate(self, state: EngineState, action_text: str, enemies):
        """The one place a fight reaches the model. Costs a call, so it only runs when
        the player actually types something."""
        enemy_block = "\n".join(
            f"- {e.id} | {e.name} | {e.hp}/{e.max_hp} HP | {e.difficulty}"
            + (f" {', '.join(e.traits)}" if e.traits else "")
            + (f" | {', '.join(x.name for x in e.effects)}" if e.effects else "")
            for e in enemies) or "(none standing)"
        state_block = (
            f"{state.player.name}, {state.player.background or 'no background given'}\n"
            f"HP {state.hp}/{state.max_hp} | holding {state.equipped_weapon.name} | "
            f"wearing {state.equipped_armor.name}\n"
            f"Active effects: {state._effects_string()}"
        )
        scene_block = (
            f"Setting: {state.player.setting or DEFAULT_SETTING}\n"
            f"Tone: {state.player.tone or DEFAULT_TONE}\n"
            f"Campaign notes: {state.player.notes or 'none'}\n"
            f"Place: {state.location} | {state._time_label()}"
            + (f" | {state.weather}" if state.weather else "")
        )
        self.ui.start_loading()
        try:
            verdict = run_adjudication(
                self.client, action_text, state_block, enemy_block,
                state._capabilities_string(), scene_block,
                session_stats=self.session_stats)
        finally:
            self.ui.stop_loading()
        self._require_open()
        return verdict

    def choose_item(self, state: EngineState) -> int | None:
        usable = state.consumables
        options = [(f"{i.name} [{_consumable_effect_label(i.effect)}]", f"item_{idx}")
                   for idx, i in enumerate(usable)]
        options.append(("Cancel", "cancel"))
        item_choice = self.ui.get_combat_action(options)
        self._require_open()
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


def run_combat_ui(ui: GameUIProtocol, state: EngineState, encounters, client=None,
                  stakes: str = "lethal", saved: dict | None = None,
                  on_checkpoint=None) -> dict:
    """Play a fight on the panel. `saved` is the last checkpoint of this fight: its
    lines are shown again and play resumes at the saved round."""
    title = f"{'BRAWL' if stakes == 'beating' else 'COMBAT'} — {_encounter_title(encounters)}"
    interface = GUICombatInterface(ui, title, client, on_checkpoint=on_checkpoint)
    interface.resumed = bool(saved)
    if saved:
        for line in saved["lines"]:
            interface.log(line)
    else:
        interface.log(f"═══ {title} ═══", animate=True)
    try:
        return run_combat(state, encounters, interface, stakes, saved)
    finally:
        # The panel must come down even if the fight raises, or the player is left
        # staring at a dead HUD with no input box.
        ui.close_combat_panel()


# A fight that ends at or below this share of max HP leaves an injury.
INJURY_HP = 0.2


def _save_fight(ui: GameUIProtocol, session) -> None:
    # A failed save only costs the resume point; the turn itself commits at the end.
    try:
        session.save()
    except Exception:
        ui.add_system("The fight's progress could not be saved.")


def _commit_turn(ui: GameUIProtocol, state, session, player_input, response, state_before,
                 combat=None, aftermath="", aftermath_proposals=None) -> None:
    """Record one finished turn, or roll back to the last saved one."""
    try:
        session.record_turn(
            player_input=player_input,
            narrative=response.narrative,
            state_changes=response.state_changes.model_dump(mode="json"),
            state_before=state_before,
            combat=combat,
            aftermath=aftermath,
            memory_proposals=_combine_memory_proposals(
                response.memory_proposals, aftermath_proposals or NarratorMemoryProposals()),
            recap=response.recap,
        )
    except Exception:
        _restore_state(state, state_before)
        try:
            session.save()  # drops a saved mid-fight point so the previous turn stands
        except Exception:
            pass
        ui.end_turn(False)
        _refresh_ui(ui, state, session.store)
        ui.add_system("The turn could not be saved, so its state was rolled back.")
        ui.restore_input(player_input)
    else:
        ui.end_turn(True)
        _refresh_ui(ui, state, session.store)


def _play_fight(ui: GameUIProtocol, client, system_prompt, state, session,
                context=None) -> bool:
    """Play, or resume, the fight in state.fight and finish its turn as one turn.

    The trigger reply has already landed. The fight is saved when it starts, at the top
    of every round, and when the last blow falls, so a crash or a closed window resumes
    from the last of those points. Returns False when the window closed."""
    fight = state.fight
    response = LLMResponse.model_validate(fight["reply"])
    stakes = fight["stakes"]
    if fight.get("result") is None:
        def checkpoint(progress):
            fight.update(progress)
            _save_fight(ui, session)
        try:
            fight["result"] = run_combat_ui(
                ui, state, response.state_changes.encounters, client, stakes,
                fight if "round" in fight else None, checkpoint)
        except FightInterrupted:
            _restore_state(state, session.store.load_state())
            return False
        fight["injured"] = (fight["result"]["result"] == "defeat"
                            or state.hp <= INJURY_HP * state.max_hp)
        _save_fight(ui, session)
        trace.combat(fight["result"], state)  # no-op unless a logged save is open
        _debug_log(state.session_turn, "[combat]", f"Result: {fight['result']['result']} | "
                   + ", ".join(fight["result"]["log"]))
    result = fight["result"]
    # The turn just played is not in the store yet, so hand the aftermath call its own
    # transcript block for the fight it has to close out.
    context = (context or session.context(player_input=fight["input"])).with_turn(
        "[Current turn]\n" + response.narrative + "\nCombat: " + ", ".join(result["log"]))
    aftermath_text, aftermath_proposals = _handle_combat_aftermath(
        ui, client, system_prompt, state, result["result"], context, session,
        stakes=stakes, injured=fight["injured"])
    if not ui.running:
        _restore_state(state, session.store.load_state())
        return False
    if getattr(ui, "turn_cancelled", False) is True:
        _restore_state(state, fight["state_before"])
        _save_fight(ui, session)
        ui.end_turn(False)
        _refresh_ui(ui, state, session.store)
        ui.restore_input(fight["input"])
        ui.add_system("The unfinished turn was cancelled. Saved progress is unchanged.")
        return True
    state.fight = None
    _commit_turn(ui, state, session, fight["input"], response, fight["state_before"],
                 result, aftermath_text, aftermath_proposals)
    return True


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
    store = None
    session = None
    if mode == "load":
        loaded = load_game(slot)
        if loaded:
            state, recent_transcript = loaded
            current_slot = slot
            store = CampaignStore(logs._slot_path(slot))
            _resume_session(ui, client, state, recent_transcript, store=store)
        else:
            ui.add_system("Save could not be loaded. Starting new game.")
            state, recent_transcript, current_slot, store, session = new_game(
                ui, client, system_prompt
            )
    else:
        state, recent_transcript, current_slot, store, session = new_game(
            ui, client, system_prompt
        )

    if state is None:
        # Character creation was quit (running=False → exit) or the opening call
        # failed (running=True → back to the opening menu, don't close the app).
        return "menu" if ui.running else None
    if not ui.running:
        return

    # A loaded save that was already a logged save resumes its trace file (append).
    if state.logging_on:
        trace.start(_trace_path(current_slot), resume=True)

    if session is None:
        session = GameSession(
            state,
            store,
            client,
            config.MODEL_SUMMARY,
            serialize_state=lambda value: _state_to_dict(value, []),
            session_stats=session_stats,
        )
        session.save()

    _refresh_ui(ui, state, store)

    def _switch_slot(slot) -> None:
        """Jump to another save mid-session (pause menu Load / the /load command).
        The current timeline is committed and saved first — it happened."""
        nonlocal state, recent_transcript, current_slot, store, session
        session.save()
        loaded = load_game(slot)
        if loaded is None:
            ui.add_system("That save couldn't be loaded.")
            return
        state, recent_transcript = loaded
        current_slot = slot
        session.close()
        store = CampaignStore(logs._slot_path(current_slot))
        session = GameSession(
            state,
            store,
            client,
            config.MODEL_SUMMARY,
            serialize_state=lambda value: _state_to_dict(value, []),
            session_stats=session_stats,
        )
        # Repoint the trace at the new slot: stop the old one, open the new one only if
        # the save we jumped to is itself a logged save.
        trace.stop()
        if state.logging_on:
            trace.start(_trace_path(slot), resume=True)
        ui.clear()
        _resume_session(ui, client, state, recent_transcript, store=store)

    exit_action = None
    # main loop
    while ui.running:
        if state.fight:
            # A fight left open by a crash or a closed window: show the turn that
            # started it and pick up from its last saved point.
            ui.add_player_input(state.fight["input"])
            ui.begin_turn()
            ui.add_narrative(state.fight["reply"]["narrative"], instant=True)
            if not _play_fight(ui, client, system_prompt, state, session):
                break
            continue
        player_input = ui.get_input()
        if not ui.running:
            break

        for message in session.apply_background_results():
            if "failed" in message.lower() or "rejected" in message.lower():
                ui.add_system(message)

        # Esc during play opens the pause menu rather than quitting.
        if player_input == PAUSE_SENTINEL:
            action = pause_menu(ui, state)
            if action in ("quit", "menu"):
                exit_action = action
                break
            if isinstance(action, tuple) and action[0] == "load":
                _switch_slot(action[1])
            continue

        if player_input.lower() in ("quit", "exit", "/quit", "/exit"):
            exit_action = "quit"
            break

        # If set, pins the beat for this turn instead of guessing it from the words.
        forced_beat = None

        # EVERY command starts with "/", so ordinary prose ("I check the inventory")
        # can never trip a read-out. Non-slash input always becomes an LLM turn.
        if player_input.startswith("/"):
            cmd = player_input[1:].strip()
            low = cmd.lower()
            first = low.split()[:1]
            if first == ["save"]:
                ui.add_player_input(player_input)
                name = cmd[len("save"):].strip() or f"{state.player.name} turn {state.session_turn}"
                slot = _unique_slot(name)
                session.save()
                store.copy_to(logs._slot_path(slot))
                ui.add_system(f"Save state written: '{slot}'. "
                              f"(Autosave continues on '{current_slot}'.)")
                continue
            # Mechanical /use and /equip persist immediately; narrative /use
            # falls through to the turn handler so the model narrates it.
            elif first in (["use"], ["equip"]):
                if _run_local_mutation(ui, state, session, player_input, cmd) is PLAY_AS_ACTION:
                    player_input = cmd  # e.g. "use the torch" -> played as an action
                    forced_beat = "item"  # use the item-specific prose guidance
                else:
                    continue
            else:
                ui.add_player_input(player_input)
                if low in ("settings", "options", "config"):
                    settings_menu(ui)
                elif low in ("sheet", "character", "char"):
                    ui.add_panel("Character sheet", format_character_sheet(state, session.store.known_facts()))
                elif low in ("load", "loadgame"):
                    saves = list_saves()
                    if not saves:
                        ui.add_system("No saves yet.")
                    else:
                        slot = _choose_save(ui, saves)
                        if slot:
                            _switch_slot(slot)
                elif first == ["log"]:
                    # Under-the-hood debug/judging toggle (not in the player help): make
                    # this save a "logged save" and every turn from here appends a full
                    # record to data/diagnostics/traces/<slot>.md, under GAME_DATA_DIR.
                    arg = cmd[3:].strip().lower()
                    if arg in ("off", "stop"):
                        turn_on = False
                    elif arg in ("on", "start"):
                        turn_on = True
                    else:
                        turn_on = not state.logging_on
                    state.logging_on = turn_on
                    if turn_on:
                        trace.start(_trace_path(current_slot))
                        ui.add_system(f"Turn logging ON. From turn {state.session_turn} on, "
                                      f"every turn appends to "
                                      f"{_trace_path(current_slot)}")
                    else:
                        trace.stop()
                        ui.add_system("Turn logging OFF. This save is no longer a logged save.")
                    session.save()
                elif first in (["theme"], ["themes"]):
                    # Bare /theme opens the picker; /theme <name> sets it directly by
                    # short key or label word ("/theme light", "/theme neon").
                    arg = cmd.partition(" ")[2].strip()
                    if not arg:
                        _theme_picker(ui)
                    else:
                        key = _resolve_theme(arg)
                        if key:
                            _apply_theme(ui, key)
                        else:
                            from game import palette
                            ui.add_system(f"No theme called '{arg}'. Options: "
                                          + ", ".join(palette.THEMES) + ".")
                elif low in ("tutorial", "tutorials", "howto", "how to play"):
                    show_tutorial(ui)
                elif low in ("help", "commands", "?", ""):
                    ui.add_panel("Commands", COMMANDS_HELP)
                elif low == "cancel":
                    ui.add_system("There is no model request to cancel right now.")
                else:
                    result = handle_local_command(cmd, state, session.store)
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
        turn_state_before = _state_to_dict(state, [])
        ui.begin_turn()

        ui.start_loading()

        situation = forced_beat or classify_situation(player_input, state)

        # One token-budgeted packet per call, assembled in game/packet.py. The
        # response mode arrives first: narration can stream immediately after a
        # `narrate` mode, while a private memory request never reaches the UI.
        context = session.context(player_input=player_input)
        deadline = time.monotonic() + config.TURN_WAIT_SECONDS
        response, streamed = _call_turn(ui, client, system_prompt, state,
                                        player_input,
                                        force_situation=situation,
                                        context=context, stream=True, deadline=deadline, store=store)
        if response is None:
            ui.end_turn(False)
            continue  # already reported; the player can just try again
        if response.mode == "request_memory":
            retrieved = session.retrieve(response.context_request)
            context = session.context(player_input=player_input, retrieved=retrieved)
            response, streamed = _call_turn(
                ui, client, system_prompt, state, player_input,
                force_situation=situation, context=context,
                allow_context_request=False, stream=True,
                prioritize_retrieved=True,
                deadline=deadline,
                store=store,
            )
            if response is None or response.mode != "narrate":
                ui.end_turn(False)
                ui.stop_loading()
                ui.add_system("The narrator could not finish after retrieving memory.")
                continue

        try:
            session.prepare_memory(response.memory_proposals)
        except MemoryValidationError as exc:
            if streamed[0]:
                ui.discard_narrative_stream()
            _restore_state(state, turn_state_before)
            ui.stop_loading()
            ui.add_system(f"The narrator returned invalid memory links: {exc}")
            ui.restore_input(player_input)
            ui.end_turn(False)
            continue

        ui.stop_loading()  # no-op if a delta already cleared it
        looks = looks_to_send(state, player_input)
        try:
            _land_turn(ui, state, response, streamed, player_input)
            for npc_id in looks:
                state.npcs[npc_id].shown_description = state.npcs[npc_id].description
        except ValueError:
            _restore_state(state, turn_state_before)
            if streamed[0]:
                ui.discard_narrative_stream()
            _refresh_ui(ui, state, store)
            ui.add_system("The proposed changes did not fit the saved state. Nothing was applied.")
            ui.restore_input(player_input)
            ui.end_turn(False)
            continue
        trace.turn(state, player_input, situation, response,
                   stats=session_stats)  # no-op unless a logged save is open

        if response.state_changes.combat_triggered and response.state_changes.encounters:
            state.fight = {"input": player_input, "reply": response.model_dump(mode="json"),
                           "state_before": turn_state_before,
                           "stakes": response.state_changes.combat_stakes}
            _save_fight(ui, session)
            if not _play_fight(ui, client, system_prompt, state, session, context):
                break
            continue

        if not ui.running or getattr(ui, "turn_cancelled", False) is True:
            _restore_state(state, turn_state_before)
            ui.end_turn(False)
            if not ui.running:
                break
            _refresh_ui(ui, state, store)
            ui.restore_input(player_input)
            ui.add_system("The unfinished turn was cancelled. Saved progress is unchanged.")
            continue
        _commit_turn(ui, state, session, player_input, response, turn_state_before)

    # Single shutdown path for /quit, pause-menu exits, and normal window close.
    try:
        session.save()
    finally:
        try:
            session.close()
        finally:
            try:
                session_stats.flush()
            except OSError:
                pass
            trace.stop()
    if exit_action == "quit":
        ui.add_system(f"Saved to '{current_slot}'.")
        ui.running = False
    elif exit_action == "menu":
        return "menu"


# ── new game ──────────────────────────────────────────────────────────────────

def new_game(ui: GameUIProtocol, client, system_prompt) -> tuple:
    global session_stats
    session_stats = SessionStats(durable=True)
    _debug_log_clear()

    ui.add_system("Welcome. (New here? Type /tutorial any time for a quick tour.)\n")

    result = ui.show_new_game_form()
    if not result or not ui.running:
        return None, None, None, None, None
    setting = (result.get("setting") or "").strip() or DEFAULT_SETTING
    notes = (result.get("notes") or "").strip()

    name = (result.get("name") or "").strip() or "Wanderer"
    ui.add_player_input(name)
    background = (result.get("background") or "").strip()
    tone = (result.get("tone") or "").strip()

    player = PlayerCharacter(name=name, background=background, tone=tone,
                             setting=setting, notes=notes)
    state = EngineState(player=player)
    # Start somewhere in the turning year - not every story opens in spring.
    state.season_offset = random.randrange(state.YEAR_DAYS)
    state.world_seed = random.randrange(1, 2**31)
    recent_transcript = []
    current_slot = _unique_slot(name)
    store = CampaignStore(logs._slot_path(current_slot))
    session = GameSession(
        state,
        store,
        client,
        config.MODEL_SUMMARY,
        serialize_state=lambda value: _state_to_dict(value, []),
        session_stats=session_stats,
    )

    ui.set_context(name, [], [], [])
    ui.add_system("Generating the opening scene. It will appear after validation and saving.")

    # The opening is turn one. Buffer it until validation and persistence succeed so
    # the first visible scene has the same durable record as every later turn.
    while True:
        ui.start_loading()
        seed_response, _ = _call_turn(
            ui, client, system_prompt, state, SEED_INSTRUCTION,
            force_situation="opening", allow_context_request=False, stream=False,
        )
        ui.stop_loading()
        if seed_response is not None:
            state_before = _state_to_dict(state, [])
            try:
                session.prepare_memory(seed_response.memory_proposals)
                state.apply_state_changes(seed_response.state_changes)
                session.record_turn(
                    player_input="[opening scene]",
                    narrative=seed_response.narrative,
                    state_changes=seed_response.state_changes.model_dump(mode="json"),
                    state_before=state_before,
                    memory_proposals=seed_response.memory_proposals,
                    recap=seed_response.recap,
                )
            except Exception:
                _restore_state(state, state_before)
            else:
                break
        choice = ui.show_menu(
            "The opening couldn't be written",
            [("Try again", "retry"), ("Back to main menu", "__back__")],
            subtitle="Your character is kept — nothing you entered is lost.")
        if choice != "retry" or not ui.running:
            session.close()
            delete_save(current_slot)
            return None, None, None, None, None

    _refresh_ui(ui, state, store)
    ui.add_narrative(seed_response.narrative, area_intro=True)
    recent_transcript.append(f"[Scene]: {seed_response.narrative}")

    return state, recent_transcript, current_slot, store, session
