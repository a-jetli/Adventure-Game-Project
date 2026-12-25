from game import consequences
from game.identity import new_stable_id, normalize_alias

LIVE = "status IN ('active', 'disputed')"
RELATION_STATUS = {"establish": "active", "dispute": "disputed", "end": "ended"}


class Unusable(ValueError):
    pass


def insert_fact(db, fact_id, subject_id, text, visibility, turn_id, now, *, status="active", origin="narrator"):
    db.execute("""INSERT INTO facts (id, subject_id, text, visibility, status, origin, source_turn_id, created_at)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
               (fact_id, subject_id, text, visibility, status, origin, turn_id, now))


def apply(db, proposed, turn_id: int, now: str) -> list[tuple[str, tuple]]:
    writer, rules = _Writer(db, turn_id, now), []
    for item in proposed.new_entities:
        _skip_unusable(writer.entity, item)
    for item in proposed.new_entities:
        _skip_unusable(writer.parent, item)
    for item in proposed.aliases:
        _skip_unusable(writer.aliases, item)
    for item in proposed.facts:
        fact_id = _skip_unusable(writer.new_fact if item.action == "establish" else writer.change_fact, item)
        if fact_id and item.action == "establish":
            due = writer.due(item)
            rules.append((fact_id, consequences.prepare(item.consequences, fact_id, due, writer.find, writer.kind)))
    for item in proposed.hooks:
        _skip_unusable(writer.hook, item)
    for item in proposed.relations:
        _skip_unusable(writer.relation, item)
    return rules


def _skip_unusable(action, item):
    try:
        return action(item)
    except Unusable:
        return None


class _Writer:
    def __init__(self, db, turn_id: int, now: str):
        self.db, self.turn_id, self.now, self.temporary = db, turn_id, now, {}

    def row(self, query: str, *values):
        return self.db.execute(query, values).fetchone()

    def kind(self, entity_id: str) -> str | None:
        row = self.row("SELECT kind FROM entities WHERE id = ?", entity_id)
        return row and row[0]

    def find(self, reference: str | None) -> str:
        entity_id = self.temporary.get(reference, reference)
        if not entity_id or not self.kind(entity_id):
            raise Unusable(reference)
        return entity_id

    def owners(self, key: str) -> dict[str, tuple[str, bool]]:
        return {row["id"]: (row["kind"], normalize_alias(row["name"]) == key) for row in self.db.execute(
            """SELECT id, kind, name FROM entities WHERE lower(trim(name)) = ?
               OR id IN (SELECT entity_id FROM entity_aliases WHERE normalized_alias = ?)""", (key, key))}

    def alias(self, entity_id: str, name: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO entity_aliases VALUES (?, ?, ?, ?)",
                        (entity_id, name.strip(), normalize_alias(name), self.turn_id))

    def entity(self, item) -> None:
        names = [name for name in (item.name, *item.aliases) if name.strip()]
        matches = {entity_id: kind for name in names
                   for entity_id, (kind, named) in self.owners(normalize_alias(name)).items() if named or kind == item.kind}
        if len(matches) > 1 or matches and item.kind not in matches.values():
            raise Unusable(item.name)
        if matches:
            entity_id = next(iter(matches))
        else:
            entity_id = new_stable_id(item.kind)
            self.db.execute("INSERT INTO entities (id, kind, name, created_turn_id, created_at) VALUES (?, ?, ?, ?, ?)",
                            (entity_id, item.kind, item.name.strip(), self.turn_id, self.now))
        self.temporary[item.temporary_id] = entity_id
        for name in names:
            if not matches and name == item.name or self.owners(normalize_alias(name)).keys() <= {entity_id}:
                self.alias(entity_id, name)

    def parent(self, item) -> None:
        if item.parent_ref:
            child, parent = self.find(item.temporary_id), self.find(item.parent_ref)
            if child != parent and self.kind(child) == self.kind(parent) == "location":
                self.db.execute("UPDATE entities SET parent_id = ? WHERE id = ? AND parent_id IS NULL", (parent, child))

    def aliases(self, item) -> None:
        entity_id = self.find(item.entity_ref)
        for name in item.aliases:
            if name.strip() and self.owners(normalize_alias(name)).keys() <= {entity_id}:
                self.alias(entity_id, name)

    def fact_named(self, subject_id: str, text: str) -> str | None:
        return next((row["id"] for row in self.db.execute(
            f"SELECT id, text FROM facts WHERE subject_id = ? AND {LIVE}", (subject_id,))
            if normalize_alias(row["text"]) == normalize_alias(text)), None)

    @staticmethod
    def due(item) -> tuple[int, int] | None:
        return (item.due_day, consequences.minute(item.due_time)) if item.due_day and item.due_time else None

    def new_fact(self, item) -> str | None:
        subject_id, text = self.find(item.subject_ref), item.text.strip()
        if not text or self.fact_named(subject_id, text):
            return None
        fact_id = new_stable_id("fact")
        insert_fact(self.db, fact_id, subject_id, text, item.visibility, self.turn_id, self.now)
        if due := self.due(item):
            self.db.execute("INSERT INTO fact_rules (fact_id, due_day, due_minute) VALUES (?, ?, ?)", (fact_id, *due))
        return fact_id

    def change_fact(self, item) -> None:
        fact = self.row(f"SELECT * FROM facts WHERE id = ? AND {LIVE}", item.fact_ref)
        if fact is None:
            raise Unusable(item.fact_ref)
        if item.action == "reveal":
            self.db.execute("UPDATE facts SET visibility = 'known' WHERE id = ?", (fact["id"],))
        elif item.action == "end":
            self.db.execute("UPDATE facts SET status = 'ended', ended_turn_id = ? WHERE id = ?",
                            (self.turn_id, fact["id"]))
        elif item.action == "confirm":
            self.db.execute("UPDATE facts SET status = 'active' WHERE id = ?", (fact["id"],))
        else:
            text = item.text.strip()
            rival = text and self.fact_named(fact["subject_id"], text)
            self.db.execute("UPDATE facts SET status = 'disputed' WHERE id IN (?, ?)", (fact["id"], rival))
            if text and not rival:
                insert_fact(self.db, new_stable_id("fact"), fact["subject_id"], text, item.visibility,
                            self.turn_id, self.now, status="disputed")

    def hook(self, item) -> None:
        anchor_id = self.find(item.anchor_ref) if item.anchor_ref else None
        title, summary = item.title.strip(), item.summary.strip()
        if item.action == "open":
            known = next((row["id"] for row in self.db.execute(
                "SELECT id, title FROM hooks WHERE status = 'open' AND anchor_entity_id IS ?", (anchor_id,))
                if _plain(row["title"]) == _plain(title)), None)
            if not known:
                if title:
                    self.db.execute("""INSERT INTO hooks (id, title, summary, anchor_entity_id, opened_turn_id,
                                                          last_reinforced_turn_id) VALUES (?, ?, ?, ?, ?, ?)""",
                                    (new_stable_id("hook"), title, summary, anchor_id, self.turn_id, self.turn_id))
                return
        else:
            known = item.hook_ref
        if item.action in ("open", "reinforce"):
            self.db.execute("""UPDATE hooks SET summary = COALESCE(NULLIF(?, ''), summary),
                                   anchor_entity_id = COALESCE(?, anchor_entity_id), last_reinforced_turn_id = ?
                               WHERE id = ? AND status = 'open'""", (summary, anchor_id, self.turn_id, known))
        else:
            self.db.execute("""UPDATE hooks SET status = ?, closed_turn_id = ?, last_reinforced_turn_id = ?
                               WHERE id = ? AND status = 'open'""",
                            ("resolved" if item.action == "resolve" else "abandoned", self.turn_id, self.turn_id, known))

    def relation(self, item) -> None:
        subject_id, object_id = self.find(item.subject_ref), self.find(item.object_ref)
        relation, note = normalize_alias(item.relation), item.note.strip()
        if subject_id == object_id:
            return
        known = self.row(f"""SELECT id FROM entity_relations WHERE subject_id = ? AND relation = ? AND object_id = ?
                             AND {LIVE} ORDER BY id DESC""", subject_id, relation, object_id)
        status = RELATION_STATUS[item.action]
        if known:
            self.db.execute("""UPDATE entity_relations SET status = ?, ended_turn_id = ?,
                                   note = COALESCE(NULLIF(?, ''), note) WHERE id = ?""",
                            (status, self.turn_id if status == "ended" else None, note, known["id"]))
        elif item.action == "establish":
            self.db.execute("""INSERT OR IGNORE INTO entity_relations (subject_id, relation, object_id, source_turn_id, note)
                               VALUES (?, ?, ?, ?, ?)""", (subject_id, relation, object_id, self.turn_id, note))


def _plain(title: str) -> str:
    return normalize_alias(title.replace("’", "'").replace("‘", "'"))
