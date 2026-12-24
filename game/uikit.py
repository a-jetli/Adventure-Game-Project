"""Toolkit-agnostic UI contract shared by every front-end.

This module deliberately imports **no** UI toolkit (no pygame, no textual) so the
game driver (`game/driver.py`) and the Textual UI can both depend on it without
dragging pygame in. The Textual `TextualGameUI` (`game/tui.py`) and the retired
pygame `GameUI` (`legacy/ui.py`) each implement `GameUIProtocol`.

`PAUSE_SENTINEL` lives here (rather than in the pygame `legacy/ui.py`) for the same
reason — the driver compares against it every turn, and the Textual side must be
able to import it without importing pygame. `legacy/ui.py` re-exports it for
backward compatibility.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable
import threading


# get_input() returns this when the player presses Esc mid-play; the driver opens
# the pause menu instead of quitting.
PAUSE_SENTINEL = "\x00pause"


class TurnCancelled(InterruptedError):
    pass


class CallControl:
    """Cancellation belongs to one request, never the shared API client."""

    def __init__(self):
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._stream = None

    def check(self):
        if self.cancelled.is_set():
            raise TurnCancelled("request cancelled")

    def bind(self, stream):
        with self._lock:
            self._stream = stream
        if self.cancelled.is_set():
            self.cancel()

    def unbind(self):
        with self._lock:
            self._stream = None

    def cancel(self):
        self.cancelled.set()
        with self._lock:
            stream = self._stream
            self._stream = None
        if stream is not None:
            # Closing a socket must not block Textual's event loop.
            def close():
                try:
                    stream.close()
                except Exception:
                    pass
            threading.Thread(target=close, daemon=True).start()


@runtime_checkable
class GameUIProtocol(Protocol):
    """The ~40-call surface `game_thread` (the driver) invokes on its `ui` object.

    Both back-ends implement this; it is the port's checklist. Signatures mirror the
    pygame `GameUI` exactly so the driver is unchanged across front-ends. Methods
    that mutate the screen are expected to be safe to call from the worker thread
    (the Textual impl marshals them via `call_from_thread`; pygame draws directly).
    """

    # Lifecycle flag the worker polls; flipped False on app exit.
    running: bool

    # ── context / status ───────────────────────────────────────────────────────
    def set_context(self, player_name: str, locations: list[str], items: list[str],
                    npcs: list[str] | None = None,
                    info: dict[str, str] | None = None) -> None: ...

    def set_status(self, hp: int, max_hp: int, location: str, time_label: str,
                   weapon: str, armor: str) -> None: ...

    # Active objectives for the sidebar quest card: list of (title, detail).
    def set_quests(self, quests: list[tuple[str, str]]) -> None: ...

    # ── transcript output ──────────────────────────────────────────────────────
    def add_narrative(self, text: str, area_intro: bool = False, instant: bool = False) -> None: ...
    def add_player_input(self, text: str) -> None: ...
    def add_system(self, text: str, instant: bool = False) -> None: ...
    def add_panel(self, title: str, body: str) -> None: ...
    def add_combat_text(self, text: str, animate: bool = True) -> None: ...

    # ── streaming narrative ────────────────────────────────────────────────────
    def begin_narrative_stream(self) -> None: ...
    def append_narrative_stream(self, delta: str) -> None: ...
    def end_narrative_stream(self, final_text: str, area_intro: bool = False) -> None: ...
    def discard_narrative_stream(self) -> None: ...
    def restore_input(self, text: str) -> None: ...
    def begin_call(self, control: CallControl, read_command) -> None: ...
    def end_call(self, control: CallControl) -> None: ...
    def begin_turn(self) -> None: ...
    def end_turn(self, committed: bool) -> None: ...

    # ── loading indicator ──────────────────────────────────────────────────────
    def start_loading(self) -> None: ...
    def stop_loading(self) -> None: ...

    # ── blocking input (latch pattern) ─────────────────────────────────────────
    def get_input(self, prompt: str = "", allow_empty: bool = False) -> str: ...
    def show_menu(self, title: str, options: list[tuple[str, str]], subtitle: str = "",
                  layout: str = "vertical", body: str = "") -> str: ...

    # Returns name, background, setting, tone, and notes, or None when cancelled.
    def show_new_game_form(self) -> dict | None: ...
    def read_api_key(self) -> str | None: ...

    # ── combat ─────────────────────────────────────────────────────────────────
    # The panel is DOCKED, not modal: the transcript must stay visible and
    # scrollable through a whole fight, so the player can re-read the paragraph
    # that started it while deciding what to do. `snapshot` is a plain dict (same
    # trick as set_world_state) so combat can grow new fields (charges, status
    # effects) without changing this protocol.
    def begin_combat_intro(self, title: str, flashes: int = 3,
                           interval: float = 0.12) -> None: ...
    def wait_for_combat_intro(self) -> None: ...
    def open_combat_panel(self, title: str) -> None: ...
    def update_combat_panel(self, snapshot: dict) -> None: ...
    # `focus` pre-selects an option (the last target you attacked), so repeating an
    # action is Enter-Enter rather than a hunt every round.
    def get_combat_action(self, options: list[tuple[str, str]], focus: int = 0) -> str: ...
    # The freeform "describe what you do" box inside the panel. Returns "" on cancel.
    # Combat keeps a text prompt: the point is that you can still type anything.
    def get_combat_text(self, placeholder: str = "") -> str: ...
    def close_combat_panel(self) -> None: ...
    def wait_for_text_output(self) -> None: ...

    # ── misc ───────────────────────────────────────────────────────────────────
    def clear(self) -> None: ...
    def rehighlight_all(self) -> None: ...
    def _release_all_waiters(self) -> None: ...

    # ── theming (each back-end applies a palette theme its own way) ────────────
    def set_theme(self, name: str) -> None: ...
    def get_theme_name(self) -> str: ...
    # Blocking picker with live preview; returns the chosen theme name or
    # "__back__". A front-end without previews can fall back to show_menu -
    # the driver hasattr-guards this call.
    def pick_theme(self) -> str: ...
