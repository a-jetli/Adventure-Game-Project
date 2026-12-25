"""Rules attached to facts: the narrator states an agreement once, Python enforces it.

The validator checks shapes, reference kinds, and timing. It never reads meaning.
Firing compares recorded state at turn commit, inside the commit transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import sqlite3

from game.identity import new_stable_id, normalize_alias, stable_id_kind

TRIGGERS = ("deadline", "acquired", "fact_ended", "thread_closed", "player_at")
EFFECTS = ("end_fact", "reveal_fact", "establish_fact", "lapse_thread", "end_relation")
ENGINE_WORDS = {"coin", "coins", "money", "hp", "health", "heal", "damage", "inventory",
                "item", "give", "take", "move", "movement", "travel", "location", "quest"}
MAX_ROUNDS = 3
PLAN_DAYS = 14
CLOSED_HOOKS = ("resolved", "abandoned")


class Refused(ValueError):
    pass


@dataclass(frozen=True)
class PreparedRule:
    trigger: str
    ref: str | None
    due: tuple[int, int] | None
    effects: tuple[dict, ...]
    refusal: str | None = None


@dataclass(frozen=True)
class World:
    clock: tuple[int, int]
    held: frozenset[str]
    here: str | None


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS fact_consequences (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
        trigger_kind TEXT NOT NULL,
        trigger_ref TEXT,
        due_day INTEGER,
        due_minute INTEGER,
        effects_json TEXT NOT NULL,
        source_turn_id INTEGER NOT NULL REFERENCES turns(id),
        fired_turn_id INTEGER REFERENCES turns(id),
        refusal TEXT
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS fact_consequences_pending ON fact_consequences(fact_id)
                  WHERE fired_turn_id IS NULL AND refusal IS NULL""")
    _migrate_fact_rules(db)
    _migrate_world_plans(db)


