"""Debugging / judging tooling, kept out of the game engine proper.

Currently: `trace`, the per-save turn logger toggled in-game with /log. This package
is optional - the game imports it defensively, so `game/` still runs if it's absent.
Per-slot trace files use `data/diagnostics/traces/`, under GAME_DATA_DIR if set.
"""
