import json
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, create_model

from game import calls, config, consequences
from game.encounters import GEAR
from game.identity import new_stable_id, normalize_alias
from game.memory import PRESENCE_RELATION, TURN_TEXT, find_mentions, marks, name_index, now_utc, turn_record
from game.proposals import insert_fact
from game.recall import LIVE, entities_by_id
from game.relevance import STOPWORDS, terms

REVIEW_INTERVAL = 10
MAX_SITUATIONS = 12
MAX_SUBJECTS_PER_SITUATION = 4
RELEVANT_STATE = {"day", "quests", "rumors"}
SYSTEM_PROMPT = config.prompt("world_review.md")


class WorldDevelopment(BaseModel):
    basis_id: str
    kind: Literal["plan", "development"]
    text: str = Field(min_length=1, max_length=400)


class WorldReviewOutput(BaseModel):
    developments: list[WorldDevelopment] = Field(default_factory=list, max_length=2)


@dataclass(frozen=True)
class Basis:
    id: str
    situation_id: str
    situation: str
    subject_id: str
    subject: str
    source_turn_id: int
    evidence: str
    revision: str


@dataclass(frozen=True)
class Review:
    bases: tuple[Basis, ...]
    player_words: frozenset[str]
    prompt: str


def _name_words(name: str) -> set[str]:
    return {word.casefold() for word in re.findall(r"\w+", name)} - STOPWORDS


def _situations(db) -> list[dict]:
    hooks = [{"id": row["id"], "entity_id": row["anchor_entity_id"],
              "turns": {row["opened_turn_id"], row["last_reinforced_turn_id"]},
              "text": f"open thread | {row['title']}: {row['summary']}"} for row in db.execute(
        """SELECT * FROM hooks WHERE status = 'open'
           ORDER BY priority DESC, last_reinforced_turn_id DESC, id LIMIT ?""", (MAX_SITUATIONS,))]
    arrangements = [{"id": row["id"], "entity_id": row["subject_id"], "turns": {row["source_turn_id"]},
                     "text": f"unfinished arrangement | {row['text']} Due day {row['due_day']} at "
                             f"{row['due_minute'] // 60:02}:{row['due_minute'] % 60:02}."} for row in db.execute(
        """SELECT f.*, r.due_day, r.due_minute FROM facts f JOIN fact_rules r ON r.fact_id = f.id
           WHERE f.status = 'active' AND r.due_day IS NOT NULL
           ORDER BY r.due_day, r.due_minute, f.id LIMIT ?""", (MAX_SITUATIONS,))]
    shorter = min(len(hooks), len(arrangements))
    mixed = [item for pair in zip(hooks, arrangements) for item in pair]
    return (mixed + hooks[shorter:] + arrangements[shorter:])[:MAX_SITUATIONS]


def _changed(db, turns) -> bool:
    if any(RELEVANT_STATE & set(json.loads(row["accepted_changes_json"])) for row in turns):
        return True
    first = turns[0]["id"]
    return any(db.execute(f"SELECT 1 FROM {table} WHERE {column} >= ? LIMIT 1", (first,)).fetchone()
               for table, column in (("facts", "source_turn_id"), ("facts", "ended_turn_id"),
                                     ("entity_relations", "source_turn_id"), ("entity_relations", "ended_turn_id"),
                                     ("hooks", "last_reinforced_turn_id")))


def _onscreen(db, state: dict) -> set[str]:
    here = normalize_alias(state["location"] or "")
    names = {here, normalize_alias(state["player"]["name"])} - {""}
    names |= {normalize_alias(item["name"]) for group in GEAR for item in state[group]}
    found = {row["id"]: row["kind"] for row in db.execute(
        f"""SELECT e.id, e.kind FROM entity_aliases a JOIN entities e ON e.id = a.entity_id
            WHERE a.normalized_alias IN ({marks(names)})""", list(names))}
    company = db.execute(
        f"""SELECT r.subject_id FROM entity_relations r JOIN entity_aliases a ON a.entity_id = r.object_id
            WHERE r.relation = ? AND r.{LIVE} AND a.normalized_alias = ?""", (PRESENCE_RELATION, here))
    return {*found, *(row[0] for row in company)}


