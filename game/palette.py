"""Shared, toolkit-free color data for every front-end.

This module imports **no** UI toolkit.

- pygame (`legacy/ui.py`) does `from game.palette import *` to get these as module
  globals, then `apply_theme()` swaps them (it keeps living in `legacy/ui.py` because
  it mutates that module's globals, which the render code reads at call time).
- Textual (`game/tui.py`) reads `THEMES[name]` directly and maps the role
  keys (`HIGHLIGHT_*`, `BG_COLOR`, …) to a Textual theme / CSS variables.

Color values are `(r, g, b)` or `(r, g, b, a)` tuples. `THEME_KEYS` lists the
themeable names; a theme is a dict of overrides applied over the dark defaults.

DESIGN LANGUAGE (holds in every theme, so a player can switch without relearning):
- One SIGNATURE hue owns the player & interaction (name, prompt, usable things).
- A counter family owns the WORLD (places, nature, directions) — always separable
  from the signature at a glance.
- Danger/combat is always the theme's hottest red-family. Magic is always the odd
  one out (violet/blue family). System text is muted, never competing with prose.
- Layers stack: app background (deepest) < story surface < panels < buttons.
- Body text targets ~10:1 contrast on its surface; accents ≥ 4.5:1.
- The HP bar blends STATUS_HP_GOOD → STATUS_HP_FILL as health falls, so full
  health never reads as a wound.
"""

# ══════════════════════════════════════════════════════════════════════════════
# DARK — "Ink & Brass". The default. Near-black blue-leaning neutrals so the
# accents genuinely pop: bright brass for the player, minted sage for the world,
# coral for danger. Higher accent chroma than the surfaces, never neon.
# ══════════════════════════════════════════════════════════════════════════════

# ── base surface ──────────────────────────────────────────────────────────────
BG_COLOR = (21, 23, 27)                  # story surface
TEXT_COLOR = (226, 228, 232)             # soft near-white body text

# ── input bar ─────────────────────────────────────────────────────────────────
INPUT_BG = (11, 12, 15)                  # app background — deepest layer
INPUT_BORDER = (58, 64, 76)
INPUT_TEXT = (226, 228, 232)
INPUT_SELECTION_BG = (44, 52, 66)

# ── menus ─────────────────────────────────────────────────────────────────────
MENU_OVERLAY = (8, 9, 12, 200)
MENU_PANEL_BG = (26, 29, 35)
MENU_PANEL_BORDER = (58, 64, 76)
MENU_BUTTON_BG = (35, 39, 48)
MENU_BUTTON_HOVER = (51, 58, 71)
MENU_BUTTON_TEXT = (226, 228, 232)

# ── accents ───────────────────────────────────────────────────────────────────
PROMPT_COLOR = (232, 176, 78)            # the signature: bright brass
SYSTEM_COLOR = (147, 156, 168)
CURSOR_COLOR = (232, 176, 78)

# ── command toolbar (legacy pygame layout constants ride along) ───────────────
HINT_PANEL_BG = (26, 29, 35, 150)
HINT_PANEL_BORDER = (58, 64, 76, 110)
HINT_LABEL_COLOR = (124, 134, 148)
HINT_TEXT_COLOR = (96, 106, 120)
HINT_EDGE_GAP = 12
HINT_TEXT_GAP = 16

# ── narrative highlights ──────────────────────────────────────────────────────
HIGHLIGHT_NAME = (240, 188, 94)          # the player — brightest brass
HIGHLIGHT_NPC = (217, 142, 74)           # people — warm ochre
HIGHLIGHT_LOCATION = (111, 211, 178)     # named places — minted sage, pops on dark
HIGHLIGHT_ITEM = (217, 194, 122)         # carried/known items — pale gold
HIGHLIGHT_DESCRIPTOR = (94, 122, 114)    # words from place names — dim cool
HIGHLIGHT_TIME = (227, 201, 143)         # time of day / light
HIGHLIGHT_DANGER = (240, 126, 114)       # violence / threat — coral
HIGHLIGHT_INTERACT = (232, 176, 78)      # usable features — brass (interaction)
HIGHLIGHT_DIRECTION = (127, 183, 168)    # compass headings — cool
HIGHLIGHT_NATURE = (140, 199, 159)       # terrain / weather — leaf
HIGHLIGHT_MAGIC = (180, 155, 224)        # the arcane — clear violet
HIGHLIGHT_COMBAT = (240, 138, 128)       # combat log text

