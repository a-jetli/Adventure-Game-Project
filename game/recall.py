from dataclasses import dataclass

from game import encounters
from game.identity import normalize_alias
from game.memory import PRESENCE_RELATION, TURN_TEXT, marks, name_index, find_mentions, turn_record
from game.relevance import terms

LIVE = "status IN ('active', 'disputed')"
STALL_TURNS = 4
FOCUS_TURNS = 3
MANY_THREADS = 20
NEWS_LASTS_TURNS = 30
HIDDEN = " (HIDDEN — the player does not know this; let it shape events, never state it outright)"


@dataclass(frozen=True)
class Entity:
    id: str
    kind: str
    name: str
    aliases: tuple[str, ...]

    def label(self) -> str:
        also = f" (also {', '.join(self.aliases)})" if self.aliases else ""
        return f"{self.name}{also} [{self.kind} {self.id}]"


@dataclass(frozen=True)
class Fact:
    id: str
    subject_id: str
    subject: str
    text: str
    visibility: str
    status: str
    turn: int
    promise: bool


@dataclass(frozen=True)
class LocalWorld:
    location: Entity
    ancestors: tuple[Entity, ...]
    connections: tuple[tuple[str, str, Entity, str], ...]
    present: tuple[Entity, ...]
    facts: tuple[Fact, ...]
    history: str

    def blocks(self, already_listed) -> list[str]:
        blocks = ["\n".join(["WHERE THEY ARE (stored records — these IDs are permanent):", f"- {self.location.label()}",
                             *(f"- within {parent.label()}" for parent in self.ancestors)])]
        if self.history:
            blocks.append(self.history)
        if self.connections:
            blocks.append("\n".join(["KNOWN WAYS ON (established layout — stay consistent):", *(
                f"- {relation} {way}: {other.label()}" + (f" — {note}" if note else "")
                for relation, way, other, note in self.connections)]))
        others = [entity for entity in self.present if entity.id not in already_listed]
        if others:
            blocks.append("\n".join(["ALSO HERE (people, creatures, and things the records place here):",
                                     *(f"- {entity.label()}" for entity in others)]))
        if self.facts:
            blocks.append("\n".join(["RECORDED FACTS (respect active facts; disputed facts need new evidence):", *(
                f"- {fact.id} | {fact.subject}: {fact.text}"
                + (HIDDEN if fact.visibility == "hidden" else "")
                + (" (DISPUTED: do not choose a version without new evidence)" if fact.status == "disputed" else "")
                for fact in self.facts)]))
        return blocks


def _visibility_tag(row) -> str:
    return "" if row["visibility"] == "known" else f" [{row['visibility']}]"


def _fact_line(row, name: str) -> str:
    return (f"- {row['id']} | {name}: {row['text']}{_visibility_tag(row)}"
            + (" [DISPUTED]" if row["status"] == "disputed" else ""))


def entities_by_id(db, ids) -> dict[str, Entity]:
    ids, aliases = list(dict.fromkeys(ids)), {}
    for entity_id, alias in db.execute(
            f"SELECT entity_id, alias FROM entity_aliases WHERE entity_id IN ({marks(ids)})", ids):
        aliases.setdefault(entity_id, []).append(alias)
    found = {row["id"]: Entity(row["id"], row["kind"], row["name"], tuple(
        alias for alias in aliases.get(row["id"], ()) if normalize_alias(alias) != normalize_alias(row["name"]))[:4])
        for row in db.execute(f"SELECT id, kind, name FROM entities WHERE id IN ({marks(ids)})", ids)}
    return {entity_id: found[entity_id] for entity_id in ids if entity_id in found}


def _ended_facts(db, ids) -> list:
    return db.execute(
        f"""SELECT f.*, e.name AS subject_name FROM facts f JOIN entities e ON e.id = f.subject_id
            LEFT JOIN fact_rules r ON r.fact_id = f.id
            LEFT JOIN fact_consequences c ON c.fact_id = f.id AND c.trigger_kind = 'acquired' AND c.refusal IS NULL
            WHERE f.status = 'ended' AND f.ended_turn_id IS NOT NULL
              AND (f.subject_id IN ({marks(ids)}) OR c.trigger_ref IN ({marks(ids)}))
            GROUP BY f.id ORDER BY r.fact_id IS NULL AND c.id IS NULL, f.ended_turn_id DESC, f.id LIMIT 4""",
        [*ids, *ids]).fetchall()


