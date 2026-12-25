import json
import re
from dataclasses import dataclass

from game.identity import new_stable_id, normalize_alias, stable_id_kind

MAX_ROUNDS = 3
PLAN_DAYS = 14
LIVE = "status IN ('active', 'disputed')"


class Refused(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    trigger: str
    ref: str | None
    due: tuple[int, int] | None
    effects: tuple[dict, ...]


@dataclass(frozen=True)
class World:
    clock: tuple[int, int]
    held: frozenset[str]
    here: str | None


def minute(time: str) -> int:
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
        raise Refused(time)
    return int(time[:2]) * 60 + int(time[3:])


def clock(state: dict) -> tuple[int, int]:
    return state["day"], int(state["time_of_day"] * 60 + 1e-6)


def prepare(proposed, owner_id: str, due, find, kind_of) -> tuple[Rule, ...]:
    rules = []
    for rule in proposed:
        try:
            rules.append(_prepare_one(rule, owner_id, due, find, kind_of))
        except ValueError:
            continue
    return tuple(rules)


def _prepare_one(rule, owner_id, due, find, kind_of) -> Rule:
    def need(condition):
        if not condition:
            raise Refused

    def entity(ref, kind=None):
        entity_id = find(ref)
        need(kind in (None, kind_of(entity_id)))
        return entity_id

    def fact(ref):
        need(ref == "self" or stable_id_kind(ref) == "fact")
        return owner_id if ref == "self" else ref

    def thread(ref):
        need(stable_id_kind(ref) == "hook")
        return ref

    trigger_ref = None
    if rule.when == "deadline":
        need(not rule.ref)
        if rule.day or rule.time:
            need(rule.day >= 1)
            due = (rule.day, minute(rule.time))
        need(due)
    else:
        need(not rule.day and not rule.time)
        due = None
        readers = {"acquired": lambda ref: entity(ref, "item"), "player_at": lambda ref: entity(ref, "location"),
                   "fact_ended": fact, "thread_closed": thread}
        need(rule.when in readers)
        trigger_ref = readers[rule.when](rule.ref)
        need(trigger_ref != owner_id)

    effects = []
    for effect in rule.then:
        text = effect.text.strip()
        if effect.kind in ("end_fact", "reveal_fact"):
            effects.append({"kind": effect.kind, "fact": fact(effect.ref)})
        elif effect.kind == "lapse_thread":
            effects.append({"kind": effect.kind, "thread": thread(effect.ref)})
        elif effect.kind == "establish_fact":
            need(0 < len(text) <= 1000)
            effects.append({"kind": effect.kind, "subject": entity(effect.ref), "text": text})
        else:
            need(effect.kind == "end_relation" and text)
            effects.append({"kind": effect.kind, "subject": entity(effect.ref),
                            "relation": normalize_alias(text), "object": entity(effect.object_ref)})
    need(effects)
    return Rule(rule.when, trigger_ref, due, tuple(effects))


def _world(db, state: dict) -> World:
    def only(name, kind):
        rows = db.execute("""SELECT DISTINCT a.entity_id FROM entity_aliases a JOIN entities e ON e.id = a.entity_id
                             WHERE a.normalized_alias = ? AND e.kind = ?""", (normalize_alias(name), kind)).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    names = {item["name"] for group in ("weapons", "armor", "consumables", "trinkets") for item in state[group]}
    return World(clock(state), frozenset(filter(None, (only(name, "item") for name in names))),
                 only(state["location"] or "", "location"))


def _live(db, table: str, record_id: str) -> bool:
    row = db.execute(f"SELECT status FROM {table} WHERE id = ?", (record_id,)).fetchone()
    return row is not None and row[0] in ("active", "disputed", "open")


def _active_fact(db, subject_id: str, text: str) -> bool:
    return any(normalize_alias(row[0]) == normalize_alias(text) for row in db.execute(
        f"SELECT text FROM facts WHERE subject_id = ? AND {LIVE}", (subject_id,)))


def _possible(db, rule: Rule, now: World) -> bool:
    if rule.trigger in ("fact_ended", "thread_closed"):
        if not _live(db, "facts" if rule.trigger == "fact_ended" else "hooks", rule.ref):
            return False
    elif _triggered(db, rule.trigger, rule.ref, rule.due, now):
        return False
    for effect in rule.effects:
        if effect["kind"] in ("end_fact", "reveal_fact"):
            possible = _live(db, "facts", effect["fact"])
        elif effect["kind"] == "lapse_thread":
            possible = _live(db, "hooks", effect["thread"])
        elif effect["kind"] == "establish_fact":
            possible = not _active_fact(db, effect["subject"], effect["text"])
        else:
            possible = db.execute(
                f"SELECT 1 FROM entity_relations WHERE subject_id = ? AND relation = ? AND object_id = ? AND {LIVE}",
                (effect["subject"], effect["relation"], effect["object"])).fetchone()
        if not possible:
            return False
    return True


def _store(db, fact_id: str, rule: Rule, turn_id: int) -> None:
    db.execute("""INSERT INTO fact_consequences (fact_id, trigger_kind, trigger_ref, due_day, due_minute,
                                                 effects_json, source_turn_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
               (fact_id, rule.trigger, rule.ref, *(rule.due or (None, None)),
                json.dumps(rule.effects, ensure_ascii=False), turn_id))


def commit(db, new_rules, state: dict, turn_id: int, at: str) -> None:
    now = _world(db, state)
    for fact_id, rules in new_rules:
        for rule in rules:
            if _possible(db, rule, now):
                _store(db, fact_id, rule, turn_id)
    for _ in range(MAX_ROUNDS):
        if not _fire_round(db, now, turn_id, at):
            return


def _triggered(db, trigger: str, ref, due, now: World) -> bool:
    if trigger == "deadline":
        return now.clock >= due
    if trigger == "acquired":
        return ref in now.held
    if trigger == "player_at":
        return ref == now.here
    return not _live(db, "facts" if trigger == "fact_ended" else "hooks", ref)


def _fire_round(db, now: World, turn_id: int, at: str) -> bool:
    fired = False
    for row in db.execute("""SELECT c.*, f.visibility FROM fact_consequences c JOIN facts f ON f.id = c.fact_id
                             WHERE c.fired_turn_id IS NULL AND c.refusal IS NULL AND f.status = 'active'
                             ORDER BY c.trigger_kind = 'deadline', c.id""").fetchall():
        owner = db.execute("SELECT status FROM facts WHERE id = ?", (row["fact_id"],)).fetchone()
        if owner[0] != "active" or not _triggered(db, row["trigger_kind"], row["trigger_ref"],
                                                  (row["due_day"], row["due_minute"]), now):
            continue
        for effect in json.loads(row["effects_json"]):
            _apply(db, effect, turn_id, at, row["visibility"])
        db.execute("UPDATE fact_consequences SET fired_turn_id = ? WHERE id = ?", (turn_id, row["id"]))
        fired = True
    return fired


def _apply(db, effect: dict, turn_id: int, at: str, visibility: str) -> None:
    kind = effect["kind"]
    if kind == "end_fact":
        db.execute(f"UPDATE facts SET status = 'ended', ended_turn_id = ? WHERE id = ? AND {LIVE}",
                   (turn_id, effect["fact"]))
    elif kind == "reveal_fact":
        db.execute(f"UPDATE facts SET visibility = 'known' WHERE id = ? AND {LIVE}", (effect["fact"],))
    elif kind == "establish_fact":
        if not _active_fact(db, effect["subject"], effect["text"]):
            db.execute("""INSERT INTO facts (id, subject_id, text, visibility, origin, source_turn_id, created_at)
                          VALUES (?, ?, ?, ?, 'engine', ?, ?)""",
                       (new_stable_id("fact"), effect["subject"], effect["text"], visibility, turn_id, at))
    elif kind == "lapse_thread":
        db.execute("""UPDATE hooks SET status = 'abandoned', closed_turn_id = ?, last_reinforced_turn_id = ?
                      WHERE id = ? AND status = 'open'""", (turn_id, turn_id, effect["thread"]))
    else:
        db.execute(f"""UPDATE entity_relations SET status = 'ended', ended_turn_id = ?
                       WHERE subject_id = ? AND relation = ? AND object_id = ? AND {LIVE}""",
                   (turn_id, effect["subject"], effect["relation"], effect["object"]))


def add_plan_rules(db, fact_id: str, situation_id: str, turn_id: int, state: dict) -> None:
    end = ({"kind": "end_fact", "fact": fact_id},)
    trigger = "thread_closed" if stable_id_kind(situation_id) == "hook" else "fact_ended"
    _store(db, fact_id, Rule(trigger, situation_id, None, end), turn_id)
    day, now = clock(state)
    _store(db, fact_id, Rule("deadline", None, (day + PLAN_DAYS, now), end), turn_id)