# base tint for a whole block describing a newly-entered area
AREA_INTRO_COLOR = (179, 164, 136)

# ── persistent status bar (top) ───────────────────────────────────────────────
STATUS_BAR_BG = (20, 22, 26)
STATUS_BAR_BORDER = (58, 64, 76)
STATUS_LABEL_COLOR = (124, 134, 148)
STATUS_VALUE_COLOR = (201, 207, 216)
STATUS_HP_BG = (38, 34, 41)
STATUS_HP_GOOD = (127, 198, 140)         # full-health end of the bar (leaf green)
STATUS_HP_FILL = (224, 101, 92)          # empty-health end (hot coral)

# ── entity detail: pygame hover tooltip / Textual Inspect card ────────────────
TOOLTIP_BG = (26, 29, 35, 248)
TOOLTIP_BORDER = (58, 64, 76)
TOOLTIP_TITLE_COLOR = (232, 176, 78)
TOOLTIP_TEXT_COLOR = (201, 207, 216)

PARAGRAPH_GAP = 10


# ── themes ────────────────────────────────────────────────────────────────────
THEME_KEYS = [
    "BG_COLOR", "TEXT_COLOR", "INPUT_BG", "INPUT_BORDER", "INPUT_TEXT",
    "INPUT_SELECTION_BG", "MENU_OVERLAY", "MENU_PANEL_BG", "MENU_PANEL_BORDER",
    "MENU_BUTTON_BG", "MENU_BUTTON_HOVER", "MENU_BUTTON_TEXT", "PROMPT_COLOR",
    "SYSTEM_COLOR", "CURSOR_COLOR", "HINT_PANEL_BG", "HINT_PANEL_BORDER",
    "HINT_LABEL_COLOR", "HINT_TEXT_COLOR", "HIGHLIGHT_NAME", "HIGHLIGHT_NPC",
    "HIGHLIGHT_LOCATION", "HIGHLIGHT_ITEM", "HIGHLIGHT_DESCRIPTOR", "HIGHLIGHT_TIME",
    "HIGHLIGHT_DANGER", "HIGHLIGHT_INTERACT", "HIGHLIGHT_DIRECTION", "HIGHLIGHT_NATURE",
    "HIGHLIGHT_MAGIC", "HIGHLIGHT_COMBAT", "AREA_INTRO_COLOR", "STATUS_BAR_BG",
    "STATUS_BAR_BORDER", "STATUS_LABEL_COLOR", "STATUS_VALUE_COLOR", "STATUS_HP_BG",
    "STATUS_HP_GOOD", "STATUS_HP_FILL", "TOOLTIP_BG", "TOOLTIP_BORDER",
    "TOOLTIP_TITLE_COLOR", "TOOLTIP_TEXT_COLOR",
]

_THEME_DARK = {k: globals()[k] for k in THEME_KEYS}