def _revision(db, situation_id: str, subject_id: str) -> str:
    return json.dumps([tuple(row) for query, ids in (
        ("SELECT status, title, summary, anchor_entity_id, last_reinforced_turn_id FROM hooks WHERE id = ?",
         (situation_id,)),
        ("SELECT id, status, visibility, text FROM facts WHERE id = ? OR subject_id = ? ORDER BY id",
         (situation_id, subject_id)),
        ("SELECT id, status, note FROM entity_relations WHERE subject_id = ? OR object_id = ? ORDER BY id",
         (subject_id, subject_id)),
    ) for row in db.execute(query, ids)])


def _excerpt(turn, name: str) -> str:
    match = re.search(re.escape(name), turn.narrative, re.IGNORECASE)
    start = max(0, match.start() - 200) if match else 0
    return turn.narrative[start:start + 500].strip()


def _bases(db, turns: dict, state: dict) -> tuple[Basis, ...]:
    situations = _situations(db)
    older = {turn_id for item in situations for turn_id in item["turns"]} - turns.keys()
    turns = turns | {row["id"]: turn_record(row) for row in db.execute(
        f"SELECT {TURN_TEXT} FROM turns WHERE id IN ({marks(older)})", list(older))}
    index = name_index(db)
    linked = {turn_id: find_mentions(turn.prompt_text(), index) for turn_id, turn in turns.items()}
    for turn_id, entity_id in db.execute(
            f"""SELECT source_turn_id, subject_id FROM facts WHERE source_turn_id IN ({marks(turns)})
                UNION SELECT source_turn_id, subject_id FROM entity_relations WHERE source_turn_id IN ({marks(turns)})
                UNION SELECT source_turn_id, object_id FROM entity_relations WHERE source_turn_id IN ({marks(turns)})
                UNION SELECT turn_id, entity_id FROM entity_encounters WHERE turn_id IN ({marks(turns)})""",
            list(turns) * 4):
        if entity_id not in linked[turn_id]:
            linked[turn_id].append(entity_id)
    subjects = {item["entity_id"] for item in situations if item["entity_id"]}
    subjects.update(entity_id for ids in linked.values() for entity_id in ids)
    names = {entity.id: entity.name for entity in entities_by_id(db, sorted(subjects - _onscreen(db, state))).values()}

    bases = []
    for item in situations:
        anchor, sources = item["entity_id"], {}
        if anchor in names:
            sources[anchor] = max(turn_id for turn_id in turns
                                  if turn_id in item["turns"] or anchor in linked[turn_id])
        elif not anchor:
            for turn_id in sorted(item["turns"], reverse=True):
                for entity_id in linked[turn_id]:
                    if entity_id in names:
                        sources.setdefault(entity_id, turn_id)
        for subject_id, turn_id in list(sources.items())[:MAX_SUBJECTS_PER_SITUATION]:
            bases.append(Basis(f"basis-{len(bases) + 1}", item["id"], item["text"], subject_id, names[subject_id],
                               turn_id, _excerpt(turns[turn_id], names[subject_id]),
                               _revision(db, item["id"], subject_id)))
    return tuple(bases)


def _records(db, bases) -> list[str]:
    ids = sorted({basis.subject_id for basis in bases})
    return [f"- {row['name']} [{row['visibility']}, {row['status']}]: {row['text']}" for row in db.execute(
        f"""SELECT e.name, f.text, f.visibility, f.status FROM facts f JOIN entities e ON e.id = f.subject_id
            WHERE f.{LIVE} AND f.subject_id IN ({marks(ids)}) ORDER BY f.source_turn_id DESC, f.id LIMIT 40""", ids)
    ] + [f"- {row['name']} {row['relation']} {row['other']}. {row['note']}".strip() for row in db.execute(
        f"""SELECT s.name, r.relation, o.name AS other, r.note FROM entity_relations r
            JOIN entities s ON s.id = r.subject_id JOIN entities o ON o.id = r.object_id
            WHERE r.status = 'active' AND (r.subject_id IN ({marks(ids)}) OR r.object_id IN ({marks(ids)}))
            ORDER BY r.id DESC LIMIT 40""", [*ids, *ids])]