def linked_memory(db, entity_ids) -> str:
    entities = entities_by_id(db, entity_ids)
    if not entities:
        return ""
    ids = list(entities)
    lines = ["RELATED STORED MEMORY (matched by exact entity identity):",
             "Entities: " + ", ".join(f"{entity.name} [{entity.id}]" for entity in entities.values())]
    history = encounters.history(db, ids)
    if history:
        lines.append(history)

    def section(title, rows):
        rows = list(rows)
        if rows:
            lines.extend([title, *rows])

    section("Facts:", (_fact_line(row, entities[row["subject_id"]].name) for row in db.execute(
        f"SELECT * FROM facts WHERE {LIVE} AND subject_id IN ({marks(ids)}) ORDER BY source_turn_id DESC", ids)))
    section("Ended facts (history, not in force now; the ending alone does not show what happened next):", (
        f"- {row['id']} | {row['subject_name']}: {row['text']}{_visibility_tag(row)} [ENDED; source turn IDs: "
        f"made {row['source_turn_id']}, ended {row['ended_turn_id']}]" for row in _ended_facts(db, ids)))
    section("Relationships:", (
        f"- {row['subject_name']} [{row['subject_id']}] {row['relation']} {row['object_name']} [{row['object_id']}]"
        + (f" | {row['note']}" if row["note"] else "") for row in db.execute(
            f"""SELECT r.*, s.name AS subject_name, o.name AS object_name FROM entity_relations r
                JOIN entities s ON s.id = r.subject_id JOIN entities o ON o.id = r.object_id
                WHERE r.status = 'active' AND (r.subject_id IN ({marks(ids)}) OR r.object_id IN ({marks(ids)}))
                ORDER BY r.id DESC""", [*ids, *ids])))
    section("Unfinished threads:", (
        f"- {row['id']} | open | {row['title']}: {row['summary']}" for row in db.execute(
            f"""SELECT * FROM hooks WHERE status = 'open' AND anchor_entity_id IN ({marks(ids)})
                ORDER BY last_reinforced_turn_id DESC""", ids)))
    return "\n".join(lines)


def carried_memory(db, focus, items) -> str:
    if not focus or not items:
        return ""
    focus, items = list(dict.fromkeys(focus)), list(items)
    linked = {row[0] for row in db.execute(
        f"""SELECT object_id FROM entity_relations WHERE status = 'active'
                AND subject_id IN ({marks(focus)}) AND object_id IN ({marks(items)})
            UNION SELECT subject_id FROM entity_relations WHERE status = 'active'
                AND object_id IN ({marks(focus)}) AND subject_id IN ({marks(items)})""",
        [*focus, *items, *focus, *items])}
    index = [(name, entity_id) for name, entity_id in name_index(db) if entity_id in focus]
    linked.update(row["subject_id"] for row in db.execute(
        f"SELECT * FROM facts WHERE visibility = 'known' AND {LIVE} AND subject_id IN ({marks(items)})", items)
        if find_mentions(row["text"], index))
    return linked_memory(db, [item for item in items if item in linked])


def _facts_about(db, subjects) -> tuple[Fact, ...]:
    return tuple(Fact(*row[:7], bool(row["promise"])) for row in db.execute(
        f"""SELECT f.id, f.subject_id, e.name, f.text, f.visibility, f.status, t.turn_number,
                   r.due_day IS NOT NULL AS promise
            FROM facts f JOIN entities e ON e.id = f.subject_id JOIN turns t ON t.id = f.source_turn_id
            LEFT JOIN fact_rules r ON r.fact_id = f.id
            WHERE f.{LIVE} AND f.subject_id IN ({marks(subjects)}) ORDER BY f.source_turn_id DESC""", list(subjects)))


def tied_facts(db, focus) -> tuple[Fact, ...]:
    focus = list(focus)
    tied = {row[0] for row in db.execute(
        f"""SELECT object_id FROM entity_relations WHERE status = 'active' AND relation <> ?
                AND subject_id IN ({marks(focus)})
            UNION SELECT subject_id FROM entity_relations WHERE status = 'active' AND relation <> ?
                AND object_id IN ({marks(focus)})""",
        [PRESENCE_RELATION, *focus, PRESENCE_RELATION, *focus])} - set(focus)
    return _facts_about(db, sorted(tied))