# ══════════════════════════════════════════════════════════════════════════════
# LIGHT — "Daybook". A usable off-white: warm paper-grey (not yellow parchment,
# not clinical white), ink text, and accents deepened until every one clears
# readable contrast on cream. Signature is deep brass ink; the world is pine
# and slate-blue; danger is sealing-wax red.
# ══════════════════════════════════════════════════════════════════════════════
_THEME_LIGHT = {**_THEME_DARK, **{
    "BG_COLOR": (247, 245, 240), "TEXT_COLOR": (43, 46, 51),
    "INPUT_BG": (237, 235, 230), "INPUT_BORDER": (198, 194, 182),
    "INPUT_TEXT": (43, 46, 51), "INPUT_SELECTION_BG": (203, 216, 232),
    "MENU_OVERLAY": (60, 58, 50, 140), "MENU_PANEL_BG": (255, 254, 250),
    "MENU_PANEL_BORDER": (198, 194, 182), "MENU_BUTTON_BG": (231, 228, 220),
    "MENU_BUTTON_HOVER": (216, 212, 201), "MENU_BUTTON_TEXT": (43, 46, 51),
    "PROMPT_COLOR": (154, 106, 20), "SYSTEM_COLOR": (107, 112, 120),
    "CURSOR_COLOR": (43, 46, 51),
    "HINT_PANEL_BG": (231, 228, 220, 150), "HINT_PANEL_BORDER": (198, 194, 182, 120),
    "HINT_LABEL_COLOR": (120, 116, 104), "HINT_TEXT_COLOR": (150, 146, 132),
    "HIGHLIGHT_NAME": (138, 93, 11), "HIGHLIGHT_NPC": (168, 84, 35),
    "HIGHLIGHT_LOCATION": (31, 122, 104), "HIGHLIGHT_ITEM": (122, 100, 16),
    "HIGHLIGHT_DESCRIPTOR": (141, 138, 126), "HIGHLIGHT_TIME": (160, 118, 21),
    "HIGHLIGHT_DANGER": (192, 61, 51), "HIGHLIGHT_INTERACT": (20, 112, 126),
    "HIGHLIGHT_DIRECTION": (61, 110, 158), "HIGHLIGHT_NATURE": (78, 125, 46),
    "HIGHLIGHT_MAGIC": (122, 79, 176), "HIGHLIGHT_COMBAT": (192, 61, 51),
    "AREA_INTRO_COLOR": (122, 99, 56),
    "STATUS_BAR_BG": (231, 228, 220), "STATUS_BAR_BORDER": (198, 194, 182),
    "STATUS_LABEL_COLOR": (133, 129, 116), "STATUS_VALUE_COLOR": (58, 61, 66),
    "STATUS_HP_BG": (220, 211, 200), "STATUS_HP_GOOD": (79, 157, 92),
    "STATUS_HP_FILL": (192, 70, 60),
    "TOOLTIP_BG": (255, 254, 250, 250), "TOOLTIP_BORDER": (192, 188, 176),
    "TOOLTIP_TITLE_COLOR": (138, 93, 11), "TOOLTIP_TEXT_COLOR": (70, 73, 78),
}}

