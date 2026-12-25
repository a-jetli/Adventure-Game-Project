"""Textual front-end for The Game.

`GameApp` implements `GameUIProtocol` for the gameplay driver. The driver runs on a
worker thread and waits for input, menus, and combat choices through events. Only
Textual's event loop updates widgets; `_from_thread` dispatches those updates.

Look & feel: a custom Textual theme is generated from the shared `game/palette` so the
chrome (borders, panels, footer, selection) matches the narrative's accent colors.
Layout: a header band (title + live status), the narrative transcript in a titled
rounded panel on the left, an extensible widget column (sidebar host) on the right, and
one clean input box at the bottom. Menus/combat use a flat column of `Button`s in a
modal; the sidebar's Inspect card uses an `OptionList`.
"""

from __future__ import annotations

import math
import os
import re
import threading
import traceback
from game.uikit import CallControl

from rich import box
from rich.panel import Panel
from rich.style import Style
from rich.text import Text

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.suggester import SuggestFromList
from textual.theme import Theme
from textual.widgets import (Button, Collapsible, Input, OptionList, Static,
                             TextArea)
from textual.widgets.option_list import Option

from game import config, palette
from game import highlight
from game.identity import normalize_alias
from game.uikit import PAUSE_SENTINEL


# Role → palette color-key, so a span's role resolves to the current theme's color.
_ROLE_KEY = {
    highlight.ROLE_NAME: "HIGHLIGHT_NAME",
    highlight.ROLE_LOCATION: "HIGHLIGHT_LOCATION",
    highlight.ROLE_ITEM: "HIGHLIGHT_ITEM",
    highlight.ROLE_DESCRIPTOR: "HIGHLIGHT_DESCRIPTOR",
    highlight.ROLE_NPC: "HIGHLIGHT_NPC",
    highlight.ROLE_DANGER: "HIGHLIGHT_DANGER",
    highlight.ROLE_MAGIC: "HIGHLIGHT_MAGIC",
    highlight.ROLE_TIME: "HIGHLIGHT_TIME",
    highlight.ROLE_INTERACT: "HIGHLIGHT_INTERACT",
    highlight.ROLE_DIRECTION: "HIGHLIGHT_DIRECTION",
    highlight.ROLE_NATURE: "HIGHLIGHT_NATURE",
}

# U+FE0E (VARIATION SELECTOR-15) forces *text* presentation: ♥ ⏱ ⚔ ☀ are emoji-capable
# codepoints, so terminals like Windows Terminal otherwise render them as wide, full-
# colour emoji — double-width (breaks alignment) and immune to our theme tint. Pinning
# them to text keeps them single-cell, monochrome and themeable. Rich already measures
# them as width-1, so this only nudges the *terminal* to agree. Geometric/box glyphs
# (◎ ▤ ▦ ✎ ◐ ◑ ❖ ☾ █ ░) have no emoji form and need no selector.
_VS = "\uFE0E"

# The slash-command crib shown in the right sidebar. Deliberately text-only: the
# old per-command glyphs mixed five Unicode families (geometric/emoji/astronomy/…)
# with uneven weights and read as mismatched confetti. The UI now uses a single
# curated FILLED set, rendered bold, everywhere: ◆ place · ¤ purse · ✦ quest/buff
# · ▸ list marker · ● sun/moon — glyphs with ink in them, one family.
_COMMANDS = [
    "/inventory   /map", "/hp          /people", "/time        /quests",
    "/rumors      /read", "/save        /load", "/sheet       /help",
]

_COMMAND_COMPLETIONS = (
    "/theme", "/time", "/tutorial", "/inventory", "/map", "/hp", "/people",
    "/quests", "/rumors", "/read", "/save", "/load", "/sheet", "/help",
    "/weather", "/coin", "/location", "/chronicle", "/journal", "/use", "/equip",
    "/settings", "/quit", "/cancel",
)

# Keyboard tips shown under the command crib — the footer row used to carry
# these; reclaiming that line for the story moved them here.
_TIPS = [
    "─" * 20,
    "any key  skips text", "Esc      pause menu",
    "Right arrow completes /commands", "Ctrl+↑/↓ move a card", "Ctrl+Q   quit",
]

# Weather panorama drawn with colored half-block cells.
_SKY_W = 26
_SKY_PX_H = 8            # 4 text rows of half-blocks
_SKY_GROUND = 7          # bottom pixel row is ground; hills rise into row 6

# (hour, zenith rgb, horizon rgb) — linearly interpolated around the clock.
_SKY_KEYFRAMES = [
    (0.0,  (9, 12, 26),    (22, 26, 44)),     # deep night
    (4.5,  (9, 12, 26),    (28, 30, 50)),     # last dark before dawn
    (6.0,  (40, 48, 88),   (198, 116, 84)),   # dawn ember on the horizon
    (7.5,  (86, 140, 196), (224, 178, 122)),  # early light
    (12.0, (84, 146, 210), (158, 198, 228)),  # full day
    (16.5, (88, 136, 192), (206, 168, 112)),  # afternoon gold creeping in
    (18.0, (54, 52, 102),  (222, 118, 72)),   # sunset
    (19.5, (14, 18, 36),   (58, 46, 76)),     # dusk going out
    (24.0, (9, 12, 26),    (22, 26, 44)),     # wraps to deep night
]


def _sky_gradient(hour: float):
    """The sky's (zenith, horizon) colors for an in-game hour."""
    h = hour % 24.0
    for (h0, z0, r0), (h1, z1, r1) in zip(_SKY_KEYFRAMES, _SKY_KEYFRAMES[1:]):
        if h0 <= h <= h1:
            t = (h - h0) / (h1 - h0) if h1 > h0 else 0.0
            return _blend(z0, z1, t), _blend(r0, r1, t)
    return _SKY_KEYFRAMES[0][1], _SKY_KEYFRAMES[0][2]


# Season tints for the diorama, applied SUBTLY (the hour and weather still own the
# sky; the season only leans on it): a bias blended into the horizon light, and a
# ground colour the turning year actually changes. Keyed on the season word inside
# the engine's label ("late autumn" -> autumn).
_SEASON_SKY_BIAS = {   # (rgb, strength) folded into the horizon
    "spring": ((150, 190, 170), 0.06),
    "summer": ((240, 205, 140), 0.08),
    "autumn": ((215, 150, 80), 0.10),
    "winter": ((185, 195, 210), 0.12),
}
_SEASON_GROUND = {     # what the hills lean toward before the theme tint
    "spring": (52, 96, 48),    # young green
    "summer": (92, 104, 44),   # dry gold-green
    "autumn": (128, 78, 34),   # rust and stubble
    "winter": (150, 158, 172), # frost-pale, even before snow
}


