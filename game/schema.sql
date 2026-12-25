CREATE TABLE IF NOT EXISTS campaign (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version INTEGER NOT NULL,
    state_json TEXT NOT NULL,
    player_name TEXT NOT NULL,
    current_turn INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_number INTEGER NOT NULL UNIQUE,
    player_input TEXT NOT NULL,
    narrative TEXT NOT NULL,
    state_changes_json TEXT NOT NULL,
    accepted_changes_json TEXT NOT NULL DEFAULT '[]',
    combat_json TEXT,
    aftermath TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    recap TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('location', 'person', 'creature', 'item', 'faction')),
    name TEXT NOT NULL,
    parent_id TEXT REFERENCES entities(id),
    created_turn_id INTEGER REFERENCES turns(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entity_aliases (
    entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    source_turn_id INTEGER REFERENCES turns(id),
    PRIMARY KEY (entity_id, normalized_alias)
);
CREATE TABLE IF NOT EXISTS entity_relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id TEXT NOT NULL REFERENCES entities(id),
    relation TEXT NOT NULL,
    object_id TEXT NOT NULL REFERENCES entities(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'ended', 'disputed')),
    source_turn_id INTEGER NOT NULL REFERENCES turns(id),
    ended_turn_id INTEGER REFERENCES turns(id),
    note TEXT NOT NULL DEFAULT '',
    UNIQUE (subject_id, relation, object_id, source_turn_id)
);
CREATE TABLE IF NOT EXISTS entity_encounters (
    entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    turn_id INTEGER NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('visited', 'present', 'acquired')),
    location_id TEXT REFERENCES entities(id),
    PRIMARY KEY (entity_id, turn_id, kind)
);
CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES entities(id),
    text TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK (visibility IN ('known', 'hinted', 'hidden')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'ended', 'disputed')),
    origin TEXT NOT NULL CHECK (origin IN ('engine', 'narrator', 'worker')),
    source_turn_id INTEGER NOT NULL REFERENCES turns(id),
    ended_turn_id INTEGER REFERENCES turns(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fact_rules (
    fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE,
    due_day INTEGER NOT NULL,
    due_minute INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fact_consequences (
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
);
CREATE TABLE IF NOT EXISTS hooks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'dormant', 'resolved', 'abandoned')),
    anchor_entity_id TEXT REFERENCES entities(id),
    priority INTEGER NOT NULL DEFAULT 0,
    opened_turn_id INTEGER NOT NULL REFERENCES turns(id),
    last_reinforced_turn_id INTEGER NOT NULL REFERENCES turns(id),
    closed_turn_id INTEGER REFERENCES turns(id)
);

CREATE INDEX IF NOT EXISTS entity_name_lookup_idx ON entities(lower(trim(name)));
CREATE INDEX IF NOT EXISTS entity_alias_lookup_idx ON entity_aliases(normalized_alias);
CREATE INDEX IF NOT EXISTS entity_parent_idx ON entities(parent_id);
CREATE INDEX IF NOT EXISTS entity_encounters_turn_idx ON entity_encounters(turn_id);
CREATE INDEX IF NOT EXISTS relation_subject_idx ON entity_relations(subject_id, status);
CREATE INDEX IF NOT EXISTS relation_object_idx ON entity_relations(object_id, status);
CREATE INDEX IF NOT EXISTS fact_subject_idx ON facts(subject_id, status, visibility);
CREATE INDEX IF NOT EXISTS fact_consequences_pending ON fact_consequences(fact_id)
    WHERE fired_turn_id IS NULL AND refusal IS NULL;
CREATE INDEX IF NOT EXISTS hook_anchor_idx ON hooks(anchor_entity_id, status);

CREATE VIRTUAL TABLE IF NOT EXISTS facts_search USING fts5(record_id UNINDEXED, text, tokenize = 'unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS turns_search USING fts5(record_id UNINDEXED, body, tokenize = 'unicode61');
CREATE TRIGGER IF NOT EXISTS facts_search_insert AFTER INSERT ON facts BEGIN
    INSERT INTO facts_search(record_id, text) VALUES (new.id, new.text);
END;
DROP TRIGGER IF EXISTS turns_search_insert;
CREATE TRIGGER turns_search_insert AFTER INSERT ON turns BEGIN
    INSERT INTO turns_search(record_id, body)
    VALUES (new.id, new.player_input || ' ' || new.narrative || ' ' || new.aftermath);
END;