def local_world(db, location_id: str) -> LocalWorld:
    ancestors, parent = [], location_id
    while parent := db.execute("SELECT parent_id FROM entities WHERE id = ?", (parent,)).fetchone()[0]:
        if parent in ancestors or parent == location_id:
            break
        ancestors.append(parent)
    children = [row[0] for row in db.execute(
        "SELECT id FROM entities WHERE parent_id = ? ORDER BY created_at DESC", (location_id,))]
    relations = [(row, row["object_id"] if row["subject_id"] == location_id else row["subject_id"])
                 for row in db.execute("""SELECT * FROM entity_relations WHERE status = 'active'
                     AND (subject_id = ? OR object_id = ?) ORDER BY id DESC""", (location_id, location_id))]
    entities = entities_by_id(db, [location_id, *ancestors, *children, *(other for _, other in relations)])

    connections = [("contains", "from here", entities[child], "") for child in children]
    present = {}
    for row, other_id in relations:
        other = entities[other_id]
        if other.kind == "location":
            way = "from here" if row["subject_id"] == location_id else "toward here"
            connections.append((row["relation"], way, other, row["note"]))
        elif row["relation"] == PRESENCE_RELATION and row["object_id"] == location_id:
            present[other_id] = other
    subjects = [location_id, *ancestors, *present]
    return LocalWorld(entities[location_id], tuple(entities[i] for i in ancestors), tuple(connections),
                      tuple(present.values()), _facts_about(db, subjects),
                      encounters.history(db, [location_id, *present]))


def open_threads(db) -> str:
    rows = db.execute("SELECT * FROM hooks WHERE status = 'open' ORDER BY last_reinforced_turn_id DESC LIMIT 40")
    lines = [f"- {row['id']} | open | {row['title']}: {row['summary']}" for row in rows]
    return "\n".join(["RECENT UNFINISHED THREADS (IDs remain valid across movement):", *lines]) if lines else ""


def deadlines(db, now: tuple[int, int]) -> str:
    lines = []
    for row in db.execute(f"""SELECT f.*, r.due_day, r.due_minute, e.name FROM fact_rules r
                              JOIN facts f ON f.id = r.fact_id JOIN entities e ON e.id = f.subject_id
                              WHERE f.{LIVE} AND r.due_day IS NOT NULL ORDER BY r.due_day, r.due_minute"""):
        due = (row["due_day"], row["due_minute"])
        state = "OVERDUE" if now > due else "due now" if now == due else "pending"
        if row["status"] == "disputed":
            state = "DISPUTED; do not assume this commitment is established"
        lines.append(f"- {row['id']} [{row['visibility']}, {state}] {row['name']}: {row['text']} "
                     f"Due day {due[0]} at {due[1] // 60:02}:{due[1] % 60:02}.")
    return "\n".join(["DEADLINES: overdue does not mean fulfilled. Do not invent completion.", *lines]) if lines else ""


def news(db, state) -> str:
    heard = {rumor.id for rumor in state.rumors}
    for row in db.execute(f"""SELECT f.id, f.text, f.subject_id, e.name, t.turn_number FROM facts f
                              JOIN entities e ON e.id = f.subject_id JOIN turns t ON t.id = f.source_turn_id
                              WHERE f.origin = 'worker' AND f.visibility = 'hidden' AND f.{LIVE}
                              AND f.text NOT LIKE 'Plan, not carried out:%' ORDER BY f.rowid DESC LIMIT 3"""):
        rumor_id = f"news-{row['id'][-6:]}"
        if rumor_id not in heard and state.session_turn - row["turn_number"] <= NEWS_LASTS_TURNS:
            return (f"NEWS THAT COULD REACH THE PLAYER (they do not know it): {row['name']}: {row['text']} If someone here "
                    f"could plausibly have heard, let them pass it on in their own slant, and record it with rumor_heard, "
                    f"id {rumor_id}. Otherwise leave it out.")
    return ""


