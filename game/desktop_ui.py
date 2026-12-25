"""The desktop window's side of GameUIProtocol.

Electron (desktop/) starts this module and shows the game. The two talk in JSON lines:
Python writes what to show on stdout, the window writes what the player did on stdin.
There is no server and no port, and either side notices at once when the other is gone.

The driver runs on the main thread and blocks on one question at a time, so every
menu, form, fight choice and command box shares `_ask`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import traceback

from game import config, highlight, palette
from game.uikit import PAUSE_SENTINEL, CallControl

BACK = "__back__"

# The name, what it does, and whether it needs more typed after it.
COMMANDS = [
    ("/inventory", "What you carry and your purse"),
    ("/journal", "One line for every turn so far"),
    ("/people", "Everyone you have met"),
    ("/quests", "What you have taken on"),
    ("/map", "Paths you have walked"),
    ("/rumors", "Talk you have heard"),
    ("/chronicle", "What you know about the world"),
    ("/hp", "Health, wounds and anything riding on you"),
    ("/sheet", "Your character"),
    ("/time", "Day, hour and season"),
    ("/weather", "The sky right now"),
    ("/location", "Where you are"),
    ("/coin", "What is in your purse"),
    ("/use", "Use something you carry", True),
    ("/equip", "Change weapon or armor", True),
    ("/read", "Reread a letter, book or note", True),
    ("/save", "Save under a name"),
    ("/load", "Open another save"),
    ("/theme", "Change the colors"),
    ("/settings", "Theme, text speed and provider"),
    ("/tutorial", "How to play"),
    ("/help", "Every command"),
    ("/cancel", "Stop the reply being written"),
    ("/quit", "Save and leave"),
]

# How often a reply being written is sent again with its names marked.
STREAM_EVERY_SECONDS = 0.08


def theme_colors(name: str) -> dict[str, str]:
    return {key: "#%02x%02x%02x" % tuple(value[:3])
            for key, value in palette.THEMES[name].items()}


def typeset(text: str) -> str:
    """Curly quotes, one character for one, so positions still match the saved text."""
    text = re.sub(r"(^|[\s(\[\u2014-])\"", "\\1\u201c", text).replace('"', "\u201d")
    return re.sub(r"(^|[\s(\[\u2014\u201c-])'", "\\1\u2018", text).replace("'", "\u2019")


class DesktopUI:
    def __init__(self, send):
        self._write = send
        self._send_lock = threading.Lock()
        self.running = True
        self.turn_cancelled = False

        self._theme = config.UI_THEME if config.UI_THEME in palette.THEMES else "dark"
        self._cps = max(0, int(config.UI_TYPEWRITER_CPS))

        # The one open question: (id, kind). An answer with any other id is stale.
        self._ids = 0
        self._question: tuple[int, str] | None = None
        self._answer = None
        self._answered = threading.Event()
        self._allow_empty = False
        self._question_lock = threading.Lock()

        self._drained = threading.Event()
        self._drain_id = 0

        self._call: CallControl | None = None
        self._read_command = None

        # What this turn has shown so far, as id -> (kind, text). None between turns.
        self._turn: dict[int, tuple] | None = None
        self._stream: int | None = None
        self._live = ""
        self._streamed_at = 0.0

        self._names: dict = {}
        self._info: dict[str, str] = {}
        self._aliases: dict[str, str] = {}

        self._send("setup", commands=COMMANDS, cps=self._cps, theme=self._theme,
                   themes=[{"key": key, "label": palette.THEME_LABELS[key],
                            "colors": theme_colors(key)} for key in palette.THEMES])

    def _send(self, event: str, /, **fields) -> None:
        with self._send_lock:
            try:
                self._write(json.dumps({"t": event, **fields}, ensure_ascii=False))
            except (OSError, ValueError):
                self.running = False  # the window is gone

    def _next_id(self) -> int:
        with self._question_lock:
            self._ids += 1
            return self._ids

    # ── questions ─────────────────────────────────────────────────────────────

    def _ask(self, kind: str, **fields):
        """Show something that needs an answer and wait for it. None once closing."""
        question = self._next_id()
        self._answer = None
        self._answered.clear()
        self._question = (question, kind)
        if not self.running:
            return None
        self._send("ask", id=question, kind=kind, **fields)
        self._answered.wait()
        self._question = None
        return self._answer if self.running else None

    def _take_answer(self, message: dict) -> None:
        if self._question is None or message.get("id") != self._question[0]:
            return
        value = message.get("value")
        if self._question[1] == "input":
            value = str(value or "").strip() if value != PAUSE_SENTINEL else value
            if not value and not self._allow_empty:
                return
            self._send("accepted", text=value)
        self._answer = value
        self._question = None
        self._answered.set()

    def _choose(self, kind: str, options, **fields):
        """Options travel as labels only, so their values keep their Python type."""
        index = self._ask(kind, options=[label for label, _ in options], **fields)
        if not self.running or index is None:
            return ""
        return options[index][1] if isinstance(index, int) and 0 <= index < len(options) else BACK

    def get_input(self, prompt: str = "", allow_empty: bool = False) -> str:
        self._allow_empty = allow_empty
        return self._ask("input", allow_empty=allow_empty) or ""

    def show_menu(self, title, options, subtitle="", layout="vertical", body=""):
        return self._choose("menu", options, title=title, subtitle=subtitle,
                            layout=layout, body=body)

    def pick_theme(self) -> str:
        choice = self._ask("theme")
        if choice in palette.THEMES:
            return choice
        self._send("theme", name=self._theme)  # undo the preview
        return BACK

    def show_new_game_form(self) -> dict | None:
        form = self._ask("newgame")
        if not isinstance(form, dict):
            return None
        return {key: str(form.get(key) or "").strip()
                for key in ("name", "background", "setting", "tone", "notes")}

    def read_api_key(self) -> str | None:
        form = self._ask("key")
        return str(form.get("api_key") or "").strip() if isinstance(form, dict) else None

    # ── what came from the window ─────────────────────────────────────────────

    def receive(self, message: dict) -> None:
        kind = message.get("t")
        if kind == "answer":
            self._take_answer(message)
        elif kind == "command":
            self._command_during_call(str(message.get("text", "")))
        elif kind == "drained" and message.get("id") == self._drain_id:
            self._drained.set()
        elif kind == "quit":
            self.close()

    def _command_during_call(self, text: str) -> None:
        call, read = self._call, self._read_command
        command = text.strip().removeprefix("/")
        if call is None:
            return
        if command.lower() == "cancel":
            call.cancel()
            self.discard_narrative_stream()
            self.add_system("Stopping the reply.", instant=True)
        else:
            result = read(command) if text.strip().startswith("/") and read else None
            if result is None:
                self.add_system("Your move is kept until this reply is finished. You can "
                                "look things up with / commands, or stop the reply.", instant=True)
                return
            self.add_panel("Saved state", result)
        self._send("accepted", text=text)

    def close(self) -> None:
        self.running = False
        if self._call is not None:
            self._call.cancel()
        self._release_all_waiters()

    def _release_all_waiters(self) -> None:
        self._answered.set()
        self._drained.set()

    # ── a request in flight, and the turn around it ───────────────────────────

    def begin_call(self, control: CallControl, read_command) -> None:
        self._call, self._read_command = control, read_command
        self._send("call", active=True)

    def end_call(self, control: CallControl) -> None:
        if self._call is not control:
            return
        if self._turn is not None and control.cancelled.is_set():
            self.turn_cancelled = True
        self._call = self._read_command = None
        self._send("call", active=False)

    def begin_turn(self) -> None:
        if self._turn is not None:
            raise RuntimeError("a turn is already open")
        self._turn = {}
        self.turn_cancelled = False

    def end_turn(self, committed: bool) -> None:
        shown, self._turn = self._turn, None
        if shown is None or committed:
            return
        self.discard_narrative_stream()
        self.stop_loading()
        # Keep lookups and failure notices. Drop prose and effects that never happened.
        self._send("remove", ids=[
            number for number, (kind, text) in shown.items()
            if kind not in ("player", "panel", "system")
            or (kind == "system" and text.startswith("✦"))])

    def restore_input(self, text: str) -> None:
        self._send("restore", text=text)

    # ── the story ─────────────────────────────────────────────────────────────

    def _segments(self, text: str) -> list[list]:
        """The text cut at every known name: [text, role, name to look up]."""
        owner: list[tuple | None] = [None] * len(text)
        for start, end, role, key in highlight.compute_highlight_spans(
                text, **self._names, npc_aliases=self._aliases):
            if not any(owner[start:end]):
                mark = (role, key if key in self._info else "", start)
                owner[start:end] = [mark] * (end - start)
        segments, last = [], object()
        for char, mark in zip(typeset(text), owner):
            if mark == last:
                segments[-1][0] += char
            else:
                segments.append([char, *(mark[:2] if mark else ("", ""))])
                last = mark
        return segments

    def _add(self, kind: str, text: str, animate: bool, **extra) -> None:
        number = self._next_id()
        if self._turn is not None:
            self._turn[number] = (kind, text)
        self._send("block", id=number, kind=kind, animate=animate, **extra,
                   segments=self._segments(text) if kind == "narrative" else [[typeset(text), "", ""]])

    def add_narrative(self, text, area_intro=False, instant=False) -> None:
        self._add("narrative", text, not instant, arrival=bool(area_intro))

    def add_player_input(self, text) -> None:
        self._add("player", text, False)

    def add_system(self, text, instant=False) -> None:
        self._add("system", text, not instant)

    def add_panel(self, title, body) -> None:
        self._add("panel", body, False, title=title)

    def add_combat_text(self, text, animate=True) -> None:
        self._add("combat", text, animate)

    def begin_narrative_stream(self) -> None:
        self._stream, self._live, self._streamed_at = self._next_id(), "", 0.0
        self._send("stream", id=self._stream, segments=[])

    def append_narrative_stream(self, delta) -> None:
        self._live += delta
        now = time.monotonic()
        if self._stream is not None and now - self._streamed_at >= STREAM_EVERY_SECONDS:
            self._streamed_at = now
            self._send("stream", id=self._stream, segments=self._segments(self._live))

    def end_narrative_stream(self, final_text, area_intro=False) -> None:
        number, self._stream = self._stream, None
        if number is None:
            return
        if self._turn is not None:
            self._turn[number] = ("narrative", final_text)
        self._send("stream", id=number, segments=self._segments(final_text), done=True,
                   arrival=bool(area_intro))

    def discard_narrative_stream(self) -> None:
        number, self._stream = self._stream, None
        if number is not None:
            self._send("remove", ids=[number])

    def start_loading(self) -> None:
        self._send("loading", on=True)

    def stop_loading(self) -> None:
        self._send("loading", on=False)

    def wait_for_text_output(self) -> None:
        """Wait until everything sent so far has finished appearing."""
        if not self.running:
            return
        self._drained.clear()
        self._drain_id = self._next_id()
        self._send("drain", id=self._drain_id)
        self._drained.wait(timeout=20)

    def clear(self) -> None:
        self._stream = None
        self._send("clear")

    def rehighlight_all(self) -> None:
        """Nothing to do: the window colors names by role, so a new theme recolors them."""

    # ── around the story ──────────────────────────────────────────────────────

    def set_context(self, player_name, locations, items, npcs=None, info=None) -> None:
        self._names = dict(player_name=player_name, locations=locations, items=items,
                           descriptors=highlight.extract_location_descriptors(locations),
                           npcs=npcs or [])
        self._info = {name.lower(): text for name, text in (info or {}).items()}
        self._aliases = {}
        self._send("context", player=player_name, items=items, info=self._info,
                   people=npcs or [], places=locations)

    def set_npc_aliases(self, aliases=None) -> None:
        self._aliases = dict(aliases or {})
        names: dict[str, list[str]] = {}
        for alias, name in self._aliases.items():
            names.setdefault(name.lower(), []).append(alias)
        self._send("aliases", names=names)

    def set_status(self, hp, max_hp, location, time_label, weapon, armor) -> None:
        self._send("status", hp=hp, max_hp=max_hp, location=location, time=time_label,
                   weapon=weapon, armor=armor)

    def set_world_state(self, scene: dict) -> None:
        self._send("world", **scene)

    def set_quests(self, quests) -> None:
        self._send("quests", quests=quests)

    def set_theme(self, name: str) -> None:
        if name in palette.THEMES:
            self._theme = name
            self._send("theme", name=name)

    def get_theme_name(self) -> str:
        return self._theme

    def set_typewriter_cps(self, cps: int) -> None:
        self._cps = max(0, int(cps))
        self._send("speed", cps=self._cps)

    def get_typewriter_cps(self) -> int:
        return self._cps

    # ── fights ────────────────────────────────────────────────────────────────

    def begin_combat_intro(self, title, flashes=3, interval=0.12) -> None:
        self._send("fight_intro", title=title)

    def wait_for_combat_intro(self) -> None:
        self.wait_for_text_output()

    def open_combat_panel(self, title) -> None:
        self._send("fight_open", title=title)

    def update_combat_panel(self, snapshot) -> None:
        self._send("fight", **snapshot)

    def get_combat_action(self, options, focus=0) -> str:
        return self._choose("fight", options, focus=focus, values=[str(v) for _, v in options])

    def get_combat_text(self, placeholder="") -> str:
        return str(self._ask("fight_text", placeholder=placeholder) or "").strip()

    def close_combat_panel(self) -> None:
        self._send("fight_close")


def main(worker=None) -> int:
    if worker is None:
        from game.driver import game_thread as worker
    # Keep the real stdout for messages. A stray print anywhere goes to stderr instead
    # of corrupting the stream.
    out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)

    ui = DesktopUI(lambda line: print(line, file=out))

    def listen() -> None:
        for line in sys.stdin:
            try:
                ui.receive(json.loads(line))
            except Exception:
                traceback.print_exc()
        ui.close()  # the window closed or crashed

    threading.Thread(target=listen, daemon=True).start()
    try:
        while ui.running and worker(ui) == "menu":
            pass
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
