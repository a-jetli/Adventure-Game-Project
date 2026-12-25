from collections import Counter

from game.identity import normalize_alias

GEAR = ("weapons", "armor", "consumables", "trinkets")


def _acquired(before: dict, after: dict) -> set[str]:
    gained = set()
    for group in GEAR:
        had = Counter(normalize_alias(item["name"]) for item in before.get(group, ()))
        for item in after[group]:
            key = normalize_alias(item["name"])
            if had[key]:
                had[key] -= 1
            elif key not in {"", "none", "fists"}:
                gained.add(item["name"])
    return gained


def record(store, db, turn_id: int, state: dict, before: dict, state_changes: dict) -> None:
    here, acquired = state["location"] or "", _acquired(before, state)
    visited = normalize_alias(before.get("location") or "") != normalize_alias(here)
    people = [{**npc, "name": npc["name"] or npc["id"].replace("-", " ")} for npc in state["npcs"].values()
              if npc["last_seen_turn"] == state["session_turn"]]
    places = {here, *(npc["location"] or "" for npc in people)}
    ids = store.ensure_entities(
        [("location", place, ()) for place in places if normalize_alias(place) not in {"", "unknown"}]
        + [("item", name, ()) for name in acquired]
        + [("person", npc["name"], (npc["id"], *npc["aliases"])) for npc in people], db, turn_id)

    def resolve(kind, name):
        return ids.get((kind, normalize_alias(name)))

    location = resolve("location", here)
    rows = [(location, "visited", None)] if visited else []
    rows += [(resolve("person", npc["name"]), "present", resolve("location", npc["location"] or here))
             for npc in people]
    rows += [(resolve("item", name), "acquired", location) for name in acquired]
    if location:
        rows += [(row[0], "present", location) for row in db.execute(
            """SELECT r.subject_id FROM entity_relations r JOIN entities e ON e.id = r.subject_id
               WHERE r.source_turn_id = ? AND r.object_id = ? AND r.status = 'active'
                 AND r.relation = 'present at' AND e.kind IN ('item', 'creature', 'faction')""",
            (turn_id, location))]
    foes = [normalize_alias(foe["name"]) for foe in state_changes.get("encounters", ())]
    if state_changes.get("combat_triggered") and foes:
        rows += [(row[0], "present", location) for row in db.execute(
            f"""SELECT MIN(e.id) FROM entities e JOIN entity_aliases a ON a.entity_id = e.id
                WHERE e.kind = 'creature' AND a.normalized_alias IN ({",".join("?" * len(foes))})
                GROUP BY a.normalized_alias HAVING COUNT(DISTINCT e.id) = 1""", foes)]
    db.executemany("INSERT OR IGNORE INTO entity_encounters VALUES (?, ?, ?, ?)",
                   [(entity, turn_id, kind, place) for entity, kind, place in rows if entity])


def history(db, entity_ids) -> str:
    rows = db.execute(f"""
        WITH history AS (
            SELECT h.entity_id, e.name, h.kind, t.turn_number, place.name AS place,
                   ROW_NUMBER() OVER (PARTITION BY h.entity_id
                       ORDER BY t.turn_number DESC, h.kind) AS newest,
                   ROW_NUMBER() OVER (PARTITION BY h.entity_id
                       ORDER BY place.name IS NULL, t.turn_number DESC) AS located
            FROM entity_encounters h JOIN entities e ON e.id = h.entity_id
            JOIN turns t ON t.id = h.turn_id LEFT JOIN entities place ON place.id = h.location_id
            WHERE h.entity_id IN ({",".join("?" * len(entity_ids))})
        )
        SELECT entity_id, name, MAX(CASE WHEN newest = 1 THEN kind END),
               MIN(turn_number), MAX(turn_number), COUNT(DISTINCT turn_number),
               MAX(CASE WHEN located = 1 THEN place END)
        FROM history GROUP BY entity_id, name ORDER BY MAX(turn_number) DESC, entity_id""", list(entity_ids))
    lines = []
    for entity, name, kind, first, last, count, place in rows:
        when = f"turn {first}" if first == last else f"first turn {first}, last turn {last} ({count}x)"
        lines.append(f"- {name} [{entity}]: {kind} {when}" + (f", last at {place}" if place else ""))
    return "ENCOUNTER HISTORY (recorded visits only):\n" + "\n".join(lines) if lines else ""