def pacing(db, turn: int) -> str:
    threads, opened, updated = db.execute(
        """SELECT COALESCE(SUM(h.status = 'open'), 0), COALESCE(MAX(o.turn_number), 0),
                  COALESCE(MAX(u.turn_number), 0)
           FROM hooks h JOIN turns o ON o.id = h.opened_turn_id
           JOIN turns u ON u.id = h.last_reinforced_turn_id""").fetchone()
    pursued = db.execute(
        """SELECT h.*, t.turn_number FROM hooks h JOIN turns t ON t.id = h.last_reinforced_turn_id
           WHERE h.status = 'open' AND h.last_reinforced_turn_id > h.opened_turn_id AND t.turn_number > ?
           ORDER BY t.turn_number DESC, h.priority DESC, h.id LIMIT 1""", (turn - FOCUS_TURNS,)).fetchone()
    if pursued:
        return (f"STORY PACING: the player is pursuing \"{pursued['title']}\" [{pursued['id']}]. Move it with a "
                "concrete response, discovery, consequence or obstacle, and add no unrelated threads. If their "
                "input turns elsewhere, follow them.")
    if threads >= MANY_THREADS:
        return "STORY PACING: many threads are open. Develop or return to one of them rather than add another."
    if turn - updated >= STALL_TURNS:
        return ("STORY PACING: nothing has developed for a while. Bring a concrete opportunity into this scene: "
                "advance a relevant open thread, or start one through a person, event, offer or discovery. Honor an "
                "explicit quiet pause or a plain question.")
    if threads and turn - opened < FOCUS_TURNS:
        return "STORY PACING: give the newest threads room. Develop the player's chosen lead."
    return ""


def _word_search(db, query: str) -> list[tuple[float, str, str, str]]:
    words = sorted(terms(query))[:10]
    if not words:
        return []
    match = " AND ".join(f'"{word}"' for word in words)
    hits = [(row["rank"], "fact", row["id"], f"[fact {row['id']}]\n{row['text']}{_visibility_tag(row)}"
             + (" [DISPUTED]" if row["status"] == "disputed" else "")) for row in db.execute(
        f"""SELECT f.*, bm25(facts_search) AS rank FROM facts_search JOIN facts f ON f.id = facts_search.record_id
            WHERE facts_search MATCH ? AND f.{LIVE} ORDER BY rank LIMIT 3""", (match,))]
    hits += [(row["rank"], "turn", row["id"], f"[turn {row['id']} | Turn {row['turn_number']}]\n"
              f"Player: {row['player_input']}\nNarrator: {row['narrative']}") for row in db.execute(
        """SELECT t.*, bm25(turns_search) AS rank FROM turns_search
           JOIN turns t ON t.id = CAST(turns_search.record_id AS INTEGER)
           WHERE turns_search MATCH ? ORDER BY rank LIMIT 3""", (match,))]
    return sorted(hits, key=lambda hit: (hit[0], hit[1], str(hit[2])))


def lookup(db, request) -> str:
    blocks, missing = [], []
    turn_ids = list(dict.fromkeys(request.source_turn_ids))
    entities = list(entities_by_id(db, request.entity_ids))
    missing += [f"entity:{entity_id}" for entity_id in request.entity_ids if entity_id not in entities]
    if entities:
        blocks.append(linked_memory(db, entities))

    hits = {}
    for query in request.queries:
        for _, kind, record_id, text in _word_search(db, query):
            if kind != "turn" or record_id not in turn_ids:
                hits.setdefault((kind, record_id), text)
    if hits:
        blocks.append("\n\n".join(["WORD SEARCH RESULTS:", *hits.values()]))

    if request.include_source_excerpts:
        for row in _ended_facts(db, entities):
            turn_ids += [row["source_turn_id"], row["ended_turn_id"]]
        fact_ids = [record_id for kind, record_id in hits if kind == "fact"]
        turn_ids += [row[0] for row in db.execute(
            f"""SELECT DISTINCT source_turn_id FROM facts
                WHERE subject_id IN ({marks(entities)}) OR id IN ({marks(fact_ids)})""", [*entities, *fact_ids])]
    turn_ids = list(dict.fromkeys(turn_ids))[:12]
    turns = {row["id"]: turn_record(row) for row in db.execute(
        f"SELECT {TURN_TEXT} FROM turns WHERE id IN ({marks(turn_ids)})", turn_ids)}
    missing += [f"source_turn:{turn_id}" for turn_id in turn_ids if turn_id not in turns]
    if turns:
        blocks.append("\n\n".join(["SOURCE TURN EXCERPTS:", *(
            turns[turn_id].prompt_text() for turn_id in turn_ids if turn_id in turns)]))

    if not blocks:
        return ("No stored memory matched this request. Do not invent the missing campaign history; keep the "
                "final narration uncertain where needed.")
    if missing:
        blocks.append("MISSING REQUESTED TARGETS:\n- " + "\n- ".join(missing))
    return "\n\n".join(blocks)
