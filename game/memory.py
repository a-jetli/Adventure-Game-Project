import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from game import consequences, encounters, proposals
from game.identity import new_stable_id, normalize_alias
from game.schema import MemoryProposals

SCHEMA_VERSION = 6
SCHEMA = (Path(__file__).with_name("schema.sql")).read_text(encoding="utf-8")
PRESENCE_RELATION = "present at"
NO_LOCATION = {"", "unknown"}
TURN_TEXT = "id, turn_number, player_input, narrative, combat_json, aftermath, recap"


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def marks(values) -> str:
    return ",".join("?" * len(values))


@dataclass(frozen=True)
class TurnRecord:
    id: int
    turn_number: int
    player_input: str
    narrative: str
    combat: dict | None = None
    aftermath: str = ""
    recap: str = ""

    def prompt_text(self) -> str:
        parts = [f"[Turn {self.turn_number}]", f"Player: {self.player_input}", f"Narrator: {self.narrative}"]
        if self.combat:
            parts.append(f"Combat: {self.combat['result']}. {' '.join(self.combat['log'])}")
        if self.aftermath:
            parts.append(f"Aftermath: {self.aftermath}")
        return "\n".join(parts)


def turn_record(row) -> TurnRecord:
    return TurnRecord(row["id"], row["turn_number"], row["player_input"], row["narrative"],
                      json.loads(row["combat_json"]) if row["combat_json"] else None,
                      row["aftermath"], row["recap"])


def saved_campaign(path) -> tuple[dict, dict]:
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM campaign WHERE id = 1").fetchone()
        if row["schema_version"] != SCHEMA_VERSION:
            raise RuntimeError("this campaign belongs to another version")
        return dict(row), json.loads(row["state_json"])
    finally:
        db.close()


class CampaignStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if tables and version != SCHEMA_VERSION:
                raise RuntimeError(f"campaign schema {version} is unsupported by schema {SCHEMA_VERSION}; "
                                   "start a new campaign. The existing file was not changed.")
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(f"BEGIN IMMEDIATE; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;")
            if "recap" not in {row[1] for row in db.execute("PRAGMA table_info(turns)")}:
                db.execute("ALTER TABLE turns ADD COLUMN recap TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def write(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _save_state(db, state_data: dict, player_name: str, current_turn: int, now: str) -> None:
        db.execute(
            """INSERT INTO campaign (id, schema_version, state_json, player_name, current_turn,
                                     created_at, updated_at) VALUES (1, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET state_json = excluded.state_json,
                   player_name = excluded.player_name, current_turn = excluded.current_turn,
                   updated_at = excluded.updated_at""",
            (SCHEMA_VERSION, json.dumps(state_data, ensure_ascii=False, separators=(",", ":")),
             player_name, current_turn, now, now))

    def save_state(self, state_data: dict, player_name: str, current_turn: int) -> None:
        with self.write() as db:
            self._save_state(db, state_data, player_name, current_turn, now_utc())

    def load_state(self) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT state_json FROM campaign WHERE id = 1").fetchone()
        return json.loads(row[0]) if row else None

    def copy_to(self, destination) -> None:
        with self.connect() as source:
            copy = sqlite3.connect(destination)
            try:
                source.backup(copy)
            finally:
                copy.close()

    def commit_turn(self, *, state_data: dict, state_before: dict, player_input: str, narrative: str,
                    state_changes: dict, combat: dict | None = None, aftermath: str = "",
                    proposed=MemoryProposals(), recap: str = "") -> int:
        now = now_utc()
        changed = sorted(key for key in state_data if state_data[key] != state_before.get(key))
        with self.write() as db:
            turn_id = db.execute(
                """INSERT INTO turns (turn_number, player_input, narrative, state_changes_json,
                                      accepted_changes_json, combat_json, aftermath, created_at, recap)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (state_data["session_turn"], player_input, narrative,
                 json.dumps(state_changes, ensure_ascii=False), json.dumps(changed),
                 json.dumps(combat, ensure_ascii=False) if combat else None,
                 aftermath, now, " ".join(recap.split()))).lastrowid
            rules = proposals.apply(db, proposed, turn_id, now)
            self._place_people(db, state_data, turn_id)
            encounters.record(self, db, turn_id, state_data, state_before, state_changes)
            consequences.commit(db, rules, state_data, turn_id, now)
            self._save_state(db, state_data, state_data["player"]["name"], state_data["session_turn"], now)
        return turn_id

    def _place_people(self, db, state_data: dict, turn_id: int) -> None:
        people = [{**npc, "name": npc["name"] or npc["id"].replace("-", " ")} for npc in state_data["npcs"].values()]
        placed = [npc for npc in people if normalize_alias(npc["location"] or "") not in NO_LOCATION]
        identities = self.ensure_entities(
            [("person", npc["name"], (npc["id"], *npc["aliases"])) for npc in people]
            + [("location", npc["location"], ()) for npc in placed], db, turn_id)
        locations: dict[str, list] = {}
        for npc in people:
            subject = identities.get(("person", normalize_alias(npc["name"])))
            if subject:
                locations.setdefault(subject, []).append(npc["location"])

        def leave(subject, keep=None):
            db.execute(
                """UPDATE entity_relations SET status = 'ended', ended_turn_id = ?
                   WHERE subject_id = ? AND relation = ? AND status IN ('active', 'disputed')
                     AND (object_id IS NOT ? OR status = 'disputed')""",
                (turn_id, subject, PRESENCE_RELATION, keep))

        for subject, values in locations.items():
            if all(value is not None and normalize_alias(value) in NO_LOCATION for value in values):
                leave(subject)
        for npc in placed:
            subject = identities.get(("person", normalize_alias(npc["name"])))
            location = identities.get(("location", normalize_alias(npc["location"])))
            if not subject or not location:
                continue
            leave(subject, keep=location)
            db.execute(
                """INSERT INTO entity_relations (subject_id, relation, object_id, source_turn_id, note)
                   SELECT ?, ?, ?, ?, 'From accepted NPC location.' WHERE NOT EXISTS (
                       SELECT 1 FROM entity_relations WHERE subject_id = ? AND relation = ?
                       AND object_id = ? AND status = 'active')""",
                (subject, PRESENCE_RELATION, location, turn_id, subject, PRESENCE_RELATION, location))

    def turns(self, limit: int = -1) -> list[TurnRecord]:
        with self.connect() as db:
            rows = db.execute(f"SELECT {TURN_TEXT} FROM turns ORDER BY turn_number DESC LIMIT ?", (limit,))
            return [turn_record(row) for row in rows][::-1]

    def known_facts(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT f.id, f.subject_id, e.name AS subject_name, f.text, f.status, r.due_day, r.due_minute
                   FROM facts f JOIN entities e ON e.id = f.subject_id LEFT JOIN fact_rules r ON r.fact_id = f.id
                   WHERE f.visibility = 'known' AND f.status IN ('active', 'disputed')
                   ORDER BY f.source_turn_id DESC, f.id""")]

    def alias_resolver(self):
        found: dict[tuple, set] = {}
        with self.connect() as db:
            for entity_id, kind, name in db.execute(
                    """SELECT id, kind, name FROM entities UNION ALL
                       SELECT e.id, e.kind, a.alias FROM entity_aliases a JOIN entities e ON e.id = a.entity_id"""):
                for key in ((normalize_alias(name), kind), (normalize_alias(name), None)):
                    found.setdefault(key, set()).add(entity_id)

        def resolve(name, kind=None):
            matches = found.get((normalize_alias(name or ""), kind), ())
            return next(iter(matches)) if len(matches) == 1 else None
        return resolve

    def ensure_entities(self, records, db=None, turn_id: int | None = None) -> dict[tuple[str, str], str]:
        if db is None:
            with self.write() as db:
                return self.ensure_entities(records, db, turn_id)
        resolved, now = {}, now_utc()
        for kind, raw_name, raw_aliases in records:
            name = raw_name.strip()
            if not name:
                continue
            names = {}
            for value in (name, *raw_aliases):
                if value.strip():
                    names.setdefault(normalize_alias(value), value.strip())
            for row in db.execute(
                    f"""SELECT a.normalized_alias FROM entity_aliases a JOIN entities e ON e.id = a.entity_id
                        WHERE a.normalized_alias IN ({marks(names)})
                        GROUP BY a.normalized_alias HAVING SUM(e.kind = ?) = 0""", [*names, kind]).fetchall():
                if row[0] != normalize_alias(name):
                    names.pop(row[0])
            candidates = db.execute(
                f"""SELECT id, kind, name FROM entities WHERE lower(trim(name)) IN ({marks(names)})
                    OR id IN (SELECT entity_id FROM entity_aliases WHERE normalized_alias IN ({marks(names)}))""",
                [*names, *names]).fetchall()
            matching = {row["id"] for row in candidates if row["kind"] == kind}
            if len(matching) == 1:
                entity_id = matching.pop()
                if names.get(normalize_alias(name)) and turn_id and kind == "person":
                    db.execute("UPDATE entities SET name = ? WHERE id = ?", (name, entity_id))
            elif not matching and all(normalize_alias(row["name"]) not in names for row in candidates):
                entity_id = new_stable_id(kind)
                db.execute("INSERT INTO entities (id, kind, name, created_turn_id, created_at) VALUES (?, ?, ?, ?, ?)",
                           (entity_id, kind, name, turn_id, now))
            else:
                continue
            db.executemany("INSERT OR IGNORE INTO entity_aliases VALUES (?, ?, ?, ?)",
                           [(entity_id, display, key, turn_id) for key, display in names.items()])
            resolved[(kind, normalize_alias(name))] = entity_id
        return resolved

def name_index(db) -> list[tuple[str, str]]:
    owners = {}
    for entity_id, name in db.execute(
            "SELECT id, name FROM entities UNION ALL SELECT entity_id, normalized_alias FROM entity_aliases"):
        owners.setdefault(normalize_alias(name), set()).add(entity_id)
    return sorted(((name, *ids) for name, ids in owners.items() if name and len(ids) == 1),
                  key=lambda pair: (-len(pair[0]), pair[0]))


def find_mentions(text: str, index) -> list[str]:
    haystack = normalize_alias(text)
    return list(dict.fromkeys(entity_id for name, entity_id in index if name in haystack
                              and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", haystack)))