def _render_sky(hour: float, weather: str, day: int, theme: dict,
                season: str = "") -> Text:
    season_word = next((s for s in _SEASON_GROUND if s in (season or "").lower()), "")
    w = (weather or "").lower()
    overcast = any(k in w for k in ("cloud", "overcast", "grey", "gray", "storm", "brood"))
    raining = any(k in w for k in ("rain", "drizzle", "storm", "shower", "sleet", "wet"))
    snowing = any(k in w for k in ("snow", "frost", "flurr"))
    foggy = any(k in w for k in ("fog", "mist", "haze", "murk"))
    is_day = 6.0 <= hour < 18.0
    p = ((hour - 6.0) / 12.0) if is_day else (((hour - 18.0) % 24.0) / 12.0)

    # Base gradient, weather-greyed when socked in, eased toward the card surface.
    zen, hor = _sky_gradient(hour)
    if season_word and is_day:
        bias, strength = _SEASON_SKY_BIAS[season_word]
        hor = _blend(hor, bias, strength)
    if overcast or raining or snowing:
        grey = (128, 132, 142) if is_day else (38, 41, 52)
        zen, hor = _blend(zen, grey, 0.5), _blend(hor, grey, 0.5)
    px = []
    for r in range(_SKY_PX_H):
        base = _blend(_blend(zen, hor, r / (_SKY_PX_H - 2)) if r < _SKY_GROUND else hor,
                      theme["BG_COLOR"], 0.15)
        px.append([base] * _SKY_W)

    # Sun/moon center on the same arc as ever: in at the left edge, out at the right.
    cx = 1 + int(p * (_SKY_W - 3))
    cy = _SKY_GROUND - 1 - math.sin(math.pi * p) * 4.5   # 6 at the horizons, ~1.5 at noon

    if not is_day:
        # Stars: deterministic per day, so each night has its own sky.
        for c in range(_SKY_W):
            h = (c * 2654435761 + day * 97) % 101
            if h < 18 and abs(c - cx) > 2:
                bright = (210, 214, 232) if h % 3 == 0 else (128, 134, 162)
                px[h % 5][c] = _blend(px[h % 5][c], bright, 0.9)
        # Moon with a real phase: one cycle per 28 days, day 1 a first-quarter half.
        ph = ((day + 6) % 28) / 28.0
        k = math.cos(2 * math.pi * ph)
        lit, dim = (228, 231, 242), _blend(px[max(0, int(cy))][cx], (228, 231, 242), 0.16)
        for dy in (-1, 0, 1):
            half = math.sqrt(max(0.3, 2.6 - dy * dy))
            for dx in (-2, -1, 0, 1, 2):
                if dx * dx + dy * dy > 2.6:
                    continue
                r_, c_ = int(cy) + dy, cx + dx
                if 0 <= r_ < _SKY_GROUND and 0 <= c_ < _SKY_W:
                    nx = dx / half
                    on = (nx >= k) if ph < 0.5 else (nx <= -k)
                    px[r_][c_] = lit if on else dim
    else:
        # Sun: a warm disc with a faint corona, reddening toward rise and set.
        # Under thick weather it dims to a pale coin behind the murk, no corona.
        core = _blend((255, 138, 64), (255, 216, 112), math.sin(math.pi * p))
        socked_in = overcast or raining or snowing
        if socked_in:
            core = _blend(core, zen, 0.55)
        for dy in (-2, -1, 0, 1, 2):
            for dx in (-2, -1, 0, 1, 2):
                d2 = dx * dx + dy * dy
                if d2 > (2.2 if socked_in else 5.0):
                    continue
                r_, c_ = int(cy) + dy, cx + dx
                if 0 <= r_ < _SKY_GROUND and 0 <= c_ < _SKY_W:
                    px[r_][c_] = core if d2 <= 2.2 else _blend(px[r_][c_], core, 0.35)

    if overcast or raining or snowing:
        # Cloud banks drift with the day hash; puffier on top, flat underneath.
        cloud = _blend((202, 207, 218) if is_day else (64, 70, 88), zen, 0.25)
        for i, start in enumerate((1, _SKY_W // 2 - 3, _SKY_W - 7)):
            off = (day * (3 + i * 7)) % 3
            for j in range(6):
                c_ = start + off + j
                if 0 <= c_ < _SKY_W:
                    px[1][c_] = cloud
                    if 0 < j < 5:
                        px[0][c_] = _blend(cloud, zen, 0.3)
    if raining:
        streak = _blend((108, 138, 182), hor, 0.25)
        for c in range(_SKY_W):
            h = (c * 40503 + day) % 89
            if h < 34:
                r_ = 2 + h % 3
                px[r_][c] = streak
                if r_ + 1 < _SKY_GROUND and c > 0:
                    px[r_ + 1][c - 1] = _blend(streak, px[r_ + 1][c - 1], 0.4)
    elif snowing:
        for c in range(_SKY_W):
            h = (c * 40503 + day) % 89
            if h < 30:
                px[2 + h % 4][c] = (238, 242, 248)

    # Ground silhouette: fixed rolling hills (terrain doesn't change day to day),
    # tinted from the theme's nature color and the season; snow overrides all.
    if snowing:
        ground = _blend((214, 220, 230), theme["BG_COLOR"], 0.15)
    else:
        ground = _blend(theme["HIGHLIGHT_NATURE"], (13, 15, 17), 0.72)
        if season_word:
            ground = _blend(ground, _SEASON_GROUND[season_word],
                            0.45 if season_word == "winter" else 0.35)
    for c in range(_SKY_W):
        px[_SKY_GROUND][c] = ground
        if math.sin(c * 0.45 + 1.2) * 0.6 + math.sin(c * 0.13) * 0.4 > 0.25:
            px[_SKY_GROUND - 1][c] = ground
    if foggy:
        # Fog hugs the ground, thickening as it settles; it veils the hills too.
        bank = (152, 157, 168) if is_day else (96, 100, 114)
        for c in range(_SKY_W):
            if (c * 7 + day) % 11 < 8:
                px[5][c] = _blend(px[5][c], bank, 0.4)
                px[6][c] = _blend(px[6][c], bank, 0.6)
                px[7][c] = _blend(px[7][c], bank, 0.5)

    t = Text(no_wrap=True, overflow="crop")
    for r in range(0, _SKY_PX_H, 2):
        for c in range(_SKY_W):
            t.append("▀", style=f"{_hex(px[r][c])} on {_hex(px[r + 1][c])}")
        if r + 2 < _SKY_PX_H:
            t.append("\n")
    return t


def _supports_pointer_shapes() -> bool:
    """True on terminals that implement kitty's OSC-22 mouse-pointer-shape protocol, so
    we can set an arrow pointer at startup (instead of the terminal's I-beam) and a hand
    over clickable entities. Kitty, Ghostty, WezTerm and foot support it; others would
    silently ignore the escape, but we gate on the known families to stay tidy."""
    term = os.environ.get("TERM", "").lower()
    return (bool(os.environ.get("KITTY_WINDOW_ID"))
            or "kitty" in term or "ghostty" in term
            or "wezterm" in term or term.startswith("foot")
            or os.environ.get("TERM_PROGRAM", "").lower() in ("ghostty", "kitty", "wezterm"))


def _hex(rgb) -> str:
    """(r,g,b[,a]) → '#rrggbb' (alpha dropped; terminals don't blend it)."""
    r, g, b = rgb[0], rgb[1], rgb[2]
    return f"#{r:02x}{g:02x}{b:02x}"


def _blend(c1, c2, t: float):
    """Linear blend c1→c2 by t∈[0,1] → (r,g,b). Used by the HP-drain blink and the
    combat telegraph to ease colors smoothly instead of hard on/off toggles."""
    t = max(0.0, min(1.0, t))
    return tuple(int(round(c1[i] + (c2[i] - c1[i]) * t)) for i in range(3))


def _hp_bar(pct: int, theme: dict, width: int = 10) -> tuple[str, tuple]:
    """A block bar and the colour health should paint it: whole reads leaf-green,
    blending hot as it falls. Shared by the status bar and the combat panel so a
    player reads their HP and an enemy's the same way."""
    pct = max(0, min(100, pct))
    filled = round(pct / 100 * width)
    bar = "█" * filled + "░" * (width - filled)
    return bar, _blend(theme["STATUS_HP_FILL"], theme["STATUS_HP_GOOD"], pct / 100)


def _theme_from_palette(name: str, d: dict) -> Theme:
    """Build a Textual `Theme` from one of our palette theme dicts, so the chrome
    (borders, panels, footer, cursors, selection) is drawn from the same colors as
    the narrative highlights — one cohesive look per theme."""
    return Theme(
        name=f"thegame-{name}",
        primary=_hex(d["HIGHLIGHT_LOCATION"]),     # cursors/links/selection emphasis
        secondary=_hex(d["HIGHLIGHT_NPC"]),
        accent=_hex(d["PROMPT_COLOR"]),            # gold signature: titles, footer keys
        foreground=_hex(d["TEXT_COLOR"]),
        background=_hex(d["INPUT_BG"]),            # deepest layer (behind panels)
        surface=_hex(d["BG_COLOR"]),               # panel fill (lifts off background)
        panel=_hex(d["MENU_PANEL_BG"]),
        success=_hex(d["HIGHLIGHT_ITEM"]),
        warning=_hex(d["HIGHLIGHT_TIME"]),
        error=_hex(d["HIGHLIGHT_DANGER"]),
        dark=(name != "light"),
        variables={
            "footer-key-foreground": _hex(d["PROMPT_COLOR"]),
            "footer-description-foreground": _hex(d["TEXT_COLOR"]),
            "block-cursor-background": _hex(d["PROMPT_COLOR"]),
            "block-cursor-foreground": _hex(d["BG_COLOR"]),
            "block-cursor-text-style": "bold",
            "input-selection-background": _hex(d["INPUT_SELECTION_BG"]) + " 55%",
            "scrollbar": _hex(d["MENU_BUTTON_HOVER"]),
            "border": _hex(d["MENU_PANEL_BORDER"]),
            # Clickable narrative entities carry an `@click` meta, which Textual treats as a
            # link. We leave the base link colour alone (entities keep their semantic colour
            # + our underline) and only style the *hovered* one — so passing the mouse over
            # an inspectable name lights it up as a brass chip: clear "this is clickable"
            # feedback. (The mouse-pointer SHAPE stays the terminal's I-beam — a TUI can't
            # portably change the OS cursor; the hover highlight is the affordance instead.)
            "link-background-hover": _hex(d["PROMPT_COLOR"]),
            "link-color-hover": _hex(d["BG_COLOR"]),
            "link-style-hover": "bold",
        },
    )


class GameInput(Input):
    """Keep native editing and handle Option+Delete in extended-key terminals."""

    BINDINGS = [Binding("alt+backspace", "delete_left_word", show=False)]


class _Reveal:
    """One block being typed out by the universal typewriter. `get_text()` returns the
    full target string (dynamic for the streaming-narrative block, whose text grows as
    deltas arrive); `render(s)` turns a revealed prefix into a Rich renderable. `ended`
    is True once the target is final (always True for static blocks); the item is `done`
    only once the whole *final* text has been revealed."""
    __slots__ = ("widget", "render", "get_text", "dynamic", "shown", "ended", "done")

    def __init__(self, widget, render, get_text, dynamic):
        self.widget = widget
        self.render = render
        self.get_text = get_text
        self.dynamic = dynamic
        self.shown = 0.0
        self.ended = not dynamic
        self.done = False


# ── modal for menus (flat OptionList; same latch pattern) ────────────────────────
# Combat used to use this too, and that was the bug: a modal dims and blocks the
# transcript, so a fight hid the story it came from. Combat now has its own docked
# panel; this stays for menus, where blocking is the point.

class ChoiceScreen(ModalScreen):
    """A blocking choice popup: optional status/body text above a flat list of
    options. Selecting an option (Enter or click) runs on the UI thread, so it
    stores the chosen value and releases the worker's latch directly, then
    dismisses. Esc returns '__back__' (the driver treats that as back/cancel)."""

    def __init__(self, title, subtitle, body, options, layout, status_lines, deliver):
        super().__init__()
        self._title = title
        self._subtitle = subtitle
        self._body = body
        self._options = list(options)            # [(label, value)]
        self._status_lines = status_lines or []  # [(text, rgb|None)]
        self._deliver = deliver                  # callback(value) -> stores + sets latch

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="modal-box"):
            if self._subtitle:
                yield Static(self._subtitle, id="modal-subtitle")
            for text, rgb in self._status_lines:
                yield Static(Text(text, style=_hex(rgb) if rgb else ""), classes="modal-status")
            if self._body:
                yield Static(self._body, classes="modal-body")
            with Vertical(id="modal-options"):
                for i, (label, _v) in enumerate(self._options):
                    yield Button(label, id=f"opt-{i}")

    def on_mount(self) -> None:
        self.query_one("#modal-box").border_title = self._title
        first = self.query("#modal-options Button").first()
        if first:
            first.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self._deliver(self._options[int(event.button.id.removeprefix("opt-"))][1])
        self.dismiss()

    def on_key(self, event) -> None:
        if event.key == "escape":            # Esc = back / cancel
            self._deliver("__back__")
            self.dismiss()
            event.stop()
            return
        # Arrow keys move the highlight between options (Enter/Space/click selects, via
        # Textual's Button). Up/Left = previous, Down/Right = next, wrapping.
        if event.key in ("up", "down", "left", "right"):
            buttons = list(self.query("#modal-options Button"))
            if not buttons:
                return
            try:
                idx = buttons.index(self.focused)
            except ValueError:
                idx = 0
            step = -1 if event.key in ("up", "left") else 1
            buttons[(idx + step) % len(buttons)].focus()
            event.stop()


class ThemeScreen(ModalScreen):
    """Theme picker with a LIVE preview: moving the highlight repaints the whole
    app in that theme on the spot - the app itself is the swatch, which beats any
    thumbnail a terminal could draw. Enter/click keeps the highlighted theme; Esc
    reverts to the one you came in with."""

    def __init__(self, options, current, preview, deliver):
        super().__init__()
        self._options = list(options)   # [(label, theme_name)]
        self._current = current
        self._preview = preview         # callback(name): applies live, UI thread
        self._deliver = deliver

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static("The whole screen previews as you browse. Esc keeps your "
                         "current theme.", id="modal-subtitle")
            with Vertical(id="modal-options"):
                for i, (label, _v) in enumerate(self._options):
                    yield Button(label, id=f"opt-{i}")

    def on_mount(self) -> None:
        self.query_one("#modal-box").border_title = "Theme"
        first = self.query("#modal-options Button").first()
        if first:
            first.focus()

    def on_descendant_focus(self, event) -> None:
        # Focus IS the preview: whatever option the cursor rests on paints the app.
        if isinstance(event.widget, Button) and event.widget.id:
            idx = int(event.widget.id.removeprefix("opt-"))
            self._preview(self._options[idx][1])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self._deliver(self._options[int(event.button.id.removeprefix("opt-"))][1])
        self.dismiss()

    def on_key(self, event) -> None:
        if event.key == "escape":
            self._preview(self._current)     # put the room back the way it was
            self._deliver("__back__")
            self.dismiss()
            event.stop()
            return
        if event.key in ("up", "down", "left", "right"):
            buttons = list(self.query("#modal-options Button"))
            if not buttons:
                return
            try:
                idx = buttons.index(self.focused)
            except ValueError:
                idx = 0
            step = -1 if event.key in ("up", "left") else 1
            buttons[(idx + step) % len(buttons)].focus()
            event.stop()


class APIKeyScreen(ModalScreen):
    """Credential entry kept out of gameplay input and command history."""

    def __init__(self, deliver):
        super().__init__()
        self._deliver = deliver

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="modal-box"):
            yield Static("Saved in the project's private .env file.\n"
                         "Leave blank only for a local provider that needs no key.")
            yield Input(password=True, placeholder="Paste your API key", id="api-key")
            with Vertical(id="modal-options"):
                yield Button("Save", id="key-save")
                yield Button("Cancel", id="key-cancel")

    def on_mount(self) -> None:
        self.query_one("#modal-box").border_title = "Provider API key"
        self.query_one("#api-key", Input).focus()

    def _finish(self, save: bool) -> None:
        field = self.query_one("#api-key", Input)
        result = {"api_key": field.value.strip()} if save else None
        field.value = ""
        self._deliver(result)
        self.dismiss()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._finish(True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self._finish(event.button.id == "key-save")

    def on_key(self, event) -> None:
        if event.key == "escape":
            event.stop()
            self._finish(False)


class NewGameScreen(ModalScreen):
    """Five free-text fields for a new campaign."""

    def __init__(self, deliver):
        super().__init__()
        self._deliver = deliver

    def compose(self) -> ComposeResult:
        with Vertical(id="ng-frame"):
            with VerticalScroll(id="ng-scroll"):
                yield Static("Make this your own. All fields are optional; examples "
                             "are suggestions, not selections.", classes="ng-hint")
                with Vertical(id="ng-create"):
                    yield Static("Name", classes="ng-label")
                    yield Input(placeholder="e.g. Ada, Rowan, Captain Finch", id="ng-name")
                    yield Static("Blank name: Wanderer.", classes="ng-hint")
                    yield Static("Setting & genre (optional)", classes="ng-label")
                    yield Input(placeholder="e.g. steampunk city, space frontier, medieval fantasy", id="ng-setting")
                    yield Static("Blank setting: medieval fantasy.", classes="ng-hint")
                    yield Static("Background & story (optional)", classes="ng-label")
                    yield Static("Who are you? Mention any history or starting gear you want.",
                                 classes="ng-hint")
                    yield TextArea(placeholder="e.g. a retired knight seeking quiet; an airship "
                                   "mechanic with a debt; a botanist far from home", id="ng-background")
                    yield Static("Voice & tone (optional)", classes="ng-label")
                    yield Input(placeholder="e.g. wry, warm, a little hardboiled", id="ng-voice")
                    yield Static("the narrator aims for this; how close it lands depends "
                                 "on your model", classes="ng-hint")
                yield Static("Additional notes (optional)", classes="ng-label")
                yield TextArea(placeholder="e.g. no magic; focus on exploration; "
                               "start aboard a failing airship", id="ng-notes")
            with Horizontal(id="ng-actions"):
                yield Button("Begin", id="ng-begin")
                yield Button("Cancel", id="ng-cancel")

    def on_mount(self) -> None:
        self.query_one("#ng-frame").border_title = "Your story"
        self.query_one("#ng-name", Input).focus()

    # ── actions ─────────────────────────────────────────────────────────────────
    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "ng-cancel":
            self._finish(None)
        elif bid == "ng-begin":
            self._begin()

    def on_key(self, event) -> None:
        if event.key == "escape":
            self._finish(None)
            event.stop()

    def _begin(self) -> None:
        """Read only what the player typed, never the example placeholders."""
        self._finish({
            "name": self.query_one("#ng-name", Input).value.strip(),
            "background": self.query_one("#ng-background", TextArea).text.strip(),
            "tone": self.query_one("#ng-voice", Input).value.strip(),
            "setting": self.query_one("#ng-setting", Input).value.strip(),
            "notes": self.query_one("#ng-notes", TextArea).text.strip(),
        })

    def _finish(self, result) -> None:
        self._deliver(result)
        self.dismiss()


# ── the app == the ui ───────────────────────────────────────────────────────────

class GameApp(App):
    ENABLE_COMMAND_PALETTE = False  # no Ctrl+P palette; keep the footer clean

    # HP and combat animation ticks follow the configured repaint rate.
    _ANIM_DT = 1 / min(120, max(1, config.UI_MAX_FPS or 60))

    # Typewriter pace — constant chars/sec across ALL prose, read from config
    # (UI_TYPEWRITER_CPS; 0 = instant) and switchable in-game via Settings → Text
    # speed. The reveal ticks at 30Hz (not the 120Hz animation clock): each tick
    # re-renders the block and re-runs entity highlighting, and at typewriter
    # speeds 30Hz is visually identical at a quarter of the work. The per-tick
    # char budget derives from the interval, so CPS stays exact.
    _REVEAL_INTERVAL = 1 / 30

    CSS = """
    Screen { layout: vertical; background: $background; }

    /* ── header band (title + live status) ───────────────────────────── */
    #appheader { height: auto; padding: 1 2 0 2; }
    #statusbar { width: 100%; color: $text-muted; }

    /* ── main body: story panel (left) + sidebar host (right) ────────── */
    /* no bottom padding: the story border and the input's own border give the
       separation, so a blank row there was pure dead space. Top pad stays. */
    #body { height: 1fr; padding: 1 2 0 2; }
    /* the bordered card; holds the scrolling transcript + a live stream region. */
    #story {
        width: 1fr; height: 1fr;
        border: round $surface-lighten-2; border-title-color: $accent; border-title-align: left;
        border-subtitle-color: $text-muted; border-subtitle-align: right;
        padding: 1 2; background: $surface;
    }
    /* the transcript is a column of block widgets (not a RichLog): the streaming
       block grows *in place* and stays put — no separate live region, no jump — and
       each block is individually addressable (foundation for clickable/animatable
       widgets later). */
    #transcript {
        width: 100%; height: 1fr; padding: 0; background: $surface;
        scrollbar-color: $surface-lighten-2; scrollbar-background: $surface;
    }
    .blk { width: 100%; height: auto; }
    .blk-narrative, .blk-player, .blk-panel { margin-bottom: 1; }
    /* the loading line stands a bit prouder than ordinary prose */
    .blk-loading { padding: 1 0; text-style: bold; }
    /* the combat-intro banner: full-width, centered, flashes then clears */
    .blk-combat-intro { width: 100%; height: auto; padding: 1 0; margin-bottom: 1; }
    /* sidebar host: no border of its own — it's just a column of cards. */
    #sidebar {
        width: 38; height: 1fr; margin-left: 2;
        background: transparent; padding: 0;
        scrollbar-color: $surface-lighten-2; scrollbar-background: $background;
    }
    /* each module is a borderless Collapsible card: clickable ▶/▼ header, lifts via a
       value step, separated by blank space (editorial "cards", not box-in-box). */
    #sidebar Collapsible {
        height: auto; width: 100%; margin-bottom: 1;
        background: $surface; border: none; padding: 0;
    }
    #sidebar CollapsibleTitle { color: $accent; text-style: bold; padding: 0 1; }
    #sidebar CollapsibleTitle:hover { color: $accent; background: $boost; }
    #sidebar CollapsibleTitle:focus { color: $accent; text-style: bold reverse; }
    #sidebar Collapsible Contents { padding: 1 2 0 2; }
    .card-sub { color: $text-muted; margin-bottom: 1; }
    .card-line { color: $text-muted; }
    .cmd { color: $text-muted; }
    /* Keep the selected description visually separate from the choices. */
    #inspect-list {
        height: auto; max-height: 12; width: 100%;
        background: $surface; border: none; padding: 0;
        scrollbar-color: $surface-lighten-2; scrollbar-background: $surface;
    }
    #inspect-list:focus { border: none; }
    /* Selection is a subtle indicator, not a full fill: a light accent tint with the text
       kept readable and bolded, so a highlighted name (over a coloured entity) stays legible
       instead of being blanked out by a solid accent bar. */
    #inspect-list > .option-list--option-highlighted { background: $accent 30%; color: $text; text-style: bold; }
    #sky {
        width: 26; max-width: 100%; height: 4; margin-bottom: 1;
        overflow: hidden; text-wrap: nowrap; text-overflow: clip;
    }
    #inspect-detail {
        color: $text; background: $primary 12%; border: round $primary;
        padding: 1; margin-bottom: 1; min-height: 5;
        border-title-color: $primary; border-title-style: bold;
    }

    /* ── input + footer ── */
    #cmd {
        height: 3; margin: 0 2; border: round $surface-lighten-2;
        border-title-color: $accent; background: $surface;
    }
    #cmd:focus { border: round $accent; }
    #cmd > .input--suggestion { color: $accent 75%; text-style: italic; }
    #command-matches { display: none; height: auto; margin: 0 2; color: $text-muted; }

    /* ── docked combat panel (replaces the old blocking modal HUD) ───── */
    #combat {
        display: none; height: auto; margin: 0 2;
        border: round $error; border-title-color: $error; border-title-align: center;
        background: $surface; padding: 0 1;
    }
    #combat-enemies { width: 100%; height: auto; }
    #combat-player { width: 100%; height: auto; padding-top: 1; }
    #combat-actions {
        layout: grid; grid-size: 4; grid-columns: 1fr; grid-rows: 1;
        grid-gutter: 1 1; width: 100%; height: auto; padding: 1 0;
    }
    #combat-actions Button {
        height: 1; width: 1fr; min-width: 0; margin: 0; border: none;
        background: $boost; color: $foreground; text-align: center;
    }
    #combat-actions Button:focus { background: $accent; color: $background; text-style: bold; }
    #combat-actions Button:hover { background: $accent 25%; color: $foreground; }
    #combat-input {
        display: none; height: 3; margin: 0; border: round $error;
        border-title-color: $error; background: $surface;
    }
    #combat-input:focus { border: round $accent; }

    /* ── modal (menus) ───────────────────────────────────────────────── */
    ChoiceScreen, APIKeyScreen { align: center middle; background: $background 70%; }
    /* The theme picker previews the WHOLE app live behind it, so its overlay must not
       dim or black out the screen (that hid the preview), and it must centre like the
       menu. The box keeps its own $panel background below, so it stays readable. Without
       these two rules ThemeScreen fell back to defaults: opaque backdrop, box top-left. */
    ThemeScreen { align: center middle; background: transparent; }
    #modal-box {
        width: 60; max-width: 80%; height: auto; max-height: 90%;
        border: round $accent; border-title-color: $accent; border-title-align: center;
        background: $panel; padding: 1 2;
    }
    #modal-subtitle { width: 100%; text-align: center; color: $text-muted; padding-bottom: 1; }
    .modal-status { width: 100%; }
    .modal-body { padding: 1 0; color: $foreground; }
    #modal-options { height: auto; width: 100%; padding-top: 1; }
    #modal-options Button {
        width: 100%; height: 1; margin-bottom: 1; border: none;
        background: $boost; color: $foreground; text-align: center;
    }
    #modal-options Button:focus { background: $accent; color: $background; text-style: bold; }
    #modal-options Button:hover { background: $accent 25%; color: $foreground; }

    /* ── new-game creation form ──────────────────────────────────────── */
    /* Keep Begin/Cancel visible while the form scrolls in shorter terminals. */
    NewGameScreen { align: center middle; background: $background 70%; }
    #ng-frame {
        width: 76; max-width: 92%; height: 90%;
        border: round $accent; border-title-color: $accent; border-title-align: center;
        background: $panel; padding: 1 2;
    }
    #ng-scroll {
        height: 1fr; width: 100%;
        scrollbar-color: $surface-lighten-2; scrollbar-background: $panel;
    }
    #ng-create { height: auto; width: 100%; }
    .ng-label { width: 100%; color: $accent; text-style: bold; padding-top: 1; }
    .ng-hint { width: 100%; color: $text-muted; }
    #ng-scroll Input { width: 100%; }
    #ng-scroll TextArea { width: 100%; height: 5; }
    #ng-scroll Input, #ng-scroll TextArea {
        border: round $border; background: $surface; padding: 0 1;
    }
    #ng-scroll Input:focus, #ng-scroll TextArea:focus { border: round $accent; }
    #ng-actions { height: auto; width: 100%; padding-top: 1; align-horizontal: right; }
    #ng-actions Button {
        border: none; background: $boost; color: $foreground;
        width: auto; min-width: 0; height: 1; margin-left: 1; padding: 0 2;
    }
    #ng-actions Button:focus { background: $accent; color: $background; text-style: bold; }
    #ng-actions Button:hover { background: $accent 25%; color: $foreground; }
    """

    # priority=True so Quit fires even when a modal (e.g. the opening menu) has focus.
    # Only Ctrl+Q is ours (priority so it fires over modals). We deliberately do NOT
    # bind Ctrl+C / Ctrl+X / Ctrl+V / Ctrl+K / Ctrl+Backspace — Textual's Input already
    # uses those for copy / cut / paste / delete-to-end / delete-word, and stealing them
    # both broke editing and made Ctrl+K misbehave. Skip-reveal is "press any key".
    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", key_display="Ctrl+Q", priority=True),
        # Sidebar card reordering: focus a card's header (click or Tab) and bump
        # it. Not drag-and-drop - a TUI earns more from two keys than a drag.
        Binding("ctrl+up", "card_up", "Card up", show=False),
        Binding("ctrl+down", "card_down", "Card down", show=False),
    ]

    def __init__(self, worker=None, theme_name: str | None = None):
        super().__init__()
        # The driver runs here; tests pass a fake worker to exercise the bridge
        # without an LLM. Default is the real game driver.
        if worker is None:
            from game.driver import game_thread
            worker = game_thread
        self._worker = worker
        self._theme_name = theme_name or getattr(config, "UI_THEME", "dark") or "dark"
        if self._theme_name not in palette.THEMES:
            self._theme_name = "dark"
        self._cps = max(0, int(getattr(config, "UI_TYPEWRITER_CPS", 80)))

        # ── bridge state (mirrors pygame GameUI) ───────────────────────────────
        self.running = True
        self.input_ready = threading.Event()
        self.menu_ready = threading.Event()
        self.form_ready = threading.Event()
        self.combat_ready = threading.Event()
        self.combat_text_ready = threading.Event()
        self.combat_intro_ready = threading.Event()
        self.pending_input = ""
        self.menu_choice = ""
        self.form_result: dict | None = None
        self.combat_choice = ""
        self.combat_text = ""
        self.combat_options: list[tuple[str, str]] = []
        self._combat_snapshot: dict | None = None
        self.awaiting_input = False
        self._active_call: CallControl | None = None
        self._read_command = None
        self._turn_checkpoint: list[tuple] | None = None
        self.turn_cancelled = False
        # Input history: up/down in the command box recalls earlier inputs.
        self._hist: list[str] = []
        self._hist_i: int | None = None
        self._hist_draft = ""
        self._allow_empty = False   # honored by on_input_submitted (mirrors pygame)
        self._exiting = False
        self._worker_thread: threading.Thread | None = None

        # ── context for highlighting / status (plain data, read directly) ──────
        self.player_name = ""
        self.known_locations: list[str] = []
        self.known_items: list[str] = []
        self.known_descriptors: list[str] = []
        self.known_npcs: list[str] = []
        self.npc_aliases: dict[str, str] = {}
        self.entity_info: dict[str, str] = {}
        self._status: dict | None = None
        # Scene payload for the sidebar (day/weather/coin/buffs/people/exits/
        # chapter) — one dict pushed by the driver each turn via set_world_state.
        self._world: dict | None = None
        self._quests: list = []
        # Mouse-pointer affordance: on kitty/ghostty we flip the OS pointer to a hand while
        # it's over a clickable entity, so there's real "this is clickable" feedback beyond
        # the underline. Other terminals keep their default (I-beam) — out of our control.
        self._pointer_shapes = _supports_pointer_shapes() and hasattr(self, "_set_pointer_shape")
        self._pointer_clickable = False
        self._inspect_map: dict[str, str] = {}      # OptionList id -> detail text
        self._inspect_by_name: dict[str, str] = {}  # lower name -> OptionList id
        self._inspect_display: dict[str, str] = {}  # OptionList id -> canonical display name
        self._inspect_index: dict[str, str] = {}    # OptionList id -> list position
        self._inspected_name = ""
        # ── HP-bar drain: on damage the bar blinks once (brightens then dims) and
        #    then eases down to the new value, instead of snapping. State machine
        #    driven by one UI-thread timer; idle (timer None) means show the real HP.
        self._hp_timer = None
        self._hp_shown_pct: float | None = None     # displayed % while animating
        self._hp_blink = 0.0                         # 0..1 brightness of the blink
        self._hp_blink_seq: list[float] = []
        self._hp_phase: str | None = None            # "blink" | "drain" | None
        self._hp_drain_step = 0.0

        # ── transcript model: retained blocks so a theme switch can re-render ───
        self._blocks: list[tuple] = []
        self._spinner: Static | None = None        # transient animated "thinking" block
        self._spinner_timer = None
        self._spinner_i = 0
        # ── universal typewriter: ALL new prose (narrative/system/combat) reveals at a
        #    constant chars-per-second, one block at a time (earliest first) — mirrors
        #    the pygame UI (`legacy/ui.py` typewriter_speed). Player echo, panels and the
        #    spinner are instant. A single UI-thread timer drains a reveal queue, so the
        #    pace is identical whether text was streamed or arrived whole. ───────────
        self._reveal_queue: list[_Reveal] = []
        self._reveal_timer = None
        self._reveal_idle = threading.Event()
        self._reveal_idle.set()
        # streaming-narrative scratch (a dynamic reveal item whose text grows live)
        self._live = ""
        self._tw_final: str | None = None
        self._tw_area_intro = False
        self._tw_ending = False
        self._stream_item: _Reveal | None = None
        # ── combat-intro flash: a transient banner that blinks N× then clears, pacing
        #    the worker via `combat_intro_ready` (mirrors the pygame overlay). ─────────
        self._combat_intro_widget: Static | None = None
        self._combat_intro_timer = None
        self._combat_intro_title = ""
        self._combat_intro_seq: list[float] = []   # eased brightness ramp (smooth pulse)

    # ── layout ───────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        with Vertical(id="appheader"):
            yield Static(id="app-title")
            yield Static(id="statusbar")
        with Horizontal(id="body"):
            with Vertical(id="story"):
                yield VerticalScroll(id="transcript")
            with VerticalScroll(id="sidebar"):
                # Each module is a Collapsible (clickable ▶/▼ header) so it minimizes —
                # and stays a discrete widget (foundation for clickable/animated cards).
                with Collapsible(title="World", collapsed=False, id="card-world"):
                    yield Static("", id="sky", expand=False, shrink=False)
                    yield Static("—", id="side-location", classes="card-sub")
                with Collapsible(title="Inspect", collapsed=False, id="card-inspect"):
                    yield Static("Click an underlined name or choose below.", id="inspect-detail",
                                 classes="card-line")
                    yield OptionList(id="inspect-list")
                with Collapsible(title="People here", collapsed=False, id="card-people"):
                    yield Static("No one about.", id="side-people", classes="card-line")
                with Collapsible(title="Ways out", collapsed=False, id="card-ways"):
                    yield Static("No paths charted yet.", id="side-ways", classes="card-line")
                with Collapsible(title="Quests", collapsed=False, id="card-journal"):
                    yield Static("No active quests.", id="side-journal", classes="card-line")
                with Collapsible(title="Commands & tips", collapsed=True, id="card-commands"):
                    for line in _COMMANDS:
                        yield Static(line, classes="cmd")
                    for line in _TIPS:
                        yield Static(line, classes="cmd")
        # The combat panel is DOCKED, not a modal. It sits where the input box does
        # and leaves the transcript above it live and scrollable, which is the whole
        # reason it exists. Hidden until a fight starts.
        with Vertical(id="combat"):
            yield Static("", id="combat-enemies")
            yield Static("", id="combat-player")
            with Horizontal(id="combat-actions"):
                pass
            # The freeform box: combat keeps a text prompt, because "type anything" has
            # to survive a fight. Hidden until [Act] is pressed.
            yield GameInput(placeholder="describe what you do…", id="combat-input")
        # No Footer row: that line belongs to the story. The bindings it used to
        # advertise live in the Commands & tips card instead (owner call 2026-07-16).
        yield Static("", id="command-matches", markup=False)
        yield GameInput(placeholder="What do you do? Type / for commands.", id="cmd",
                    suggester=SuggestFromList(_COMMAND_COMPLETIONS, case_sensitive=False))

    def on_mount(self) -> None:
        # Register a Textual theme per palette theme; apply the configured one.
        for name, d in palette.THEMES.items():
            self.register_theme(_theme_from_palette(name, d))
        self.theme = f"thegame-{self._theme_name}"

        # Swap the terminal's default I-beam for an arrow over the whole app (the
        # I-beam reads as "text editor", not "game"); the hover handler still flips
        # it to a hand over clickable entities. Only works on OSC-22 terminals —
        # elsewhere the pointer is the terminal's own and can't be changed.
        if self._pointer_shapes:
            try:
                self._set_pointer_shape("default")
            except Exception:
                self._pointer_shapes = False

        self.query_one("#story").border_title = "Story"
        self.query_one("#cmd", Input).border_title = ">>"
        self._apply_sidebar_order(getattr(config, "UI_SIDEBAR_ORDER", ""))
        self._update_title()
        self._update_statusbar()
        # Start the driver on its own thread — the analog of safe_game_thread in
        # game_ui.main(). Loops while the driver returns "menu" (Save & main menu).
        self._worker_thread = threading.Thread(target=self._run_worker, daemon=True)
        self._worker_thread.start()

    def _run_worker(self) -> None:
        try:
            while self.running and self._worker(self) == "menu":
                pass
        except Exception:
            traceback.print_exc()
            self.running = False
            self._release_all_waiters()
        # Driver finished (quit) — close the app from the worker side.
        self._from_thread(self._quit_app)

    # ── sidebar card order (player-arranged, persisted to .env) ───────────────
    def _apply_sidebar_order(self, saved: str) -> None:
        """Rebuild the sidebar's card order from a saved comma list of card ids.
        Unknown ids are ignored; cards missing from the list keep their default
        position after the listed ones - so an old .env survives new cards."""
        order = [s for s in (saved or "").split(",") if s]
        if order == ["card-world", "card-people", "card-ways", "card-journal",
                     "card-inspect", "card-commands"]:
            order = []  # Adopt the new default; keep genuinely custom orders.
        if not order:
            return
        try:
            sidebar = self.query_one("#sidebar")
        except Exception:
            return
        cards = {c.id: c for c in sidebar.children if c.id}
        seq = [cards[i] for i in order if i in cards]
        seq += [c for c in sidebar.children if c not in seq]
        for prev, cur in zip(seq, seq[1:]):
            sidebar.move_child(cur, after=prev)

    def _focused_card(self):
        """The sidebar Collapsible the focus currently sits inside, or None."""
        node = self.focused
        while node is not None:
            if isinstance(node, Collapsible) and getattr(node.parent, "id", None) == "sidebar":
                return node
            node = node.parent
        return None

    def action_card_up(self) -> None:
        self._move_card(-1)

    def action_card_down(self) -> None:
        self._move_card(1)

    def _move_card(self, step: int) -> None:
        """Bump the focused card one slot and persist the whole order, so the
        sidebar the player arranged is the sidebar they get next session."""
        card = self._focused_card()
        if card is None:
            return
        sidebar = card.parent
        kids = list(sidebar.children)
        i = kids.index(card)
        j = i + step
        if not (0 <= j < len(kids)):
            return
        if step < 0:
            sidebar.move_child(card, before=kids[j])
        else:
            sidebar.move_child(card, after=kids[j])
        try:
            config.write_env({"UI_SIDEBAR_ORDER":
                              ",".join(c.id or "" for c in sidebar.children)})
        except Exception:
            pass  # a read-only .env shouldn't break the move itself

    def _pal(self) -> dict:
        return palette.THEMES.get(self._theme_name, palette.THEMES["dark"])

    def _update_title(self) -> None:
        """The header line: the game's name at the menu, the character's tale in play."""
        label = f"{self.player_name}'s Tale" if self.player_name else "THE GAME"
        try:
            self.query_one("#app-title", Static).update(
                Text(label, style="bold " + _hex(self._pal()["PROMPT_COLOR"])))
        except Exception:
            pass

    # ── thread-safe marshalling ────────────────────────────────────────────────
    def _from_thread(self, fn, *args) -> None:
        """call_from_thread, tolerant of a tearing-down app so the worker never
        crashes mid-draw on quit."""
        # NB: compare the underlying function, not the bound method — `self._quit_app`
        # makes a *new* bound-method object on every access, so `fn is self._quit_app`
        # is always False. (That bug let a teardown swallow the final quit marshal, so
        # typed /quit & /exit showed the save line but never called self.exit().)
        if not self.running and getattr(fn, "__func__", None) is not GameApp._quit_app:
            return
        if threading.get_ident() == self._thread_id:
            fn(*args)
            return
        try:
            self.call_from_thread(fn, *args)
        except Exception:
            pass

    # ── highlighting / block rendering ─────────────────────────────────────────
    def _render(self, text: str, *, area_intro: bool = False) -> Text:
        """Build a Rich Text with role spans colored from the current theme — the
        Textual analog of pygame's _build_highlights, off the shared spans."""
        theme = self._pal()
        base = _hex(theme["AREA_INTRO_COLOR"]) if area_intro else ""
        rt = Text(text, style=base)
        claimed: set[int] = set()
        for start, end, role, key in highlight.compute_highlight_spans(
            text, player_name=self.player_name, locations=self.known_locations,
            items=self.known_items, descriptors=self.known_descriptors, npcs=self.known_npcs,
            npc_aliases=self.npc_aliases,
        ):
            if not claimed.isdisjoint(range(start, end)):  # first span to claim a position wins
                continue
            color = _hex(theme[_ROLE_KEY[role]])
            # An entity we have an Inspect entry for becomes clickable: underline marks it
            # as interactive, and the @click meta routes a click to action_inspect, which
            # opens it in the sidebar's Inspect card. Flavor highlights (keywords,
            # descriptors) carry no key and stay plain colored text.
            if key and key in self.entity_info:
                rt.stylize(Style(color=color, underline=True,
                                 meta={"@click": f"app.inspect({key!r})"}), start, end)
            else:
                rt.stylize(color, start, end)
            claimed.update(range(start, end))
        return rt

    def _block_renderable(self, b: tuple):
        theme = self._pal()
        kind = b[0]
        if kind == "narrative":
            return self._render(b[1], area_intro=b[2])
        if kind == "player":
            return Text(f"> {b[1]}", style=_hex(theme["PROMPT_COLOR"]))
        if kind == "system":
            return Text(b[1], style=_hex(theme["SYSTEM_COLOR"]))
        if kind == "combat":
            return Text(b[1], style=_hex(theme["HIGHLIGHT_COMBAT"]))
        if kind == "panel":
            # box.SIMPLE = horizontal rules only (no vertical/corner glyphs), so the
            # inline card flows with the prose and avoids Terminal.app's border-gap
            # artifacts on long lines.
            return Panel(b[2], title=b[1], border_style=_hex(theme["HIGHLIGHT_INTERACT"]),
                         title_align="left", box=box.SIMPLE, padding=(0, 1))
        return Text(str(b))

    def _block_widget(self, b: tuple) -> Static:
        return Static(self._block_renderable(b), classes=f"blk blk-{b[0]}")

    def _revealable_text(self, b: tuple) -> str:
        """The string a block types out (player echo carries its '> ' prefix)."""
        return f"> {b[1]}" if b[0] == "player" else b[1]

    def _partial_renderer(self, b: tuple):
        """Return f(revealed_prefix) -> renderable, styled per block kind. Theme is
        captured now; a mid-reveal theme switch is rare and self-corrects on commit."""
        theme = self._pal()
        kind = b[0]
        if kind == "narrative":
            area = b[2]
            return lambda s: self._render(s, area_intro=area)
        if kind == "player":
            return lambda s: Text(s, style=_hex(theme["PROMPT_COLOR"]))
        if kind == "combat":
            return lambda s: Text(s, style=_hex(theme["HIGHLIGHT_COMBAT"]))
        return lambda s: Text(s, style=_hex(theme["SYSTEM_COLOR"]))  # system

    def _transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    def _scroll_end(self, force: bool = False) -> None:
        """Stick to the bottom — but only when the reader is already there. If
        they've scrolled up to re-read, the typewriter must not yank them back;
        new content (a player action, a fresh block) forces the jump."""
        t = self._transcript()
        if force or (t.max_scroll_y - t.scroll_offset.y) <= 6:
            t.scroll_end(animate=False)

    # Retained transcript cap: an all-evening session shouldn't make theme swaps
    # and re-renders ever slower, or memory grow without bound. Oldest blocks
    # fall off the top; the save files keep the real history.
    _MAX_BLOCKS = 300

    def _trim_transcript(self) -> None:
        if self._turn_checkpoint is not None:
            return  # Keep the rollback boundary until the turn is saved.
        over = len(self._blocks) - self._MAX_BLOCKS
        if over <= 0:
            return
        del self._blocks[:over]
        kids = [w for w in self._transcript().children if "blk" in w.classes]
        for w in kids[:over]:
            w.remove()

    def _rerender_all(self) -> None:
        # A theme switch repaints everything fully revealed (no re-animation).
        self._reveal_queue.clear()
        if self._reveal_timer is not None:
            self._reveal_timer.stop()
            self._reveal_timer = None
        self._reveal_idle.set()
        t = self._transcript()
        t.remove_children()
        for b in self._blocks:
            t.mount(self._block_widget(b))
        self._scroll_end(force=True)

    # ── block emission ──────────────────────────────────────────────────────────
    def _emit_instant(self, b: tuple) -> None:
        self._blocks.append(b)
        self._from_thread(self._mount_instant, b)

    def _mount_instant(self, b: tuple) -> None:
        self._transcript().mount(self._block_widget(b))
        self._trim_transcript()
        self._scroll_end(force=b[0] == "player")

    def _emit_animated(self, b: tuple) -> None:
        self._blocks.append(b)
        self._from_thread(self._mount_animated, b)

    def _mount_animated(self, b: tuple) -> None:
        self._clear_spinner()
        w = Static("", classes=f"blk blk-{b[0]}")
        self._transcript().mount(w)
        self._trim_transcript()
        text = self._revealable_text(b)
        self._enqueue_reveal(w, self._partial_renderer(b), lambda: text, dynamic=False)
        self._scroll_end()

    # ── the universal reveal queue (one UI-thread timer, constant CPS) ───────────
    def _enqueue_reveal(self, widget, render, get_text, dynamic) -> _Reveal:
        item = _Reveal(widget, render, get_text, dynamic)
        self._reveal_queue.append(item)
        self._reveal_idle.clear()
        self._set_skip_hint(True)
        if self._reveal_timer is None:
            self._reveal_timer = self.set_interval(self._REVEAL_INTERVAL, self._reveal_tick)
        return item

    def _reveal_tick(self) -> None:
        item = next((it for it in self._reveal_queue if not it.done), None)
        if item is None:                      # queue drained → idle, stop ticking
            self._reveal_queue.clear()
            if self._reveal_timer is not None:
                self._reveal_timer.stop()
                self._reveal_timer = None
            self._set_skip_hint(False)
            self._reveal_idle.set()
            return
        full = item.get_text()
        n = len(full)
        cps = self._cps or 1_000_000  # 0 = instant
        # Catch-up pacing: whatever has already arrived should never take more
        # than ~8s to finish revealing — a long arrival accelerates smoothly
        # while short beats keep the calm base pace.
        cps = max(cps, (n - item.shown) / 8)
        before = int(item.shown)
        item.shown = min(n, item.shown + cps * self._REVEAL_INTERVAL)
        shown = int(item.shown)
        if shown == before and not (shown >= n and item.ended):
            return  # no new character landed this tick — skip the re-render
        item.widget.update(item.render(full[:shown]))
        self._scroll_end()
        # done only when the *final* text is fully shown (dynamic items wait for `ended`)
        if shown >= n and item.ended:
            item.widget.update(item.render(full))
            item.done = True

    def _reveal_all(self) -> None:
        """Snap every queued block to its full current text — the skip action. Dynamic
        (streaming) items that haven't ended yet show all received text and finalize
        once `ended`."""
        for it in self._reveal_queue:
            if it.done:
                continue
            full = it.get_text()
            it.shown = len(full)
            it.widget.update(it.render(full))
            if it.ended:
                it.done = True
        self._scroll_end(force=True)   # an explicit skip means "take me to the end"

    def _set_skip_hint(self, on: bool) -> None:
        # Lives in the story panel's border subtitle — no layout shift when it
        # appears/disappears (the old version was its own line and nudged the UI).
        try:
            self.query_one("#story").border_subtitle = "any key skips…" if on else ""
        except Exception:
            return

    # ── GameUIProtocol: context / status ───────────────────────────────────────
    def set_context(self, player_name, locations, items, npcs=None, info=None) -> None:
        self.player_name = player_name
        self.known_locations = locations
        self.known_items = items
        self.known_descriptors = highlight.extract_location_descriptors(locations)
        self.known_npcs = npcs or []
        self.npc_aliases = {}
        self.entity_info = {k.lower(): v for k, v in (info or {}).items()}
        self._from_thread(self._refresh_inspect)
        self._from_thread(self._update_title)
        self._from_thread(self._update_statusbar)  # the bar shows the player's name

    def set_npc_aliases(self, aliases: dict[str, str] | None = None) -> None:
        self.npc_aliases = dict(aliases or {})

    def set_status(self, hp, max_hp, location, time_label, weapon, armor) -> None:
        prev = self._status
        self._status = dict(hp=hp, max_hp=max_hp, location=location,
                            time_label=time_label, weapon=weapon, armor=armor)
        # Animate the bar only when HP actually drops (combat hit, narrative wound);
        # heals and the first paint just snap. `from_pct` is the old fill % to ease from.
        from_pct = None
        if prev and prev.get("max_hp") and max_hp:
            old = 100 * prev["hp"] / prev["max_hp"]
            new = 100 * hp / max_hp
            if new < old - 0.01:
                from_pct = old
        self._from_thread(self._apply_status, from_pct)

    def _apply_status(self, from_pct) -> None:
        if from_pct is not None:
            self._start_hp_drain(from_pct)
        else:
            self._stop_hp_anim()
            self._update_statusbar()
            self._update_world_card()

    # ── HP-bar drain animation (blink once, then ease down) ─────────────────────
    # Wall-clock durations; the frame counts derive from `_ANIM_DT`, so the look is the
    # same at 60 or 120 FPS — higher just samples the curves more finely. (Originally
    # specced as "brighter over 3 frames, dim over 2" at ~22 FPS; kept the same feel.)
    _HP_BLINK_UP = 0.16      # seconds brightening to the peak
    _HP_BLINK_DOWN = 0.12    # seconds dimming back to none
    _HP_DRAIN_SECS = 0.38    # seconds to ease the whole drop down

    @classmethod
    def _build_blink_ramp(cls) -> list[float]:
        """Eased 0→1→0 brightness ramp for the pre-drain blink, sampled at `_ANIM_DT`."""
        nu = max(1, round(cls._HP_BLINK_UP / cls._ANIM_DT))
        nd = max(1, round(cls._HP_BLINK_DOWN / cls._ANIM_DT))
        up = [math.sin((math.pi / 2) * (i + 1) / nu) for i in range(nu)]    # ease → 1
        down = [math.cos((math.pi / 2) * (i + 1) / nd) for i in range(nd)]  # ease 1 → 0
        return up + down

    def _start_hp_drain(self, from_pct: float) -> None:
        self._hp_shown_pct = from_pct
        self._hp_blink_seq = self._build_blink_ramp()   # quick blink before the drain
        self._hp_blink = 0.0
        self._hp_phase = "blink"
        self._hp_drain_step = 0.0
        if self._hp_timer is None:
            self._hp_timer = self.set_interval(self._ANIM_DT, self._hp_tick)
        self._update_statusbar()   # show the full old bar immediately, pre-blink

    def _hp_tick(self) -> None:
        s = self._status
        if not s or not s["max_hp"] or self._hp_shown_pct is None:
            self._stop_hp_anim()
            return
        target = 100 * s["hp"] / s["max_hp"]
        if self._hp_phase == "blink":
            if self._hp_blink_seq:
                self._hp_blink = self._hp_blink_seq.pop(0)
            else:
                self._hp_blink = 0.0
                self._hp_phase = "drain"
                # ease the whole drop over ~_HP_DRAIN_SECS (min step so tiny hits move)
                self._hp_drain_step = max(
                    0.6, (self._hp_shown_pct - target) * self._ANIM_DT / self._HP_DRAIN_SECS)
        elif self._hp_phase == "drain":
            if self._hp_shown_pct - target <= self._hp_drain_step:
                self._hp_shown_pct = target
                self._update_statusbar()
                self._stop_hp_anim()
                return
            self._hp_shown_pct -= self._hp_drain_step
        self._update_statusbar()

    def _stop_hp_anim(self) -> None:
        if self._hp_timer is not None:
            self._hp_timer.stop()
            self._hp_timer = None
        self._hp_shown_pct = None
        self._hp_blink = 0.0
        self._hp_phase = None

    def _update_statusbar(self) -> None:
        """The top strip only (the World card has its own renderer — the HP drain
        animation repaints this at 120Hz and mustn't drag the sidebar with it).
        Segments drop progressively on narrow windows: buffs, then gear, then
        purse, then the day. HP and location always stay."""
        s = self._status
        if not s:
            return
        theme = self._pal()
        w = self._world or {}
        label = _hex(theme["STATUS_LABEL_COLOR"])
        real_pct = int(100 * s["hp"] / s["max_hp"]) if s["max_hp"] else 0
        # While draining, show the animated value (and a blink brightening the fill).
        disp_pct = int(round(self._hp_shown_pct)) if self._hp_shown_pct is not None else real_pct
        disp_pct = max(0, min(100, disp_pct))
        bar, fill = _hp_bar(disp_pct, theme)
        if self._hp_blink > 0:
            fill = _blend(fill, (255, 255, 255), self._hp_blink)

        day_txt = f"Day {w['day']}, {s['time_label']}" if w.get("day") else s["time_label"]
        segments = [  # (drop_order, [(text, style), …]) — higher numbers drop first
            (0, [("HP ", label), (f"[{bar}] {disp_pct}%", _hex(fill))]),
            (0, [("◆ ", "bold " + label), (s["location"], _hex(theme["HIGHLIGHT_LOCATION"]))]),
            (1, [(day_txt, _hex(theme["HIGHLIGHT_TIME"]))]),
            (2, [("¤ ", "bold " + label),
                 ("—" if w.get("coin") is None else str(w.get("coin", 0)),
                  _hex(theme["HIGHLIGHT_ITEM"]))] if w else []),
            (3, [("⚔" + _VS + " ", "bold " + label),
                 (f"{s['weapon']} / {s['armor']}", _hex(theme["STATUS_VALUE_COLOR"]))]),
            (4, [("✦ ", "bold " + label), (w["buffs"], _hex(theme["HIGHLIGHT_MAGIC"]))]
                if w.get("buffs") else []),
        ]
        segments = [(p, parts) for p, parts in segments if parts]
        width = max(40, (self.size.width or 120) - 4)

        def plain_len(segs):
            return (sum(sum(len(txt) for txt, _ in parts) for _, parts in segs)
                    + 3 * max(0, len(segs) - 1))

        for drop in (4, 3, 2, 1):
            if plain_len(segments) <= width:
                break
            segments = [(p, parts) for p, parts in segments if p != drop]

        t = Text()
        for i, (_, parts) in enumerate(segments):
            if i:
                t.append("   ")
            for txt, style in parts:
                t.append(txt, style=style)
        self.query_one("#statusbar", Static).update(t)

    def _update_world_card(self) -> None:
        """The sidebar scene: place/day/weather/purse lines, the
        People-here roster, and the Ways-out routes."""
        s, w, theme = self._status, self._world, self._pal()
        try:
            sky_w = self.query_one("#sky", Static)
            loc_w = self.query_one("#side-location", Static)
            people_w = self.query_one("#side-people", Static)
            ways_w = self.query_one("#side-ways", Static)
        except Exception:
            return
        if w:
            sky_w.update(_render_sky(w.get("hour", 8.0), w.get("weather", ""),
                                     w.get("day", 1), theme,
                                     season=w.get("season", "")))
        if s:
            loc = Text()
            loc.append(f"{s['location']}\n", style="bold " + _hex(theme["HIGHLIGHT_LOCATION"]))
            loc.append(f"Day {w['day']}, " if w else "", style=_hex(theme["SYSTEM_COLOR"]))
            loc.append(s["time_label"], style=_hex(theme["HIGHLIGHT_TIME"]))
            if w and w.get("weather"):
                loc.append("\nWeather\n", style="bold " + _hex(theme["SYSTEM_COLOR"]))
                loc.append(w["weather"], style=_hex(theme["TEXT_COLOR"]))
            if w:
                loc.append("\nCoin: ", style="bold " + _hex(theme["STATUS_LABEL_COLOR"]))
                loc.append("—" if w.get("coin") is None else str(w["coin"]),
                           style=_hex(theme["HIGHLIGHT_ITEM"]))
                if w.get("buffs"):
                    loc.append(f"\n✦ {w['buffs']}", style=_hex(theme["HIGHLIGHT_MAGIC"]))
            loc_w.update(loc)

        mood_key = {"hostile": "HIGHLIGHT_DANGER", "wary": "HIGHLIGHT_TIME",
                    "neutral": "SYSTEM_COLOR", "friendly": "HIGHLIGHT_NATURE",
                    "loyal": "HIGHLIGHT_NAME"}
        people = (w or {}).get("people") or []
        if people:
            pt = Text()
            for i, (name, mood) in enumerate(people):
                if i:
                    pt.append("\n")
                pt.append("● ", style=_hex(theme[mood_key.get(mood, "SYSTEM_COLOR")]))
                pt.append(name, style=_hex(theme["HIGHLIGHT_NPC"]))
                pt.append(f" — {mood}", style=_hex(theme["SYSTEM_COLOR"]))
            people_w.update(pt)
        else:
            people_w.update(Text("No one about.", style=_hex(theme["SYSTEM_COLOR"])))

        exits = (w or {}).get("exits") or []
        if exits:
            et = Text()
            for i, (direction, place) in enumerate(exits):
                if i:
                    et.append("\n")
                et.append(f"{direction} ", style=_hex(theme["HIGHLIGHT_DIRECTION"]))
                et.append("→ ", style=_hex(theme["STATUS_LABEL_COLOR"]))
                et.append(place, style=_hex(theme["HIGHLIGHT_LOCATION"]))
            ways_w.update(et)
        else:
            ways_w.update(Text("No paths charted yet.", style=_hex(theme["SYSTEM_COLOR"])))

    # ── GameUIProtocol: inspect sidebar (Stage 5A) ──────────────────────────────
    def _refresh_inspect(self) -> None:
        """Rebuild the Inspect list from the highlight context: people, places, items.
        Each row carries the same detail text as the hover map; selecting one shows it
        in the detail pane below. Robust everywhere (works over SSH and in-browser)."""
        try:
            ol = self.query_one("#inspect-list", OptionList)
        except Exception:
            return
        ol.clear_options()
        self._inspect_map.clear()
        self._inspect_by_name.clear()
        self._inspect_display.clear()
        self._inspect_index.clear()
        theme = self._pal()
        n = 0
        pos = 0  # running list position (counts disabled headers too, for click→highlight)

        def add(option) -> int:
            nonlocal pos
            ol.add_option(option)
            here = pos
            pos += 1
            return here

        def section(label: str, names: list[str], role_key: str) -> None:
            nonlocal n
            seen = set()
            rows = []
            for name in names:
                if not name or name.lower() in seen:
                    continue
                seen.add(name.lower())
                detail = self.entity_info.get(name.lower())
                if not detail:
                    continue
                rows.append((name, detail))
            if not rows:
                return
            if pos > 0:  # a blank row sets this group apart from the one above it
                add(Option(Text(""), disabled=True))
            add(Option(Text(label.upper(), style="bold underline " + _hex(theme["PROMPT_COLOR"])),
                       disabled=True))
            for name, detail in rows:
                oid = f"insp-{n}"
                self._inspect_map[oid] = detail
                self._inspect_by_name[name.lower()] = oid
                self._inspect_display[oid] = name
                self._inspect_index[oid] = add(
                    Option(Text(f"  {name}", style=_hex(theme[role_key])), id=oid))
                n += 1

        people = ([self.player_name] if self.player_name else []) + list(self.known_npcs)
        section("People", people, "HIGHLIGHT_NPC")
        section("Places", list(self.known_locations), "HIGHLIGHT_LOCATION")
        section("Items", list(self.known_items), "HIGHLIGHT_ITEM")
        if n == 0:
            add(Option(Text("Nothing known yet.",
                            style=_hex(theme["SYSTEM_COLOR"])), disabled=True))
        selected = self._inspect_by_name.get(self._inspected_name)
        if selected:
            self._show_inspect_detail(selected)
        else:
            self._inspected_name = ""
            pane = self.query_one("#inspect-detail", Static)
            pane.border_title = "Details"
            pane.update("Click an underlined name or choose below.")

    def _show_inspect_detail(self, oid: str, *, scroll: bool = False) -> None:
        detail = self._inspect_map.get(oid)
        if detail is None:
            return
        self._inspected_name = self._inspect_display[oid].lower()
        text = Text(detail, style=_hex(self._pal()["TEXT_COLOR"]))
        text.stylize("bold", 0, len(detail.split("\n", 1)[0]))
        pane = self.query_one("#inspect-detail", Static)
        pane.border_title = "Selected"
        pane.update(text)
        self.query_one("#inspect-list", OptionList).highlighted = self._inspect_index[oid]
        if scroll:
            pane.scroll_visible(top=True, animate=False)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._show_inspect_detail(event.option.id or "", scroll=True)

    def _resolve_inspect_key(self, name: str) -> str:
        raw = (name or "").strip().lower()
        if raw in self._inspect_by_name:
            return raw
        key = normalize_alias(name or "")
        if key:
            for alias, canonical in self.npc_aliases.items():
                if normalize_alias(alias) == key:
                    return canonical.lower()
        return raw

    def action_inspect(self, name: str) -> None:
        """Clicking an underlined entity in the narrative opens it here: expand the
        Inspect card, highlight that row, and show its detail. (No-op for a name we
        have no Inspect entry for — the span wouldn't have been clickable anyway.)"""
        oid = self._inspect_by_name.get(self._resolve_inspect_key(name))
        if not oid:
            return
        if not self.query_one("#sidebar").display:
            self.push_screen(ChoiceScreen(
                self._inspect_display.get(oid, name), "",
                Text(self._inspect_map[oid]), [("Close", "close")],
                "vertical", None, lambda _choice: None,
            ))
            return
        try:
            card = self.query_one("#card-inspect", Collapsible)
        except Exception:
            return
        card.collapsed = False
        self._show_inspect_detail(oid, scroll=True)

    # ── scene state (day / weather / purse / buffs / people / exits) ─────
    def set_world_state(self, scene: dict) -> None:
        """One dict from the driver per turn: day, hour, weather, coin, buffs,
        people [(name, mood)…], and exits [(direction, place)…]."""
        self._world = dict(scene)
        self._from_thread(self._refresh_scene)

    def _refresh_scene(self) -> None:
        self._update_statusbar()
        self._update_world_card()
        self._render_journal(self._quests)

    # ── GameUIProtocol: quest card ──────────────────────────────────────────────
    def set_quests(self, quests) -> None:
        # quests: list[(title, detail)] of the player's active objectives.
        self._from_thread(self._render_journal, list(quests))

    def _render_journal(self, quests) -> None:
        self._quests = list(quests)
        try:
            card = self.query_one("#side-journal", Static)
        except Exception:
            return
        theme = self._pal()
        t = Text()
        if not quests:
            t.append("No active quests.", style=_hex(theme["SYSTEM_COLOR"]))
            card.update(t)
            return
        for i, (title, detail) in enumerate(quests):
            if i:
                t.append("\n")
            t.append(f"▸ {title}\n", style="bold " + _hex(theme["HIGHLIGHT_INTERACT"]))
            # Detail on its own line, no leading indent (the old 3-space indent read as a
            # stray tab); muted so the bold title carries the eye.
            t.append(f"{detail}", style=_hex(theme["SYSTEM_COLOR"]))
        card.update(t)

    # ── GameUIProtocol: transcript output ───────────────────────────────────────
    # Prose types out (narrative/system/combat); the player's own echo, info panels
    # and the spinner are instant — same split as the pygame UI.
    def add_narrative(self, text, area_intro=False, instant=False) -> None:
        # `instant` bypasses the typewriter for catching-up context that should land
        # as a block rather than perform itself (status lines around a resume, etc.).
        (self._emit_instant if instant else self._emit_animated)(("narrative", text, area_intro))

    def add_player_input(self, text) -> None:
        self._emit_instant(("player", text))

    def add_system(self, text, instant=False) -> None:
        (self._emit_instant if instant else self._emit_animated)(("system", text))

    def add_panel(self, title, body) -> None:
        self._emit_instant(("panel", title, body))   # bordered card: never streamed

    def add_combat_text(self, text, animate=True) -> None:
        (self._emit_animated if animate else self._emit_instant)(("combat", text))

    # ── GameUIProtocol: streaming narrative ─────────────────────────────────────
    # The streamed block is just a dynamic reveal item in the same queue: its target
    # text grows as deltas arrive, and the universal typewriter reveals it at the same
    # constant CPS as everything else (so streamed and non-streamed prose look alike).
    def begin_narrative_stream(self) -> None:
        self._live = ""
        self._tw_final = None
        self._tw_area_intro = False
        self._tw_ending = False
        self._from_thread(self._start_stream_reveal)

    def _start_stream_reveal(self) -> None:
        self._clear_spinner()
        w = Static("", classes="blk blk-narrative")
        self._transcript().mount(w)
        self._trim_transcript()
        self._stream_item = self._enqueue_reveal(
            w,
            lambda s: self._render(s, area_intro=self._tw_area_intro if self._tw_ending else False),
            lambda: (self._tw_final if self._tw_ending else self._live),
            dynamic=True,
        )
        self._scroll_end()

    def append_narrative_stream(self, delta) -> None:
        # Worker thread: just grow the accumulator the reveal item reads.
        self._live += delta

    def end_narrative_stream(self, final_text, area_intro=False) -> None:
        # Retain for re-render; flag the dynamic item final so the typewriter can finish.
        self._blocks.append(("narrative", final_text, area_intro))
        self._tw_final = final_text
        self._tw_area_intro = area_intro
        self._tw_ending = True
        if self._stream_item is not None:
            self._stream_item.ended = True
            self._stream_item = None

    def discard_narrative_stream(self) -> None:
        self._from_thread(self._discard_stream)

    def _discard_stream(self) -> None:
        item = self._stream_item
        if item is not None:
            item.done = True
            if item in self._reveal_queue:
                self._reveal_queue.remove(item)
            item.widget.remove()
            self._stream_item = None
        self._live = ""
        self._tw_final = None
        self._tw_ending = False

    def restore_input(self, text: str) -> None:
        self._from_thread(self._restore_input, text)

    def _restore_input(self, text: str) -> None:
        field = self.query_one("#cmd", Input)
        if not field.value:
            field.value = text
            field.cursor_position = len(text)

    def begin_call(self, control: CallControl, read_command) -> None:
        self._from_thread(self._set_call, control, read_command)

    def _set_call(self, control, read_command) -> None:
        self._active_call = control
        self._read_command = read_command

    def end_call(self, control: CallControl) -> None:
        self._from_thread(self._end_call, control)

    def _end_call(self, control) -> None:
        if self._active_call is control:
            if self._turn_checkpoint is not None and control.cancelled.is_set():
                self.turn_cancelled = True
            self._set_call(None, None)

    def begin_turn(self) -> None:
        self._from_thread(self._begin_turn)

    def _begin_turn(self) -> None:
        if self._turn_checkpoint is not None:
            raise RuntimeError("a turn is already open")
        self._turn_checkpoint = list(self._blocks)
        self.turn_cancelled = False

    def end_turn(self, committed: bool) -> None:
        self._from_thread(self._end_turn, committed)

    def _end_turn(self, committed) -> None:
        checkpoint = self._turn_checkpoint
        if checkpoint is None:
            return
        self._turn_checkpoint = None
        if not committed:
            # Preserve read-only commands and failure notices, not fictional results.
            notices = [b for b in self._blocks[len(checkpoint):]
                       if b[0] in {"player", "panel", "system"}
                       and not (b[0] == "system" and str(b[1]).startswith("✦"))]
            self._discard_stream()
            self._clear_spinner()
            self._blocks = checkpoint + notices
            self._rerender_all()
        self._trim_transcript()

    # ── GameUIProtocol: loading indicator ───────────────────────────────────────
    # A transient "thinking…" block; streaming (or stop_loading) removes it.
    def start_loading(self) -> None:
        self._from_thread(self._show_spinner)

    def stop_loading(self) -> None:
        self._from_thread(self._clear_spinner)

    # A rotating-orb spinner (visually larger than a braille dot), brass + bold, that
    # animates while the model thinks.
    _SPINNER_FRAMES = ["◐", "◓", "◑", "◒"]

    def _show_spinner(self) -> None:
        if self._spinner is None:
            self._spinner = Static("", classes="blk blk-loading")
            self._transcript().mount(self._spinner)
            self._spinner_i = 0
            self._spin()  # paint frame 0 immediately
            self._spinner_timer = self.set_interval(0.15, self._spin)
            self._scroll_end()

    def _spin(self) -> None:
        if self._spinner is None:
            return
        theme = self._pal()
        glyph = self._SPINNER_FRAMES[self._spinner_i % len(self._SPINNER_FRAMES)]
        dots = "." * (1 + (self._spinner_i // 2) % 3)
        self._spinner_i += 1
        t = Text()
        t.append(f"{glyph}  ", style="bold " + _hex(theme["PROMPT_COLOR"]))
        t.append(f"thinking{dots}", style=_hex(theme["SYSTEM_COLOR"]))
        self._spinner.update(t)

    def _clear_spinner(self) -> None:
        if self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None
        if self._spinner is not None:
            self._spinner.remove()
            self._spinner = None

    # ── GameUIProtocol: blocking input ──────────────────────────────────────────
    def get_input(self, prompt="", allow_empty=False) -> str:
        self.pending_input = ""
        self._allow_empty = allow_empty
        self.input_ready.clear()
        self.awaiting_input = True
        self._from_thread(self._focus_input)
        self.input_ready.wait()
        self.awaiting_input = False
        return self.pending_input if self.running else ""

    def _focus_input(self) -> None:
        self.query_one("#cmd", Input).focus()

    def show_menu(self, title, options, subtitle="", layout="vertical", body="") -> str:
        self.menu_choice = ""
        self.menu_ready.clear()
        self._from_thread(self.push_screen,
                          ChoiceScreen(title, subtitle, body, options, layout, None,
                                       self._deliver_menu))
        self.menu_ready.wait()
        return self.menu_choice if self.running else ""

    def _deliver_menu(self, value) -> None:
        self.menu_choice = value
        self.menu_ready.set()

    def pick_theme(self) -> str:
        """Blocking theme picker with live preview (see ThemeScreen). Returns the
        chosen theme name, or '__back__' on cancel with the original restored.
        The preview goes through the same repaint path a real theme change uses,
        so what you see while browsing is exactly what you keep."""
        self.menu_choice = ""
        self.menu_ready.clear()
        current = self._theme_name
        options = [(label + (" (current)" if key == current else ""), key)
                   for key, label in palette.THEME_LABELS.items()]
        self._from_thread(self.push_screen,
                          ThemeScreen(options, current, self._preview_theme,
                                      self._deliver_menu))
        self.menu_ready.wait()
        return self.menu_choice if self.running else ""

    def _preview_theme(self, name: str) -> None:
        """Apply a theme immediately - UI thread only (called from ThemeScreen
        focus events; set_theme's marshalling would deadlock from here)."""
        if name in palette.THEMES:
            self._theme_name = name
            self._apply_theme_ui(name)

    def show_new_game_form(self) -> dict | None:
        self.form_result = None
        self.form_ready.clear()
        self._from_thread(self.push_screen,
                          NewGameScreen(self._deliver_form))
        self.form_ready.wait()
        return self.form_result if self.running else None

    def read_api_key(self) -> str | None:
        self.form_result = None
        self.form_ready.clear()
        self._from_thread(self.push_screen, APIKeyScreen(self._deliver_form))
        self.form_ready.wait()
        result = self.form_result
        self.form_result = None
        return result["api_key"] if self.running and result is not None else None

    def _deliver_form(self, value) -> None:
        self.form_result = value
        self.form_ready.set()

    # ── GameUIProtocol: combat ──────────────────────────────────────────────────
    def begin_combat_intro(self, title, flashes=3, interval=0.12) -> None:
        # Flash a banner N× (toggle a Static via set_interval) and only release the
        # worker once the flashes finish, so `wait_for_combat_intro` paces the encounter
        # (the analog of the pygame combat-intro overlay).
        self.combat_intro_ready.clear()
        if not self.running:
            self.combat_intro_ready.set()
            return
        self._from_thread(self._start_combat_intro, title, max(1, flashes), interval)

    # Smooth telegraph: instead of a hard bold↔dim strobe, the banner glows up and back
    # down along an eased (sine) brightness ramp, so the intro reads as a pulse, not a
    # flicker. `_INTRO_FRAME` is the fine tick; `flashes` sets how many pulses. Each pulse
    # lasts ~`_INTRO_PULSE_SECS`; the frame count derives from the tick, so it samples
    # finely at 120 FPS and keeps the same length at 60.
    _INTRO_FRAME = _ANIM_DT
    _INTRO_PULSE_SECS = 0.85
    _INTRO_FRAMES_PER_PULSE = max(2, round(_INTRO_PULSE_SECS / _ANIM_DT))

    @classmethod
    def _build_intro_pulse(cls, flashes: int) -> list[float]:
        n = cls._INTRO_FRAMES_PER_PULSE
        seq: list[float] = []
        for _ in range(max(1, flashes)):
            seq.extend(math.sin(math.pi * i / (n - 1)) for i in range(n))
        return seq

    def _start_combat_intro(self, title, flashes, interval) -> None:
        # UI thread. Guarded so a render bug can never strand the worker on the latch.
        # `interval` is accepted for protocol parity but the smooth pulse paces itself.
        try:
            self._clear_spinner()
            self._combat_intro_title = title
            self._combat_intro_seq = self._build_intro_pulse(flashes)
            w = Static(self._combat_banner(title, 0.0), classes="blk blk-combat-intro")
            self._combat_intro_widget = w
            self._transcript().mount(w)
            self._scroll_end()
            self._combat_intro_timer = self.set_interval(self._INTRO_FRAME,
                                                         self._tick_combat_intro)
        except Exception:
            self._finish_combat_intro()

    def _tick_combat_intro(self) -> None:
        try:
            if not self._combat_intro_seq:
                self._finish_combat_intro()
                return
            b = self._combat_intro_seq.pop(0)
            w = self._combat_intro_widget
            if w is not None:
                w.update(self._combat_banner(self._combat_intro_title, b))
            if not self._combat_intro_seq:
                self._finish_combat_intro()
        except Exception:
            self._finish_combat_intro()

    def _finish_combat_intro(self) -> None:
        # Stop the pulse, drop the transient banner (the "═══ COMBAT ═══" log line from
        # run_combat_ui is the persistent header — same as the pygame overlay vanishing),
        # and ALWAYS release the latch so the worker can never hang on a render bug.
        if self._combat_intro_timer is not None:
            self._combat_intro_timer.stop()
            self._combat_intro_timer = None
        self._combat_intro_seq = []
        if self._combat_intro_widget is not None:
            self._combat_intro_widget.remove()
            self._combat_intro_widget = None
        self.combat_intro_ready.set()

    def _combat_banner(self, title: str, b: float) -> Text:
        # b∈[0,1] brightness: ease the danger color from a faint base up to a vivid peak.
        theme = self._pal()
        danger = theme["HIGHLIGHT_DANGER"]
        dim = _blend(danger, theme["BG_COLOR"], 0.65)
        bright = _blend(danger, (255, 255, 255), 0.30)
        style = _hex(_blend(dim, bright, b))
        if b > 0.55:
            style = "bold " + style
        return Text(f"⚔  {title}  ⚔", style=style, justify="center")

    def wait_for_combat_intro(self) -> None:
        if not self.running:
            return
        self.combat_intro_ready.wait(timeout=10)   # bounded: guards above always fire it

    # ── the docked combat panel ────────────────────────────────────────────────
    # Deliberately NOT a ModalScreen. A modal dims and blocks everything under it,
    # which is exactly the bug: you couldn't read the paragraph that started the
    # fight while choosing how to answer it. This panel takes the input box's slot
    # and leaves the transcript alone.

    def open_combat_panel(self, title) -> None:
        self._from_thread(self._open_combat_panel, title)

    def _open_combat_panel(self, title) -> None:
        panel = self.query_one("#combat")
        panel.border_title = title
        panel.display = True
        self.query_one("#cmd", Input).display = False
        # The panel takes more rows than the follow margin, so new fight lines would
        # land out of sight.
        self.call_after_refresh(self._scroll_end, force=True)

    def close_combat_panel(self) -> None:
        self._from_thread(self._close_combat_panel)

    def _close_combat_panel(self) -> None:
        self.query_one("#combat").display = False
        inp = self.query_one("#cmd", Input)
        inp.display = True
        inp.focus()

    def update_combat_panel(self, snapshot) -> None:
        self._combat_snapshot = snapshot
        self._from_thread(self._render_combat_panel)

    def _render_combat_panel(self) -> None:
        """Enemy roster + your own line. Intent is the important column: it is the
        player's only warning, and the engine has committed to honoring it."""
        snap = self._combat_snapshot
        if not snap:
            return
        theme = self._pal()
        label = _hex(theme["STATUS_LABEL_COLOR"])
        intent_style = {
            "wind_up": ("bold " + _hex(theme["HIGHLIGHT_DANGER"]), "winding up"),
            "guard": (_hex(theme["HIGHLIGHT_TIME"]), "guarding"),
            "attack": (_hex(theme["STATUS_VALUE_COLOR"]), "closing in"),
        }
        t = Text()
        for i, e in enumerate(snap.get("enemies", [])):
            if i:
                t.append("\n")
            if e.get("status"):
                # Out of the fight. Keep it listed but grey it out, so the player
                # can see the shape of what they've done.
                t.append("  ", style=label)
                t.append(f"{e['name']} ({e['status']})", style=_hex(theme["SYSTEM_COLOR"]))
                continue
            pct = int(100 * e["hp"] / e["max_hp"]) if e["max_hp"] else 0
            bar, fill = _hp_bar(pct, theme, width=8)
            t.append("  ")
            t.append(f"{e['name']:<18}", style=_hex(theme["HIGHLIGHT_DANGER"]))
            t.append(f"[{bar}] ", style=_hex(fill))
            t.append(f"{e['hp']}/{e['max_hp']:<4}", style=label)
            style, word = intent_style.get(e.get("intent", "attack"),
                                           (_hex(theme["STATUS_VALUE_COLOR"]), ""))
            t.append(f"  {word}", style=style)
            # What's riding on them, in the fiction's own words. Without this a stunt
            # that set someone on fire would look like it did nothing.
            if e.get("effects"):
                t.append(f"  ✦ {e['effects']}", style=_hex(theme["HIGHLIGHT_MAGIC"]))
        self.query_one("#combat-enemies", Static).update(t)

        p = snap.get("player") or {}
        pt = Text()
        if p:
            pct = int(100 * p["hp"] / p["max_hp"]) if p["max_hp"] else 0
            bar, fill = _hp_bar(pct, theme)
            pt.append("  You  ", style="bold " + label)
            pt.append(f"[{bar}] ", style=_hex(fill))
            pt.append(f"{p['hp']}/{p['max_hp']}", style=label)
            pt.append(f"   ⚔ {p['weapon']}", style=_hex(theme["STATUS_VALUE_COLOR"]))
            pt.append(f"   ⛊ {p['armor']}", style=_hex(theme["STATUS_VALUE_COLOR"]))
            if p.get("buffs"):
                pt.append(f"   ✦ {p['buffs']}", style=_hex(theme["HIGHLIGHT_MAGIC"]))
        self.query_one("#combat-player", Static).update(pt)

    def get_combat_action(self, options, focus=0) -> str:
        self.combat_choice = ""
        self.combat_options = list(options)
        self.combat_ready.clear()
        self._from_thread(self._mount_combat_actions, list(options), focus)
        self.combat_ready.wait()
        # A torn-down UI reads as "flee", the safe disengage, so shutdown never
        # falls through as an invalid action that hands the enemies a free round.
        return "flee" if not self.running else self.combat_choice

    async def _mount_combat_actions(self, options, focus=0) -> None:
        # Async, and both steps are awaited, deliberately: remove_children() only
        # *schedules* the removal, so mounting straight after it lets the pending
        # remove take the new buttons with it and the row ends up empty forever.
        row = self.query_one("#combat-actions", Horizontal)
        self._layout_combat_actions()
        await row.remove_children()
        await row.mount_all([Button(lbl, id=f"cbt-{i}")
                             for i, (lbl, _v) in enumerate(options)])
        # `focus` lets the driver pre-select the last thing you attacked, so hitting
        # it again is Enter-Enter instead of hunting for it every round.
        buttons = list(self.query("#combat-actions Button"))
        if buttons:
            buttons[max(0, min(focus, len(buttons) - 1))].focus()

    def _layout_combat_actions(self) -> None:
        row = self.query_one("#combat-actions")
        row.styles.grid_size_columns = min(4, max(1, (self.size.width - 8) // 18))

    def _deliver_combat(self, value) -> None:
        self.combat_choice = value
        self.combat_ready.set()

    def get_combat_text(self, placeholder="") -> str:
        """The freeform action box, on its own latch so it can't tangle with the main
        input box (Esc there means pause; Esc here means cancel the action)."""
        self.combat_text = ""
        self.combat_text_ready.clear()
        self._from_thread(self._show_combat_input, placeholder)
        self.combat_text_ready.wait()
        self._from_thread(self._hide_combat_input)
        return self.combat_text if self.running else ""

    def _show_combat_input(self, placeholder) -> None:
        inp = self.query_one("#combat-input", Input)
        inp.placeholder = placeholder or "describe what you do…"
        inp.value = ""
        inp.display = True
        inp.focus()

    def _hide_combat_input(self) -> None:
        inp = self.query_one("#combat-input", Input)
        inp.display = False
        inp.value = ""

    def _deliver_combat_text(self, value) -> None:
        self.combat_text = value
        self.combat_text_ready.set()

    def wait_for_text_output(self) -> None:
        # Block until the reveal queue is fully drained (so combat text or a following
        # beat doesn't land on top of a still-typing block). Bounded so a missing
        # finalize can never hang the worker.
        if self.running:
            self._reveal_idle.wait(timeout=20)

    # ── GameUIProtocol: misc ────────────────────────────────────────────────────
    def clear(self) -> None:
        self._blocks.clear()
        self._spinner = None
        self._stream_item = None
        self._from_thread(self._clear_transcript)

    def _clear_transcript(self) -> None:
        self._reveal_queue.clear()
        if self._reveal_timer is not None:
            self._reveal_timer.stop()
            self._reveal_timer = None
        if self._combat_intro_timer is not None:
            self._combat_intro_timer.stop()
            self._combat_intro_timer = None
        self._combat_intro_widget = None
        self._reveal_idle.set()
        self._transcript().remove_children()

    def rehighlight_all(self) -> None:
        self._from_thread(self._rerender_all)

    # ── theming (GameUIProtocol) ────────────────────────────────────────────────
    def set_theme(self, name: str) -> None:
        if name not in palette.THEMES:
            return
        self._theme_name = name
        self._from_thread(self._apply_theme_ui, name)

    def get_theme_name(self) -> str:
        return self._theme_name

    def set_typewriter_cps(self, cps: int) -> None:
        self._cps = max(0, int(cps))   # 0 = instant

    def get_typewriter_cps(self) -> int:
        return self._cps

    def _apply_theme_ui(self, name: str) -> None:
        self.theme = f"thegame-{name}"        # swaps all chrome (borders/panels/footer)
        self._update_title()
        self._update_statusbar()
        self._update_world_card()
        self._render_journal(self._quests)
        self._refresh_inspect()
        self._rerender_all()                  # recolour narrative for the new theme

    def _release_all_waiters(self) -> None:
        self.input_ready.set()
        self.menu_ready.set()
        self.form_ready.set()
        self.combat_ready.set()
        self.combat_text_ready.set()
        self.combat_intro_ready.set()

    # ── input / shutdown handlers (UI thread) ──────────────────────────────────
    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "cmd":
            value = event.value.lower()
            matches = [c for c in _COMMAND_COMPLETIONS if c.startswith(value)] \
                if value.startswith("/") and not any(c.isspace() for c in value) else []
            hint = self.query_one("#command-matches", Static)
            hint.update("  ".join(matches) + "   Right arrow completes" if matches else "")
            hint.display = bool(matches)
        # Typing any character while text is revealing skips the animation (the char
        # still lands in the box, so the player just keeps typing their command).
        if event.value and not self._reveal_idle.is_set():
            self._reveal_all()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # The combat freeform box has its own latch and its own Input widget.
        if event.input.id == "combat-input":
            self._deliver_combat_text(event.value.strip())
            event.stop()
            return
        if event.input.id != "cmd":
            return
        if not self.awaiting_input:
            if self._active_call is None or not event.value.strip().startswith("/"):
                return
            command = event.value.strip()[1:]
            if command.lower() == "cancel":
                self._active_call.cancel()
                self._discard_stream()
                self.add_system("Cancellation requested. Waiting for the connection to stop...", instant=True)
            else:
                result = self._read_command(command)
                if result is None:
                    self.add_system("While thinking, use read-only commands or /cancel. Other commands must wait.", instant=True)
                    return  # Keep blocked commands in the field.
                self.add_panel("Saved state", result)
            event.input.value = ""
            event.stop()
            return
        # Enter while text is still typing out = skip the reveal, not a (blank) submit.
        if not self._reveal_idle.is_set():
            self._reveal_all()
            if event.value == "":
                return
        # Strip ends (so " /help" still registers) and honor allow_empty: a blank line
        # is ignored on a normal turn (matches pygame) but submitted where the driver
        # asked for it (character-creation prompts pass allow_empty=True for defaults).
        value = event.value.strip()
        if not value and not self._allow_empty:
            event.input.value = ""
            return
        if value and (not self._hist or self._hist[-1] != value):
            self._hist.append(value)
        self._hist_i = None
        self._hist_draft = ""
        self.awaiting_input = False
        self.pending_input = value
        event.input.value = ""
        self.input_ready.set()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        # Only the docked combat panel has buttons on the main screen; menus and the
        # new-game form are modals that handle their own.
        if event.button.id and event.button.id.startswith("cbt-"):
            idx = int(event.button.id.removeprefix("cbt-"))
            if 0 <= idx < len(self.combat_options):
                self._deliver_combat(self.combat_options[idx][1])
            event.stop()

    def on_key(self, event) -> None:
        # Any key skips the typewriter while it's revealing (Enter/space/etc.). Printable
        # keys are consumed by the focused Input first (handled in on_input_changed); this
        # catches the rest (e.g. Escape — which skips here instead of opening Pause).
        if not self._reveal_idle.is_set():
            self._reveal_all()
            event.stop()
            return

        # The freeform action box is open: Esc cancels it and hands the round back,
        # rather than fleeing or opening the pause menu.
        if not self.combat_text_ready.is_set() and self.query("#combat-input").first() \
                and self.query_one("#combat-input", Input).display:
            if event.key == "escape":
                self._deliver_combat_text("")
                event.stop()
                return

        # Combat panel is up: arrows walk the action row, Esc reads as back/cancel
        # (the engine turns that into a flee, never a free round for the enemies).
        if self.combat_options and not self.combat_ready.is_set():
            if event.key == "escape":
                self._deliver_combat("__back__")
                event.stop()
                return
            if event.key in ("left", "right", "up", "down"):
                buttons = list(self.query("#combat-actions Button"))
                if buttons:
                    try:
                        i = buttons.index(self.focused)
                    except ValueError:
                        i = 0
                    stride = (self.query_one("#combat-actions").styles.grid_size_columns
                              if event.key in ("up", "down") else 1)
                    step = -stride if event.key in ("up", "left") else stride
                    buttons[(i + step) % len(buttons)].focus()
                    event.stop()
                    return
        # Up/Down in the input box walk the input history (newest first). The Input
        # widget doesn't use these keys, so they bubble up here.
        if event.key in ("up", "down") and self.awaiting_input and self._hist:
            try:
                inp = self.query_one("#cmd", Input)
            except Exception:
                return
            if self.focused is inp:
                if event.key == "up":
                    if self._hist_i is None:
                        self._hist_draft = inp.value
                    self._hist_i = (len(self._hist) - 1 if self._hist_i is None
                                    else max(0, self._hist_i - 1))
                elif self._hist_i is None:
                    return
                else:
                    self._hist_i += 1
                    if self._hist_i >= len(self._hist):
                        self._hist_i = None
                        inp.value = self._hist_draft
                        inp.cursor_position = len(inp.value)
                        event.stop()
                        return
                inp.value = self._hist[self._hist_i]
                inp.cursor_position = len(inp.value)
                event.stop()
                return
        # Esc mid-play opens the pause menu (driver maps PAUSE_SENTINEL → pause_menu).
        if event.key == "escape" and self.awaiting_input:
            self.awaiting_input = False
            self.pending_input = PAUSE_SENTINEL
            self.input_ready.set()
            event.stop()

    def on_resize(self, event: events.Resize) -> None:
        # Narrow window: the story column comes first — fold the sidebar away and
        # let the status bar drop its lower-priority segments.
        try:
            self.query_one("#sidebar").display = event.size.width >= 92
        except Exception:
            pass
        self._update_statusbar()
        if self.query("#combat-actions"):
            self._layout_combat_actions()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        # Show a hand pointer over inspectable entities (spans carrying an `@click` meta).
        # Textual's own pointer system is per-widget, so it can't tell an entity from the
        # prose around it; we drive it per-character off the style under the cursor.
        if not self._pointer_shapes:
            return
        style = getattr(event, "style", None)
        clickable = bool(style and style.meta.get("@click"))
        if clickable != self._pointer_clickable:
            self._pointer_clickable = clickable
            try:
                self._set_pointer_shape("pointer" if clickable else "default")
            except Exception:
                self._pointer_shapes = False   # terminal balked — stop trying

    def on_unmount(self) -> None:
        # Don't leave a hand pointer behind on the way out.
        if self._pointer_shapes and self._pointer_clickable:
            try:
                self._set_pointer_shape("default")
            except Exception:
                pass

    def action_quit(self) -> None:
        self._quit_app()

    def _quit_app(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        if self._active_call is not None:
            self._active_call.cancel()
        self.running = False
        self._release_all_waiters()
        self.exit()