# ══════════════════════════════════════════════════════════════════════════════
# EARTHY — "Hearth". A fire-warmed cabin at night: umber-brown surfaces, warm
# cream text, and accents drawn from the room itself — honey lamplight for the
# player, moss for the world, copper for people, brick for danger. Everything
# sits close and warm; nothing is cold or blue.
# ══════════════════════════════════════════════════════════════════════════════
_THEME_EARTHY = {**_THEME_DARK, **{
    "BG_COLOR": (42, 33, 26), "TEXT_COLOR": (239, 226, 204),
    "INPUT_BG": (26, 20, 15), "INPUT_BORDER": (92, 74, 58),
    "INPUT_TEXT": (239, 226, 204), "INPUT_SELECTION_BG": (74, 58, 46),
    "MENU_OVERLAY": (18, 13, 9, 210), "MENU_PANEL_BG": (51, 40, 33),
    "MENU_PANEL_BORDER": (92, 74, 58), "MENU_BUTTON_BG": (62, 49, 39),
    "MENU_BUTTON_HOVER": (85, 68, 54), "MENU_BUTTON_TEXT": (239, 226, 204),
    "PROMPT_COLOR": (232, 169, 62), "SYSTEM_COLOR": (179, 161, 138),
    "CURSOR_COLOR": (232, 169, 62),
    "HINT_PANEL_BG": (51, 40, 33, 140), "HINT_PANEL_BORDER": (92, 74, 58, 100),
    "HINT_LABEL_COLOR": (154, 136, 112), "HINT_TEXT_COLOR": (128, 112, 92),
    "HIGHLIGHT_NAME": (242, 184, 75), "HIGHLIGHT_NPC": (208, 126, 62),
    "HIGHLIGHT_LOCATION": (157, 187, 114), "HIGHLIGHT_ITEM": (217, 179, 106),
    "HIGHLIGHT_DESCRIPTOR": (138, 122, 98), "HIGHLIGHT_TIME": (229, 192, 123),
    "HIGHLIGHT_DANGER": (224, 106, 80), "HIGHLIGHT_INTERACT": (201, 138, 59),
    "HIGHLIGHT_DIRECTION": (163, 177, 131), "HIGHLIGHT_NATURE": (143, 175, 99),
    "HIGHLIGHT_MAGIC": (192, 143, 191), "HIGHLIGHT_COMBAT": (232, 117, 96),
    "AREA_INTRO_COLOR": (201, 174, 126),
    "STATUS_BAR_BG": (46, 36, 29), "STATUS_BAR_BORDER": (92, 74, 58),
    "STATUS_LABEL_COLOR": (154, 136, 112), "STATUS_VALUE_COLOR": (227, 212, 188),
    "STATUS_HP_BG": (58, 42, 34), "STATUS_HP_GOOD": (150, 181, 101),
    "STATUS_HP_FILL": (222, 95, 72),
    "TOOLTIP_BG": (51, 40, 33, 248), "TOOLTIP_BORDER": (92, 74, 58),
    "TOOLTIP_TITLE_COLOR": (232, 169, 62), "TOOLTIP_TEXT_COLOR": (227, 212, 188),
}}

# ══════════════════════════════════════════════════════════════════════════════
# CYBER — "Neon Rain". Deep violet-black under signage. One clean neon triad
# with strict ownership: electric CYAN is the player and everything usable,
# hot MAGENTA is other people, acid LIME is the world's places. Amber for
# goods, alarm red for danger, ultraviolet for tech/the arcane. The base stays
# desaturated so the neon reads as glow, not noise.
# ══════════════════════════════════════════════════════════════════════════════
_THEME_CYBER = {**_THEME_DARK, **{
    "BG_COLOR": (18, 18, 30), "TEXT_COLOR": (205, 211, 225),
    "INPUT_BG": (7, 7, 14), "INPUT_BORDER": (52, 52, 90),
    "INPUT_TEXT": (205, 211, 225), "INPUT_SELECTION_BG": (34, 49, 92),
    "MENU_OVERLAY": (4, 4, 10, 210), "MENU_PANEL_BG": (23, 23, 38),
    "MENU_PANEL_BORDER": (52, 52, 90), "MENU_BUTTON_BG": (31, 31, 51),
    "MENU_BUTTON_HOVER": (46, 46, 77), "MENU_BUTTON_TEXT": (205, 211, 225),
    "PROMPT_COLOR": (79, 216, 235), "SYSTEM_COLOR": (124, 134, 163),
    "CURSOR_COLOR": (111, 227, 242),
    "HINT_PANEL_BG": (23, 23, 38, 150), "HINT_PANEL_BORDER": (52, 52, 90, 110),
    "HINT_LABEL_COLOR": (96, 106, 140), "HINT_TEXT_COLOR": (74, 84, 116),
    "HIGHLIGHT_NAME": (111, 227, 242), "HIGHLIGHT_NPC": (230, 103, 192),
    "HIGHLIGHT_LOCATION": (159, 232, 112), "HIGHLIGHT_ITEM": (232, 197, 88),
    "HIGHLIGHT_DESCRIPTOR": (86, 96, 127), "HIGHLIGHT_TIME": (217, 169, 79),
    "HIGHLIGHT_DANGER": (255, 85, 102), "HIGHLIGHT_INTERACT": (79, 216, 235),
    "HIGHLIGHT_DIRECTION": (99, 184, 199), "HIGHLIGHT_NATURE": (127, 203, 143),
    "HIGHLIGHT_MAGIC": (168, 125, 255), "HIGHLIGHT_COMBAT": (255, 110, 124),
    "AREA_INTRO_COLOR": (139, 150, 184),
    "STATUS_BAR_BG": (18, 18, 30), "STATUS_BAR_BORDER": (52, 52, 90),
    "STATUS_LABEL_COLOR": (106, 116, 146), "STATUS_VALUE_COLOR": (194, 201, 220),
    "STATUS_HP_BG": (28, 21, 48), "STATUS_HP_GOOD": (86, 216, 160),
    "STATUS_HP_FILL": (255, 77, 94),
    "TOOLTIP_BG": (23, 23, 38, 248), "TOOLTIP_BORDER": (52, 52, 90),
    "TOOLTIP_TITLE_COLOR": (79, 216, 235), "TOOLTIP_TEXT_COLOR": (194, 201, 220),
}}

