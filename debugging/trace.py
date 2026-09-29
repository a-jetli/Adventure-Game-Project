"""Per-save turn trace logger - an under-the-hood debug/judging aid, off by default.

A "logged save" (`state.logging_on`, toggled in-game with `/log`) makes the driver
append a full Markdown record to `data/diagnostics/traces/<slot>.md`: the player
input, the beat,
the narrative output, the state delta the model proposed, a snapshot of the engine
state, and the tokens/latency of the calls the turn spent. Turns are headed
`## Turn N`, so jumping to a turn - or judging everything from turn N onward - is a
plain text search.

Pure passive observer: it only formats objects the driver already has in hand. No LLM
calls, no state mutation, no effect on the prompt. It appends per write and flushes, so
the file is complete even if the process is killed. One module-level file handle, opened
by the driver against the active slot; every function is a cheap no-op while closed.
"""
import os
from datetime import datetime

_fh = None
_path = None
_mark = 0  # index into session_stats.calls already written, so each turn shows only its own


def active() -> bool:
    return _fh is not None


def start(path: str, resume: bool = False) -> None:
    """Point the logger at `path` (append mode). No-op if already open to it; switching
    to a different path (a slot change) closes the old handle first. `resume` only tunes
    the banner - continuing an existing logged save vs a fresh toggle."""
    global _fh, _path, _mark
    if _fh is not None and _path == path:
        return
    stop()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _fh = open(path, "a", encoding="utf-8")
    _path = path
    _mark = 0  # a fresh process starts with an empty SessionStats
    _w(f"\n<!-- {'resumed' if resume else 'logging on'} {datetime.now():%Y-%m-%d %H:%M:%S} -->")


def stop() -> None:
    global _fh, _path
    if _fh is not None:
        try:
            _fh.close()
        except Exception:
            pass
    _fh, _path = None, None


def _w(s: str = "") -> None:
    if _fh is None:
        return
    _fh.write(s + "\n")
    _fh.flush()


def _state_delta(sc) -> str:
    """The StateChanges the model proposed this turn, flattened to readable lines. This
    is what the engine applied (or clamped), so a turn's mechanical effect is visible
    without diffing two full states."""
    bits = []
    if sc.location:
        bits.append(f"location={sc.location!r} new={sc.location_is_new} type={sc.location_type!r}")
    if sc.location_summary:
        bits.append(f"summary={sc.location_summary!r}")
    if sc.from_direction:
        bits.append(f"from={sc.from_direction!r}")
    bits.append(f"action_type={sc.action_type!r}")
    if sc.set_time_of_day:
        bits.append(f"set_time_of_day={sc.set_time_of_day!r}")
    if sc.advance_days:
        bits.append(f"advance_days={sc.advance_days}")
    for u in sc.npcs:
        bits.append(f"npc {u.id}: name={u.name!r} role={u.role!r} present={u.present} "
                    f"disp_delta={u.disposition_delta} loc={u.location!r}"
                    + (f" tie={u.tie_word!r}->{u.tie_to!r}" if u.tie_to else ""))
    if sc.quest_added:
        bits.append(f"quest_added: {sc.quest_added.id!r} - {sc.quest_added.title!r}")
    if sc.quest_updated:
        bits.append(f"quest_updated: {sc.quest_updated.id!r} stage={sc.quest_updated.stage!r} "
                    f"status={sc.quest_updated.status!r}")
    inv = sc.inventory
    for x in inv.weapons_add:
        bits.append(f"+weapon {x.name} ({x.damage_range} dmg)")
    for x in inv.armor_add:
        bits.append(f"+armor {x.name} ({x.armor_value} armor)")
    for x in inv.consumables_add:
        bits.append(f"+consumable {x.name} [{x.effect}]")
    for x in inv.trinkets_add:
        bits.append(f"+trinket {x.name}")
    rem = (list(inv.weapons_remove) + list(inv.armor_remove)
           + list(inv.consumables_remove) + list(inv.trinkets_remove))
    if rem:
        bits.append(f"-removed {rem}")
    if sc.hp_delta:
        bits.append(f"hp_delta={sc.hp_delta}")
    if sc.coin_delta:
        bits.append(f"coin_delta={sc.coin_delta}")
    if sc.weather:
        bits.append(f"weather={sc.weather!r}")
    if sc.advancement:
        bits.append(f"advancement: {sc.advancement.kind} {sc.advancement.name!r}")
    if sc.capability:
        bits.append(f"capability: {sc.capability.name!r} drains={sc.capability.drains}")
    if sc.capability_used:
        bits.append(f"capability_used={sc.capability_used!r}")
    if sc.condition:
        bits.append(f"condition: {sc.condition.name!r} single_use={sc.condition.single_use} "
                    f"saps={sc.condition.saps}")
    if sc.condition_ended:
        bits.append(f"condition_ended={sc.condition_ended!r}")
    if sc.rumor_heard:
        bits.append(f"rumor_heard: {sc.rumor_heard.id!r} - {sc.rumor_heard.text!r}")
    if sc.rumor_resolved:
        bits.append(f"rumor_resolved: {sc.rumor_resolved.id!r} = {sc.rumor_resolved.verdict}")
    if sc.combat_triggered:
        groups = [(e.name or e.enemy_type, e.difficulty, e.count, e.hp, e.armor, e.damage_range)
                  for e in sc.encounters]
        bits.append(f"COMBAT_TRIGGERED encounters={groups or None}")
    return "\n".join(bits) if bits else "(no state changes)"


def _engine(s) -> str:
    """Compact mechanical state for comparing turns."""
    return (f"turn={s.session_turn} loc={s.location!r} hp={s.hp}/{s.max_hp} "
            f"time={s._time_label()} day={s.day} "
            f"caps={[(c.name, c.level) for c in s.capabilities]}")


def _tokens(stats) -> None:
    """Log narrator and background calls since the last turn, with tokens and latency."""
    global _mark
    with stats.lock:
        new = stats.calls[_mark:]
        _mark = len(stats.calls)
    for c in new:
        label = (c.player_input or "turn").strip()[:40]
        _w(f"`call [{label}] in={c.input_tokens} out={c.output_tokens} "
           f"{c.latency_ms:.0f}ms {c.model}"
           f"{'' if c.success else ' FAILED:' + str(c.failure_type)}`")


def turn(state, player_input: str, beat: str, response,
         stats=None) -> None:
    """Append one turn's full record. No-op unless a logged save is open. Called after
    the turn's state changes are applied, so the engine snapshot is the state as it
    stands at the end of this turn."""
    if _fh is None:
        return
    _w(f"\n## Turn {state.session_turn} - `{beat}` beat")
    _w(f"\n**> {player_input}**\n")
    _w(response.narrative)
    _w(f"\n<details><summary>state changes</summary>\n\n```\n"
       f"{_state_delta(response.state_changes)}\n```\n</details>")
    _w(f"\n<details><summary>engine state (after this turn)</summary>\n\n```\n"
       f"{state.to_prompt_string()}\n```\n</details>")
    _w(f"`{_engine(state)}`")
    if stats is not None:
        _tokens(stats)


def combat(result: dict, state) -> None:
    """Append the resolved fight's round log and outcome. No-op unless open."""
    if _fh is None:
        return
    _w(f"\n### combat - {result.get('result', '?')}")
    _w("```")
    for ln in result.get("log", []):
        _w(ln)
    _w(f">> {result.get('result', '?')} | player hp {state.hp}/{state.max_hp}")
    _w("```")