def _minute(time: str) -> int:
    if not isinstance(time, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
        raise Refused("a deadline needs HH:MM")
    return int(time[:2]) * 60 + int(time[3:])


def _engine_hint(kind: str) -> str:
    words = set(re.split(r"[^a-z]+", kind.lower()))
    if words & ENGINE_WORDS:
        return "; rules cannot touch coin, hp, inventory, movement or quests"
    if "resolve" in words:
        return "; a rule may lapse a thread but never resolve it"
    return ""


def prepare(rules, owner_id: str, due: tuple[int, int] | None, resolve, entity_kind: dict) -> tuple[PreparedRule, ...]:
    """Check shape and reference kinds. A bad rule comes back refused, never raised."""
    prepared = []
    for rule in rules:
        try:
            prepared.append(_prepare_one(rule, owner_id, due, resolve, entity_kind))
        except Refused as exc:
            prepared.append(PreparedRule(rule.when, None, None,
                                         tuple(e.model_dump() for e in rule.then), str(exc)))
    return tuple(prepared)


def _prepare_one(rule, owner_id, due, resolve, entity_kind) -> PreparedRule:
    def entity(ref, kind=None):
        try:
            entity_id = resolve(ref, "rule entity") if ref else None
        except ValueError as exc:
            raise Refused(str(exc)) from None
        if entity_id is None:
            raise Refused("missing entity reference")
        if kind and entity_kind.get(entity_id) != kind:
            raise Refused(f"{ref} is not {'an' if kind == 'item' else 'a'} {kind}")
        return entity_id

    def fact(ref):
        if ref == "self":
            return owner_id
        if stable_id_kind(ref or "") != "fact":
            raise Refused(f"{ref} is not a fact ID")
        return ref

    def thread(ref):
        if stable_id_kind(ref or "") != "hook":
            raise Refused(f"{ref} is not a thread ID")
        return ref

    kind = rule.when
    if kind not in TRIGGERS:
        raise Refused(f"unknown trigger {kind!r}{_engine_hint(kind)}")
    if not 1 <= len(rule.then) <= 3:
        raise Refused("a rule has one to three effects")
    if kind == "deadline":
        if rule.ref:
            raise Refused("deadline takes day and time, not ref")
        if not rule.day and not rule.time:
            if due is None:
                raise Refused("deadline needs day and time, or a fact with due_day and due_time")
            rule_due = due
        elif rule.day >= 1:
            rule_due = (rule.day, _minute(rule.time))
        else:
            raise Refused("deadline needs a day of at least 1 and HH:MM")
        trigger_ref = None
    else:
        if rule.day or rule.time:
            raise Refused(f"{kind} takes ref only")
        rule_due = None
        trigger_ref = {"acquired": lambda r: entity(r, "item"), "player_at": lambda r: entity(r, "location"),
                       "fact_ended": fact, "thread_closed": thread}[kind](rule.ref)
        if kind == "fact_ended" and trigger_ref == owner_id:
            raise Refused("a fact cannot wait on its own end")

    effects = []
    for effect in rule.then:
        action = effect.kind
        if action not in EFFECTS:
            raise Refused(f"unknown effect {action!r}{_engine_hint(action)}")
        if effect.text and action not in ("establish_fact", "end_relation"):
            raise Refused(f"{action} takes no text")
        if effect.object_ref and action != "end_relation":
            raise Refused(f"{action} takes no object_ref")
        if action in ("end_fact", "reveal_fact"):
            effects.append({"kind": action, "fact": fact(effect.ref)})
        elif action == "lapse_thread":
            effects.append({"kind": action, "thread": thread(effect.ref)})
        elif action == "establish_fact":
            text = effect.text.strip()
            if not 0 < len(text) <= 1000:
                raise Refused("establish_fact needs text of 1 to 1000 characters")
            effects.append({"kind": action, "subject": entity(effect.ref), "text": text})
        else:
            relation = normalize_alias(effect.text)
            if not relation:
                raise Refused("end_relation needs the relation word in text")
            effects.append({"kind": action, "subject": entity(effect.ref), "relation": relation,
                            "object": entity(effect.object_ref)})
    return PreparedRule(kind, trigger_ref, rule_due, tuple(effects))


def world(db: sqlite3.Connection, state_data: dict) -> World:
    def unique(name, kind):
        rows = db.execute("""SELECT DISTINCT a.entity_id FROM entity_aliases a JOIN entities e ON e.id=a.entity_id
                             WHERE a.normalized_alias=? AND e.kind=?""", (normalize_alias(name), kind)).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    names = {item["name"] for group in ("weapons", "armor", "consumables", "trinkets")
             for item in state_data.get(group, [])}
    held = frozenset(filter(None, (unique(name, "item") for name in names)))
    clock = (state_data.get("day", 1), int(state_data.get("time_of_day", 0) * 60 + 1e-6))
    return World(clock, held, unique(state_data.get("location") or "", "location"))


def _timing_refusal(db, rule: PreparedRule, now: World) -> str | None:
    """Refuse a trigger already true or a reference to a record that is gone."""
    def fact_status(fact_id):
        row = db.execute("SELECT status FROM facts WHERE id=?", (fact_id,)).fetchone()
        return row[0] if row else None

    def hook_open(hook_id):
        row = db.execute("SELECT status FROM hooks WHERE id=?", (hook_id,)).fetchone()
        return row is not None and row[0] not in CLOSED_HOOKS

    if rule.trigger == "deadline" and rule.due <= now.clock:
        return "the deadline has already passed"
    if rule.trigger == "acquired" and rule.ref in now.held:
        return "the player already holds that item"
    if rule.trigger == "player_at" and rule.ref == now.here:
        return "the player is already there"
    if rule.trigger == "fact_ended" and fact_status(rule.ref) in (None, "ended"):
        return "that fact is unknown or already ended"
    if rule.trigger == "thread_closed" and not hook_open(rule.ref):
        return "that thread is unknown or already closed"
    for effect in rule.effects:
        kind = effect["kind"]
        if kind in ("end_fact", "reveal_fact") and fact_status(effect["fact"]) in (None, "ended"):
            return f"{kind}: that fact is unknown or already ended"
        if kind == "lapse_thread" and not hook_open(effect["thread"]):
            return "lapse_thread: that thread is unknown or already closed"
        if kind == "establish_fact" and _active_fact(db, effect["subject"], effect["text"]):
            return "establish_fact: that fact is already active"
        if kind == "end_relation" and not db.execute(
                """SELECT 1 FROM entity_relations WHERE subject_id=? AND relation=? AND object_id=?
                   AND status IN ('active', 'disputed')""",
                (effect["subject"], effect["relation"], effect["object"])).fetchone():
            return "end_relation: no such active relationship"
    return None


def _active_fact(db, subject_id, text):
    key = normalize_alias(text)
    return any(normalize_alias(row[0]) == key for row in db.execute(
        "SELECT text FROM facts WHERE subject_id=? AND status IN ('active', 'disputed')", (subject_id,)))


def store(db, fact_id: str, rule: PreparedRule, turn_id: int, refusal: str | None = None) -> None:
    due = rule.due or (None, None)
    db.execute("""INSERT INTO fact_consequences (fact_id, trigger_kind, trigger_ref, due_day, due_minute,
                  effects_json, source_turn_id, refusal) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
               (fact_id, rule.trigger, rule.ref, *due, json.dumps(rule.effects, ensure_ascii=False),
                turn_id, refusal or rule.refusal))


def commit(db, facts, state_data: dict, turn_id: int, now: str) -> None:
    """Attach this turn's rules, then fire every rule that became true."""
    snapshot = world(db, state_data)
    for fact in facts:
        for rule in fact.consequences:
            refusal = rule.refusal or _timing_refusal(db, rule, snapshot)
            store(db, fact.id, rule, turn_id, refusal)
    fire(db, snapshot, turn_id, now)


def _triggered(db, row, now: World) -> bool:
    kind, ref = row["trigger_kind"], row["trigger_ref"]
    if kind == "deadline":
        return now.clock >= (row["due_day"], row["due_minute"])
    if kind == "acquired":
        return ref in now.held
    if kind == "player_at":
        return ref == now.here
    table = "facts" if kind == "fact_ended" else "hooks"
    status = db.execute(f"SELECT status FROM {table} WHERE id=?", (ref,)).fetchone()
    return status is not None and status[0] in (("ended",) if kind == "fact_ended" else CLOSED_HOOKS)


def end_fact(db, fact_id: str, turn_id: int, now: str) -> None:
    row = db.execute("SELECT visibility, status FROM facts WHERE id=? AND status IN ('active', 'disputed')",
                     (fact_id,)).fetchone()
    if row is None:
        return
    db.execute("UPDATE facts SET status='ended', ended_turn_id=? WHERE id=?", (turn_id, fact_id))
    _change(db, fact_id, "end", turn_id, row["visibility"], row["visibility"], row["status"], "ended", now)


def _change(db, fact_id, action, turn_id, old_vis, new_vis, old_status, new_status, now):
    db.execute("""INSERT INTO fact_changes (fact_id, action, source_turn_id, previous_visibility,
                  new_visibility, previous_status, new_status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
               (fact_id, action, turn_id, old_vis, new_vis, old_status, new_status, now))


def _apply(db, effect: dict, turn_id: int, now: str, visibility: str) -> None:
    kind = effect["kind"]
    if kind == "end_fact":
        end_fact(db, effect["fact"], turn_id, now)
    elif kind == "reveal_fact":
        row = db.execute("""SELECT visibility, status FROM facts WHERE id=? AND visibility<>'known'
                            AND status IN ('active', 'disputed')""", (effect["fact"],)).fetchone()
        if row is not None:
            db.execute("UPDATE facts SET visibility='known' WHERE id=?", (effect["fact"],))
            _change(db, effect["fact"], "reveal", turn_id, row["visibility"], "known",
                    row["status"], row["status"], now)
    elif kind == "establish_fact":
        if not _active_fact(db, effect["subject"], effect["text"]):
            fact_id = new_stable_id("fact")
            db.execute("""INSERT INTO facts (id, subject_id, text, visibility, status, origin, source_turn_id,
                          created_at) VALUES (?, ?, ?, ?, 'active', 'engine', ?, ?)""",
                       (fact_id, effect["subject"], effect["text"], visibility, turn_id, now))
            _change(db, fact_id, "establish", turn_id, None, visibility, None, "active", now)
    elif kind == "lapse_thread":
        db.execute("""UPDATE hooks SET status='abandoned', closed_turn_id=?, last_reinforced_turn_id=?
                      WHERE id=? AND status IN ('open', 'dormant')""", (turn_id, turn_id, effect["thread"]))
    elif kind == "end_relation":
        db.execute("""UPDATE entity_relations SET status='ended', ended_turn_id=?
                      WHERE subject_id=? AND relation=? AND object_id=? AND status IN ('active', 'disputed')""",
                   (turn_id, effect["subject"], effect["relation"], effect["object"]))


def fire(db, now: World, turn_id: int, at: str) -> None:
    """Each rule fires once, only while its fact is active. Chains stop after MAX_ROUNDS."""
    for _ in range(MAX_ROUNDS):
        fired = False
        for row in db.execute("""SELECT c.*, f.visibility FROM fact_consequences c JOIN facts f ON f.id=c.fact_id
                                 WHERE c.fired_turn_id IS NULL AND c.refusal IS NULL AND f.status='active'
                                 ORDER BY c.trigger_kind='deadline', c.id""").fetchall():
            # An earlier rule this round may have ended the owner. Deadlines go last, so an
            # item bought in the turn its hold runs out stays bought.
            if db.execute("SELECT status FROM facts WHERE id=?", (row["fact_id"],)).fetchone()[0] != "active":
                continue
            if not _triggered(db, row, now):
                continue
            for effect in json.loads(row["effects_json"]):
                _apply(db, effect, turn_id, at, row["visibility"])
            db.execute("UPDATE fact_consequences SET fired_turn_id=? WHERE id=?", (turn_id, row["id"]))
            fired = True
        if not fired:
            return


def _clock(db) -> tuple[int, int]:
    row = db.execute("SELECT state_json FROM campaign WHERE id=1").fetchone()
    state = json.loads(row[0]) if row else {}
    return state.get("day", 1), int(state.get("time_of_day", 0) * 60 + 1e-6)


def add_plan_rules(db, fact_id: str, situation_id: str, source_turn_id: int) -> None:
    """An offscreen plan ends when its situation closes, or after PLAN_DAYS game days."""
    end = ({"kind": "end_fact", "fact": fact_id},)
    trigger = {"hook": "thread_closed", "fact": "fact_ended"}.get(stable_id_kind(situation_id or ""))
    if trigger:
        store(db, fact_id, PreparedRule(trigger, situation_id, None, end), source_turn_id)
    day, minute = _clock(db)
    store(db, fact_id, PreparedRule("deadline", None, (day + PLAN_DAYS, minute), end), source_turn_id)


def _migrate_fact_rules(db) -> None:
    """Copy the two legacy flags once; the NOT EXISTS guard makes reopening a no-op."""
    for row in db.execute("""SELECT r.*, f.source_turn_id FROM fact_rules r JOIN facts f ON f.id=r.fact_id
                             WHERE r.expires_at_deadline=1 OR r.end_on_acquisition_id IS NOT NULL""").fetchall():
        end = ({"kind": "end_fact", "fact": row["fact_id"]},)
        legacy = []
        if row["expires_at_deadline"]:
            legacy.append(PreparedRule("deadline", None, (row["due_day"], row["due_minute"]), end))
        if row["end_on_acquisition_id"]:
            legacy.append(PreparedRule("acquired", row["end_on_acquisition_id"], None, end))
        for rule in legacy:
            if not db.execute("SELECT 1 FROM fact_consequences WHERE fact_id=? AND trigger_kind=?",
                              (row["fact_id"], rule.trigger)).fetchone():
                store(db, row["fact_id"], rule, row["source_turn_id"])


def _migrate_world_plans(db) -> None:
    """Older reviews wrote plans with no end. Give them rules; end those already closed."""
    now = datetime.now(timezone.utc).isoformat()
    for (result,) in db.execute("""SELECT result_json FROM background_jobs
                                   WHERE job_kind='world_review' AND status='accepted'""").fetchall():
        for item in json.loads(result or "{}").get("provenance", []):
            if item.get("kind") != "plan":
                continue
            fact_id, situation = item.get("fact_id"), item.get("situation_id") or ""
            if not db.execute("SELECT 1 FROM facts WHERE id=? AND status='active'", (fact_id,)).fetchone() \
                    or db.execute("SELECT 1 FROM fact_consequences WHERE fact_id=?", (fact_id,)).fetchone():
                continue
            closed = (db.execute("SELECT closed_turn_id FROM hooks WHERE id=? AND status IN ('resolved', 'abandoned')",
                                 (situation,)).fetchone()
                      or db.execute("SELECT ended_turn_id FROM facts WHERE id=? AND status='ended'",
                                    (situation,)).fetchone())
            if closed is not None:
                turn_id = closed[0] or db.execute("SELECT max(id) FROM turns").fetchone()[0]
                end_fact(db, fact_id, turn_id, now)
            else:
                add_plan_rules(db, fact_id, situation, item.get("source_turn_id") or 1)