# ══════════════════════════════════════════════════════════════════════════════
# WISTERIA — "Dusk Garden". An aubergine evening: slate-violet surfaces,
# lavender-white text. The player is wisteria bloom, people are garden rose,
# the world is leaf green, and magic — for once — is a luminous pale sky-blue,
# the odd light in a purple dusk.
# ══════════════════════════════════════════════════════════════════════════════
_THEME_WISTERIA = {**_THEME_DARK, **{
    "BG_COLOR": (29, 24, 40), "TEXT_COLOR": (228, 222, 240),
    "INPUT_BG": (15, 12, 22), "INPUT_BORDER": (74, 63, 107),
    "INPUT_TEXT": (228, 222, 240), "INPUT_SELECTION_BG": (58, 47, 88),
    "MENU_OVERLAY": (10, 8, 16, 205), "MENU_PANEL_BG": (36, 30, 51),
    "MENU_PANEL_BORDER": (74, 63, 107), "MENU_BUTTON_BG": (47, 39, 67),
    "MENU_BUTTON_HOVER": (66, 55, 96), "MENU_BUTTON_TEXT": (228, 222, 240),
    "PROMPT_COLOR": (201, 160, 240), "SYSTEM_COLOR": (154, 146, 179),
    "CURSOR_COLOR": (215, 179, 250),
    "HINT_PANEL_BG": (36, 30, 51, 150), "HINT_PANEL_BORDER": (74, 63, 107, 110),
    "HINT_LABEL_COLOR": (131, 123, 160), "HINT_TEXT_COLOR": (104, 97, 130),
    "HIGHLIGHT_NAME": (215, 179, 250), "HIGHLIGHT_NPC": (224, 148, 184),
    "HIGHLIGHT_LOCATION": (143, 208, 168), "HIGHLIGHT_ITEM": (217, 192, 138),
    "HIGHLIGHT_DESCRIPTOR": (110, 103, 135), "HIGHLIGHT_TIME": (216, 193, 147),
    "HIGHLIGHT_DANGER": (239, 122, 133), "HIGHLIGHT_INTERACT": (179, 146, 232),
    "HIGHLIGHT_DIRECTION": (127, 184, 165), "HIGHLIGHT_NATURE": (147, 192, 143),
    "HIGHLIGHT_MAGIC": (159, 211, 232), "HIGHLIGHT_COMBAT": (240, 134, 148),
    "AREA_INTRO_COLOR": (176, 164, 146),
    "STATUS_BAR_BG": (27, 22, 38), "STATUS_BAR_BORDER": (74, 63, 107),
    "STATUS_LABEL_COLOR": (131, 123, 160), "STATUS_VALUE_COLOR": (207, 200, 224),
    "STATUS_HP_BG": (36, 30, 51), "STATUS_HP_GOOD": (133, 199, 149),
    "STATUS_HP_FILL": (229, 103, 112),
    "TOOLTIP_BG": (36, 30, 51, 248), "TOOLTIP_BORDER": (74, 63, 107),
    "TOOLTIP_TITLE_COLOR": (201, 160, 240), "TOOLTIP_TEXT_COLOR": (207, 200, 224),
}}