def plan_review(store) -> Review | None:
    state = store.load_state()
    with store.connect() as db:
        rows = db.execute("SELECT * FROM turns ORDER BY turn_number DESC LIMIT ?", (REVIEW_INTERVAL,)).fetchall()[::-1]
        if not rows or not _changed(db, rows):
            return None
        turns = {row["id"]: turn_record(row) for row in rows}
        bases = _bases(db, turns, state)
        if not bases:
            return None
        records = _records(db, bases) or ["- none"]
    day, minutes = consequences.clock(state)
    allowed = [f"- {basis.id} | subject: {basis.subject} | {basis.situation} | source ID {basis.source_turn_id}"
               + ("" if basis.source_turn_id in turns
                  else f" (older turn): {json.dumps(basis.evidence, ensure_ascii=False)}") for basis in bases]
    sources = [f"SOURCE ID {row['id']} | changed: {', '.join(json.loads(row['accepted_changes_json']))}\n"
               f"{turns[row['id']].prompt_text()[:1400]}" for row in rows]
    preferences = {key: state["player"][key] for key in ("setting", "tone", "notes")}
    prompt = "\n\n".join([
        f"CAMPAIGN PREFERENCES\n{json.dumps(preferences, ensure_ascii=False)}",
        f"NOW\nDay {day}, {minutes // 60:02}:{minutes % 60:02}. The player is at {state['location']}.",
        "\n".join(["ALLOWED BASES", *allowed]),
        "\n".join(["CURRENT RECORDS ABOUT THESE SUBJECTS", *records]),
        "\n".join(["RECENT TURNS", *sources])])
    subjects = {word for basis in bases for word in _name_words(basis.subject)}
    return Review(bases, frozenset(_name_words(state["player"]["name"]) - subjects), prompt)


def ask(client, review: Review, model: str) -> WorldReviewOutput:
    development = create_model("BoundWorldDevelopment", __base__=WorldDevelopment,
                               basis_id=(Literal[tuple(basis.id for basis in review.bases)], ...))
    return calls.parse(
        client, "world review", model=model, max_completion_tokens=2000,
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": review.prompt}],
        response_format=create_model("BoundWorldReview", __base__=WorldReviewOutput, developments=(
            list[development], Field(default_factory=list, max_length=2))),
        **config.reasoning_kwargs("low"))


def _acceptable(db, review: Review, output: WorldReviewOutput, state: dict) -> bool:
    bases, onscreen = {basis.id: basis for basis in review.bases}, _onscreen(db, state)
    for item in output.developments:
        basis, words = bases.get(item.basis_id), re.findall(r"\w+", item.text)
        if (basis is None or not words
                or basis.situation_id.startswith("fact:") and item.kind != "plan"
                or {"you", "your", "yours", "yourself", "player"} & {word.casefold() for word in words}
                or review.player_words & {word.casefold() for word in words if word[0].isupper()}
                or basis.revision != _revision(db, basis.situation_id, basis.subject_id)
                or basis.subject_id in onscreen):
            return False
    return True


def _repeats(left: str, right: str) -> bool:
    a, b = terms(left), terms(right)
    return normalize_alias(left) == normalize_alias(right) or bool(a and b) and len(a & b) / min(len(a), len(b)) >= 0.8


def apply_review(store, review: Review, output: WorldReviewOutput) -> bool:
    state, bases = store.load_state(), {basis.id: basis for basis in review.bases}
    with store.write() as db:
        if not _acceptable(db, review, output, state):
            return False
        for item in output.developments:
            basis, text = bases[item.basis_id], item.text.strip()
            if any(_repeats(row[0], text) for row in db.execute(
                    "SELECT text FROM facts WHERE subject_id = ?", (basis.subject_id,))):
                continue
            fact_id = new_stable_id("fact")
            if item.kind == "plan":
                text = f"Plan, not carried out: {text}"
            insert_fact(db, fact_id, basis.subject_id, text, "hidden", basis.source_turn_id, now_utc(), origin="worker")
            if item.kind == "plan":
                consequences.add_plan_rules(db, fact_id, basis.situation_id, basis.source_turn_id, state)
    return True
