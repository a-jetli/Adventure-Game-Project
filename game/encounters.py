"""Physical encounters from committed changes, keyed by stable entity and turn IDs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
import sqlite3

from game.identity import normalize_alias


def initialize_encounters(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS entity_encounters (
        entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
        turn_id INTEGER NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('visited', 'present', 'acquired')),
        location_id TEXT REFERENCES entities(id),
        PRIMARY KEY (entity_id, turn_id, kind)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS entity_encounters_turn_idx
                  ON entity_encounters(turn_id)""")


def _acquired(changes):
    # A document edit can remove and replace the same item in one turn.
    for group in ("weapons", "armor", "consumables", "trinkets"):
        if group not in changes:
            continue
        change = changes[group]
        before = Counter(normalize_alias(i["name"]) for i in change["before"] or ())
        for item in change["after"] or ():
            key = normalize_alias(item["name"])
            if before[key]:
                before[key] -= 1
            elif key not in {"", "none", "fists"}:
                yield item["name"]


def record_encounters(store, db: sqlite3.Connection, turn_id: int, state_data: dict,
                      state_changes: dict, accepted_changes: dict) -> None:
    here = state_data.get("location") or ""
    moved = accepted_changes.get("location")
    visited = moved and normalize_alias(moved["before"] or "") != normalize_alias(here)
    acquired = set(_acquired(accepted_changes))
    # The engine already resolves nickname changes and excludes remote calls.
    people = [npc for npc in (accepted_changes.get("npcs", {}).get("after") or {}).values()
              if npc.get("name") and npc.get("last_seen_turn") == state_data.get("session_turn")]
    places = {here, *(npc.get("location") or "" for npc in people)}
    records = [("location", place, ()) for place in places
               if normalize_alias(place) not in {"", "unknown"}]
    records.extend(("item", name, ()) for name in acquired)
    records.extend(("person", npc["name"], (npc["id"], *npc.get("aliases", []))) for npc in people)
    ids = store.ensure_entities(records, connection=db, source_turn_id=turn_id)

    def resolve(kind, name):
        return ids.get((kind, normalize_alias(name)))

    location = resolve("location", here)
    rows = []
    if location and visited:
        rows.append((location, "visited", None))
    for person in people:
        place = resolve("location", person.get("location") or here)
        rows.append((resolve("person", person["name"]), "present", place))
    rows.extend((resolve("item", name), "acquired", location) for name in acquired)
    if location:
        rows.extend((row[0], "present", location) for row in db.execute(
            """SELECT r.subject_id FROM entity_relations r JOIN entities e ON e.id=r.subject_id
               WHERE r.source_turn_id=? AND r.object_id=? AND r.status='active'
                 AND r.relation='present at' AND e.retired_turn_id IS NULL
                 AND e.kind IN ('item','creature','faction')""", (turn_id, location)))
    if state_changes.get("combat_triggered"):
        names = {normalize_alias(e.get("name") or e["enemy_type"])
                 for e in state_changes.get("encounters", [])}
        marks = ",".join("?" for _ in names)
        rows.extend((row[0], "present", location) for row in db.execute(
            f"""SELECT MIN(e.id) FROM entities e JOIN entity_aliases a ON a.entity_id=e.id
                WHERE e.kind='creature' AND e.retired_turn_id IS NULL
                  AND a.normalized_alias IN ({marks})
                GROUP BY a.normalized_alias HAVING COUNT(DISTINCT e.id)=1""", tuple(names)))
    db.executemany(
        """INSERT OR IGNORE INTO entity_encounters(entity_id, turn_id, kind, location_id)
           VALUES (?, ?, ?, ?)""",
        [(entity, turn_id, kind, place) for entity, kind, place in rows if entity],
    )


def encounter_context(db: sqlite3.Connection, entity_ids: Iterable[str]) -> str:
    ids = list(dict.fromkeys(entity_ids))
    if not ids:
        return ""
    marks = ",".join("?" for _ in ids)
    try:
        rows = db.execute(f"""
            WITH history AS (
                SELECT h.entity_id, e.name, h.kind, t.turn_number, place.name AS place,
                       ROW_NUMBER() OVER (PARTITION BY h.entity_id
                           ORDER BY t.turn_number DESC, h.kind) AS newest,
                       ROW_NUMBER() OVER (PARTITION BY h.entity_id
                           ORDER BY place.name IS NULL, t.turn_number DESC) AS located
                FROM entity_encounters h JOIN entities e ON e.id=h.entity_id
                JOIN turns t ON t.id=h.turn_id LEFT JOIN entities place ON place.id=h.location_id
                WHERE h.entity_id IN ({marks}) AND e.retired_turn_id IS NULL
            )
            SELECT entity_id, name, MAX(CASE WHEN newest=1 THEN kind END),
                   MIN(turn_number), MAX(turn_number), COUNT(DISTINCT turn_number),
                   MAX(CASE WHEN located=1 THEN place END)
            FROM history GROUP BY entity_id, name ORDER BY MAX(turn_number) DESC, entity_id
        """, ids).fetchall()
    except sqlite3.OperationalError as error:
        if "no such table: entity_encounters" in str(error):
            return ""
        raise
    lines = []
    for entity, name, kind, first, last, count, place in rows:
        when = f"turn {first}" if first == last else f"first turn {first}, last turn {last} ({count}x)"
        where = f", last at {place}" if place else ""
        lines.append(f"- {name} [{entity}]: {kind} {when}{where}")
    return "ENCOUNTER HISTORY (recorded visits only):\n" + "\n".join(lines) if lines else ""