# ══════════════════════════════════════════════════════════════════════════════
# MATCHA — "Tea House". A light theme with green warmth: stone-and-straw
# surfaces, deep leaf-ink text. The player is whisked matcha, people are
# toasted grain, the world is pine and stream-blue. Calm on the eyes for long
# daytime sessions; the danger red is the only hot thing in the room.
# ══════════════════════════════════════════════════════════════════════════════
_THEME_MATCHA = {**_THEME_DARK, **{
    "BG_COLOR": (242, 241, 230), "TEXT_COLOR": (51, 56, 46),
    "INPUT_BG": (233, 231, 218), "INPUT_BORDER": (185, 184, 160),
    "INPUT_TEXT": (51, 56, 46), "INPUT_SELECTION_BG": (196, 214, 192),
    "MENU_OVERLAY": (56, 60, 48, 140), "MENU_PANEL_BG": (250, 249, 240),
    "MENU_PANEL_BORDER": (185, 184, 160), "MENU_BUTTON_BG": (223, 221, 203),
    "MENU_BUTTON_HOVER": (207, 205, 182), "MENU_BUTTON_TEXT": (51, 56, 46),
    "PROMPT_COLOR": (94, 125, 40), "SYSTEM_COLOR": (111, 117, 101),
    "CURSOR_COLOR": (51, 56, 46),
    "HINT_PANEL_BG": (223, 221, 203, 150), "HINT_PANEL_BORDER": (185, 184, 160, 120),
    "HINT_LABEL_COLOR": (117, 116, 98), "HINT_TEXT_COLOR": (146, 145, 124),
    "HIGHLIGHT_NAME": (78, 108, 30), "HIGHLIGHT_NPC": (150, 99, 43),
    "HIGHLIGHT_LOCATION": (46, 122, 98), "HIGHLIGHT_ITEM": (124, 106, 34),
    "HIGHLIGHT_DESCRIPTOR": (140, 139, 118), "HIGHLIGHT_TIME": (160, 128, 31),
    "HIGHLIGHT_DANGER": (188, 74, 56), "HIGHLIGHT_INTERACT": (85, 128, 58),
    "HIGHLIGHT_DIRECTION": (74, 122, 140), "HIGHLIGHT_NATURE": (97, 138, 60),
    "HIGHLIGHT_MAGIC": (124, 85, 168), "HIGHLIGHT_COMBAT": (188, 74, 56),
    "AREA_INTRO_COLOR": (124, 112, 64),
    "STATUS_BAR_BG": (223, 221, 203), "STATUS_BAR_BORDER": (185, 184, 160),
    "STATUS_LABEL_COLOR": (130, 129, 108), "STATUS_VALUE_COLOR": (62, 68, 56),
    "STATUS_HP_BG": (214, 210, 190), "STATUS_HP_GOOD": (85, 145, 63),
    "STATUS_HP_FILL": (184, 72, 56),
    "TOOLTIP_BG": (250, 249, 240, 250), "TOOLTIP_BORDER": (180, 179, 156),
    "TOOLTIP_TITLE_COLOR": (78, 108, 30), "TOOLTIP_TEXT_COLOR": (74, 80, 66),
}}

# ══════════════════════════════════════════════════════════════════════════════
# EMBER — "Banked Fire". Char-black with heat in it: everything warm glows out
# of near-darkness. The player is live ember orange, goods are firelight gold,
# and the world is the cool ash-teal outside the light. Danger is open flame.
# The moodiest theme — for late-night sessions.
# ══════════════════════════════════════════════════════════════════════════════
_THEME_EMBER = {**_THEME_DARK, **{
    "BG_COLOR": (28, 21, 18), "TEXT_COLOR": (232, 220, 210),
    "INPUT_BG": (13, 9, 8), "INPUT_BORDER": (85, 57, 44),
    "INPUT_TEXT": (232, 220, 210), "INPUT_SELECTION_BG": (74, 48, 32),
    "MENU_OVERLAY": (10, 6, 4, 210), "MENU_PANEL_BG": (36, 26, 22),
    "MENU_PANEL_BORDER": (85, 57, 44), "MENU_BUTTON_BG": (48, 34, 28),
    "MENU_BUTTON_HOVER": (70, 50, 42), "MENU_BUTTON_TEXT": (232, 220, 210),
    "PROMPT_COLOR": (240, 138, 60), "SYSTEM_COLOR": (162, 142, 128),
    "CURSOR_COLOR": (255, 158, 74),
    "HINT_PANEL_BG": (36, 26, 22, 150), "HINT_PANEL_BORDER": (85, 57, 44, 110),
    "HINT_LABEL_COLOR": (138, 118, 96), "HINT_TEXT_COLOR": (108, 90, 74),
    "HIGHLIGHT_NAME": (255, 158, 74), "HIGHLIGHT_NPC": (217, 138, 85),
    "HIGHLIGHT_LOCATION": (127, 176, 168), "HIGHLIGHT_ITEM": (232, 184, 96),
    "HIGHLIGHT_DESCRIPTOR": (128, 106, 88), "HIGHLIGHT_TIME": (240, 192, 112),
    "HIGHLIGHT_DANGER": (255, 85, 64), "HIGHLIGHT_INTERACT": (240, 138, 60),
    "HIGHLIGHT_DIRECTION": (143, 168, 184), "HIGHLIGHT_NATURE": (147, 168, 138),
    "HIGHLIGHT_MAGIC": (200, 131, 232), "HIGHLIGHT_COMBAT": (255, 122, 88),
    "AREA_INTRO_COLOR": (192, 154, 110),
    "STATUS_BAR_BG": (26, 19, 15), "STATUS_BAR_BORDER": (85, 57, 44),
    "STATUS_LABEL_COLOR": (138, 118, 96), "STATUS_VALUE_COLOR": (220, 206, 194),
    "STATUS_HP_BG": (48, 26, 18), "STATUS_HP_GOOD": (143, 184, 104),
    "STATUS_HP_FILL": (255, 85, 64),
    "TOOLTIP_BG": (36, 26, 22, 248), "TOOLTIP_BORDER": (85, 57, 44),
    "TOOLTIP_TITLE_COLOR": (240, 138, 60), "TOOLTIP_TEXT_COLOR": (220, 206, 194),
}}

THEMES = {
    "dark": _THEME_DARK, "light": _THEME_LIGHT, "earthy": _THEME_EARTHY,
    "cyber": _THEME_CYBER, "wisteria": _THEME_WISTERIA, "matcha": _THEME_MATCHA,
    "ember": _THEME_EMBER,
}
THEME_LABELS = {
    "dark": "Dark — ink & brass", "light": "Light — daybook",
    "earthy": "Earthy — hearth", "cyber": "Cyber — neon rain",
    "wisteria": "Wisteria — dusk garden", "matcha": "Matcha — tea house",
    "ember": "Ember — banked fire",
}

# What `from game.palette import *` exposes: every themeable color, the layout
# constants that lived alongside them, and the theme tables.
__all__ = THEME_KEYS + [
    "HINT_EDGE_GAP", "HINT_TEXT_GAP", "PARAGRAPH_GAP",
    "THEME_KEYS", "THEMES", "THEME_LABELS",
]
