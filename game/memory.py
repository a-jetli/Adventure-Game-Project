"""Campaign persistence and background memory work.

SQLite is the source of truth. Source turns stay immutable. This save format starts fresh;
older campaign schemas are rejected without modifying them.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Callable, Literal

from pydantic import BaseModel, Field, create_model, field_validator, model_validator

from game import consequences
from game.config import reasoning_kwargs
from game.encounters import encounter_context, initialize_encounters, record_encounters
from game.identity import new_stable_id, stable_id_kind, normalize_alias
from game.packet import estimate_tokens
from game.schema import EntityProposal, MemoryRequest, NarratorMemoryProposals
from game.stats import CallRecord, usage_counts


if TYPE_CHECKING:
    from game.world import WorldReviewCandidate, WorldReviewOutput


SCHEMA_VERSION = 6
# Every turn stays word for word until the unsummarized history passes this size.
HISTORY_LIMIT_TOKENS = 180_000
ARCHIVE_BATCH_SIZE = 15
MAX_BACKGROUND_ATTEMPTS = 3
STORY_REASONING_EFFORT = "low"
SEARCH_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "into", "what",
    "when", "where", "who", "why", "how", "you", "your", "they", "them",
    "their", "was", "were", "are", "have", "had", "did", "does", "about",
}
PRESENCE_RELATION = "present at"
NO_LOCATION = {"", "unknown"}  # normalized values that name no place


def turns_to_archive(history: list[str]) -> int:
    """How many of the oldest turns to summarize now. Usually none."""
    return ARCHIVE_BATCH_SIZE if sum(map(estimate_tokens, history)) > HISTORY_LIMIT_TOKENS else 0


def _visibility_tag(row: sqlite3.Row) -> str:
    return "" if row["visibility"] == "known" else f" [{row['visibility']}]"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _terms(text: str) -> set[str]:
    return {
        word for word in re.findall(r"[a-z0-9']+", text.lower())
        if len(word) > 2 and word not in SEARCH_STOPWORDS
    }


def _hook_title(value: str) -> str:
    return normalize_alias(value.replace("’", "'").replace("‘", "'"))


def _near_duplicate_fact(left: str, right: str) -> bool:
    """Catch reworded copies from the same subject and source turn."""
    left_terms = _terms(left)
    right_terms = _terms(right)
    if not left_terms or not right_terms:
        return normalize_alias(left) == normalize_alias(right)
    return len(left_terms & right_terms) / min(len(left_terms), len(right_terms)) >= 0.8


@dataclass(frozen=True)
class TurnRecord:
    id: int
    turn_number: int
    player_input: str
    narrative: str
    state_changes: dict
    accepted_changes: dict
    combat: dict | None = None
    aftermath: str = ""

    def prompt_text(self) -> str:
        parts = [
            f"[Turn {self.turn_number}]",
            f"Player: {self.player_input}",
            f"Narrator: {self.narrative}",
        ]
        if self.combat:
            result = self.combat.get("result", "unknown")
            log = self.combat.get("log", [])
            parts.append(f"Combat: {result}. {' '.join(str(x) for x in log)}")
        if self.aftermath:
            parts.append(f"Aftermath: {self.aftermath}")
        return "\n".join(parts)


@dataclass(frozen=True)
class WorkerEntityContext:
    id: str
    kind: str
    name: str


@dataclass(frozen=True)
class WorkerHookContext:
    id: str
    title: str
    summary: str
    status: str
    anchor_id: str | None
    opened_turn_id: int = 0
    last_reinforced_turn_id: int = 0


@dataclass(frozen=True)
class WorkerArcContext:
    id: str
    title: str
    summary: str
    entity_ids: tuple[str, ...]


@dataclass(frozen=True)
class ArchiveCandidate:
    revision: int
    turns: tuple[TurnRecord, ...]
    job_id: str | None = None
    schema_version: int = SCHEMA_VERSION
    entities: tuple[WorkerEntityContext, ...] = ()
    hooks: tuple[WorkerHookContext, ...] = ()
    arcs: tuple[WorkerArcContext, ...] = ()
    previous_error: str = ""

    @property
    def turn_ids(self) -> tuple[int, ...]:
        return tuple(turn.id for turn in self.turns)


@dataclass(frozen=True)
class ArcEventContext:
    id: str
    title: str
    summary: str
    position: int
    source_turn_ids: tuple[int, ...]


@dataclass(frozen=True)
class ArcRefreshCandidate:
    revision: int
    job_id: str
    schema_version: int
    arc_id: str
    title: str
    events: tuple[ArcEventContext, ...]
    turns: tuple[TurnRecord, ...]

    @property
    def event_ids(self) -> tuple[str, ...]:
        return tuple(event.id for event in self.events)

    @property
    def turn_ids(self) -> tuple[int, ...]:
        return tuple(turn.id for turn in self.turns)


class WorkerSourceLink(BaseModel):
    turn_id: int = Field(ge=1)
    evidence: str = Field(default="", max_length=500)


class WorkerEventEntityLink(BaseModel):
    entity_id: str = Field(min_length=1, max_length=80)
    role: str = Field(default="", max_length=100)

    @field_validator("entity_id")
    @classmethod
    def entity_id_is_typed(cls, value: str) -> str:
        if stable_id_kind(value) not in {
            "location", "person", "creature", "item", "faction",
        }:
            raise ValueError("entity_id must be a stable entity ID")
        return value


class StoryEventDraft(BaseModel):
    temporary_id: str = Field(pattern=r"^new:event-[a-z0-9][a-z0-9-]{0,55}$")
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=2000)
    sources: list[WorkerSourceLink] = Field(min_length=1, max_length=ARCHIVE_BATCH_SIZE)
    entities: list[WorkerEventEntityLink] = Field(default_factory=list, max_length=12)
    covered_state_keys: list[str] = Field(default_factory=list, max_length=512)
    arc_ref: str | None = Field(default=None, max_length=80)

    @field_validator("arc_ref")
    @classmethod
    def arc_ref_is_typed_or_temporary(cls, value: str | None) -> str | None:
        if (
            value is not None
            and stable_id_kind(value) != "arc"
            and not re.fullmatch(r"new:arc-[a-z0-9][a-z0-9-]{0,57}", value)
        ):
            raise ValueError("arc_ref must be a stable or temporary arc ID")
        return value


class WorkerArcDraft(BaseModel):
    temporary_id: str = Field(pattern=r"^new:arc-[a-z0-9][a-z0-9-]{0,57}$")
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=1200)


class WorkerFactDraft(BaseModel):
    subject_id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=1000)
    visibility: Literal["known", "hinted"]
    source: WorkerSourceLink

    @field_validator("subject_id")
    @classmethod
    def subject_id_is_typed(cls, value: str) -> str:
        if stable_id_kind(value) not in {
            "location", "person", "creature", "item", "faction",
        }:
            raise ValueError("subject_id must be a stable entity ID")
        return value


class WorkerHookDraft(BaseModel):
    action: Literal["open", "reinforce", "resolve", "abandon"]
    hook_id: str | None = Field(default=None, max_length=80)
    title: str = Field(default="", max_length=200)
    summary: str = Field(default="", max_length=1000)
    anchor_entity_id: str | None = Field(default=None, max_length=80)
    priority: int | None = Field(default=None, ge=0, le=100)
    source: WorkerSourceLink

    @field_validator("anchor_entity_id")
    @classmethod
    def anchor_id_is_typed(cls, value: str | None) -> str | None:
        if value is not None and stable_id_kind(value) not in {
            "location", "person", "creature", "item", "faction",
        }:
            raise ValueError("anchor_entity_id must be a stable entity ID")
        return value

    @model_validator(mode="after")
    def action_has_the_right_identity(self):
        if self.action == "open":
            if self.hook_id is not None:
                raise ValueError("a new hook cannot have a hook_id")
            if not self.title.strip():
                raise ValueError("a new hook needs a title")
        elif stable_id_kind(self.hook_id or "") != "hook":
            raise ValueError("an existing hook action needs a stable hook ID")
        return self


class StoryMemoryOutput(BaseModel):
    """Typed story-memory proposal returned by the background worker."""

    events: list[StoryEventDraft] = Field(min_length=1, max_length=8)
    facts: list[WorkerFactDraft] = Field(default_factory=list, max_length=24)
    hooks: list[WorkerHookDraft] = Field(default_factory=list, max_length=12)
    new_arcs: list[WorkerArcDraft] = Field(default_factory=list, max_length=4)


class ArcSummaryOutput(BaseModel):
    summary: str = Field(min_length=1, max_length=1200)
    covered_event_ids: list[str] = Field(min_length=1, max_length=200)
    covered_source_turn_ids: list[int] = Field(min_length=1, max_length=1000)


@dataclass(frozen=True)
class CompactionProposal:
    candidate: ArchiveCandidate | ArcRefreshCandidate | WorldReviewCandidate
    output: StoryMemoryOutput | ArcSummaryOutput | WorldReviewOutput | None
    error: str | None = None


class MemoryValidationError(ValueError):
    """A narrator memory proposal could not be linked to campaign records."""


@dataclass(frozen=True)
class PreparedEntity:
    id: str
    kind: str
    name: str
    aliases: tuple[str, ...]
    parent_id: str | None


@dataclass(frozen=True)
class PreparedFact:
    id: str
    subject_id: str
    text: str
    visibility: str
    action: str = "establish"
    competing_id: str | None = None
    due_day: int | None = None
    due_time: str | None = None
    consequences: tuple[consequences.PreparedRule, ...] = ()


@dataclass(frozen=True)
class PreparedHook:
    action: str
    id: str
    title: str
    summary: str
    anchor_id: str | None
    priority: int | None


@dataclass(frozen=True)
class PreparedRelation:
    action: str
    record_id: int | None
    subject_id: str
    relation: str
    object_id: str
    note: str


@dataclass(frozen=True)
class PreparedNarratorMemory:
    entities: tuple[PreparedEntity, ...] = ()
    aliases: tuple[tuple[str, str], ...] = ()
    facts: tuple[PreparedFact, ...] = ()
    hooks: tuple[PreparedHook, ...] = ()
    relations: tuple[PreparedRelation, ...] = ()


# ── typed records, as the packet builder reads them back ──────────────────────

@dataclass(frozen=True)
class WorldEntity:
    id: str
    kind: str
    name: str
    parent_id: str | None = None
    aliases: tuple[str, ...] = ()

    def label(self) -> str:
        extra = f" (also {', '.join(self.aliases)})" if self.aliases else ""
        return f"{self.name}{extra} [{self.kind} {self.id}]"


@dataclass(frozen=True)
class WorldFactRecord:
    id: str
    subject_id: str
    text: str
    visibility: str
    status: str = "active"
    turn: int = 0
    promise: bool = False   # it has a deadline
    subject: str = ""


@dataclass(frozen=True)
class WorldHook:
    id: str
    title: str
    summary: str
    status: str
    anchor_id: str | None
    priority: int
    turn: int = 0


@dataclass(frozen=True)
class StoryActivity:
    """Pacing evidence from committed thread changes, not a judgment of prose."""

    open_threads: int = 0
    last_opened_turn: int = 0
    last_updated_turn: int = 0
    recent_thread: WorldHook | None = None
    recent_thread_turn: int = 0


@dataclass(frozen=True)
class WorldRelation:
    subject_id: str
    relation: str
    object_id: str
    status: str
    note: str


@dataclass(frozen=True)
class MemorySearchHit:
    """One ranked result from SQLite's built-in word search."""

    kind: str
    record_id: str
    title: str
    text: str
    rank: float


@dataclass(frozen=True)
class RetrievalResult:
    """Stored memory returned for one private LLM request."""

    text: str
    found_records: int
    missing_targets: tuple[str, ...] = ()
    ambiguous_queries: tuple[str, ...] = ()


@dataclass(frozen=True)
class LocalWorld:
    """What the typed records know about where the player is standing."""

    location: WorldEntity | None = None
    ancestors: tuple[WorldEntity, ...] = ()        # nearest parent first
    connections: tuple[tuple[WorldRelation, WorldEntity], ...] = ()
    present: tuple[WorldEntity, ...] = ()
    facts: tuple[WorldFactRecord, ...] = ()
    hooks: tuple[WorldHook, ...] = ()
    history: str = ""

    @property
    def empty(self) -> bool:
        return not (self.location or self.present or self.facts or self.hooks)

    def names(self) -> dict[str, str]:
        """Stable ID to display name, for every entity this packet mentions."""
        entities = [self.location, *self.ancestors, *self.present]
        entities += [other for _, other in self.connections]
        return {entity.id: entity.name for entity in entities if entity is not None}


def saved_campaign(path: str | Path) -> tuple[dict, dict]:
    """What the save list shows, without opening and upgrading every campaign."""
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
    """Thread-safe campaign store. Every operation owns its SQLite connection."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 10000")
        return db

    def _initialize(self) -> None:
        with self._write_lock, self._connect() as db:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if tables:
                file_version = db.execute("PRAGMA user_version").fetchone()[0]
                row = (db.execute("SELECT schema_version FROM campaign WHERE id=1").fetchone()
                       if "campaign" in tables else None)
                version = int(row[0]) if row else file_version
                if version != SCHEMA_VERSION or file_version != SCHEMA_VERSION:
                    raise RuntimeError(
                        f"campaign schema {version} is unsupported by schema {SCHEMA_VERSION}; "
                        "start a new campaign. The existing file was not changed."
                    )
            db.execute("PRAGMA journal_mode = WAL")
            schema = (
                """
                BEGIN IMMEDIATE;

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
                    accepted_changes_json TEXT NOT NULL DEFAULT '{}',
                    combat_json TEXT,
                    aftermath TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS entities (
                    id TEXT PRIMARY KEY CHECK (
                        (kind = 'location' AND length(id) = 36
                            AND substr(id, 1, 4) = 'loc:'
                            AND substr(id, 5) NOT GLOB '*[^0-9a-f]*')
                        OR (kind = 'person' AND length(id) = 36
                            AND substr(id, 1, 4) = 'npc:'
                            AND substr(id, 5) NOT GLOB '*[^0-9a-f]*')
                        OR (kind = 'creature' AND length(id) = 41
                            AND substr(id, 1, 9) = 'creature:'
                            AND substr(id, 10) NOT GLOB '*[^0-9a-f]*')
                        OR (kind = 'item' AND length(id) = 37
                            AND substr(id, 1, 5) = 'item:'
                            AND substr(id, 6) NOT GLOB '*[^0-9a-f]*')
                        OR (kind = 'faction' AND length(id) = 40
                            AND substr(id, 1, 8) = 'faction:'
                            AND substr(id, 9) NOT GLOB '*[^0-9a-f]*')
                    ),
                    kind TEXT NOT NULL CHECK (
                        kind IN ('location', 'person', 'creature', 'item', 'faction')
                    ),
                    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                    parent_id TEXT REFERENCES entities(id),
                    created_turn_id INTEGER REFERENCES turns(id),
                    retired_turn_id INTEGER REFERENCES turns(id),
                    created_at TEXT NOT NULL,
                    CHECK (parent_id IS NULL OR parent_id <> id)
                );

                CREATE TABLE IF NOT EXISTS entity_aliases (
                    entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                    alias TEXT NOT NULL CHECK (length(trim(alias)) > 0),
                    normalized_alias TEXT NOT NULL CHECK (
                        length(trim(normalized_alias)) > 0
                    ),
                    source_turn_id INTEGER REFERENCES turns(id),
                    PRIMARY KEY (entity_id, normalized_alias)
                );

                CREATE TABLE IF NOT EXISTS entity_relations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject_id TEXT NOT NULL REFERENCES entities(id),
                    relation TEXT NOT NULL CHECK (length(trim(relation)) > 0),
                    object_id TEXT NOT NULL REFERENCES entities(id),
                    status TEXT NOT NULL DEFAULT 'active' CHECK (
                        status IN ('active', 'ended', 'disputed')
                    ),
                    source_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    ended_turn_id INTEGER REFERENCES turns(id),
                    note TEXT NOT NULL DEFAULT '',
                    UNIQUE (subject_id, relation, object_id, source_turn_id)
                );

                CREATE TABLE IF NOT EXISTS facts (
                    id TEXT PRIMARY KEY CHECK (
                        length(id) = 37 AND substr(id, 1, 5) = 'fact:'
                        AND substr(id, 6) NOT GLOB '*[^0-9a-f]*'
                    ),
                    subject_id TEXT NOT NULL REFERENCES entities(id),
                    text TEXT NOT NULL CHECK (length(trim(text)) > 0),
                    visibility TEXT NOT NULL CHECK (
                        visibility IN ('known', 'hinted', 'hidden')
                    ),
                    status TEXT NOT NULL DEFAULT 'active' CHECK (
                        status IN ('active', 'ended', 'disputed')
                    ),
                    origin TEXT NOT NULL CHECK (
                        origin IN ('engine', 'narrator', 'worker')
                    ),
                    source_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    ended_turn_id INTEGER REFERENCES turns(id),
                    evidence TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fact_rules (
                    fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE,
                    due_day INTEGER CHECK (due_day >= 1),
                    due_minute INTEGER CHECK (due_minute BETWEEN 0 AND 1439),
                    expires_at_deadline INTEGER NOT NULL DEFAULT 0 CHECK (expires_at_deadline IN (0,1)),
                    end_on_acquisition_id TEXT REFERENCES entities(id),
                    CHECK ((due_day IS NULL) = (due_minute IS NULL)),
                    CHECK (expires_at_deadline = 0 OR due_day IS NOT NULL)
                );
                CREATE INDEX IF NOT EXISTS fact_rules_deadline ON fact_rules(due_day, due_minute);

                CREATE TABLE IF NOT EXISTS fact_changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                    action TEXT NOT NULL CHECK (
                        action IN ('establish', 'reveal', 'dispute', 'confirm', 'end')
                    ),
                    source_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    previous_visibility TEXT,
                    new_visibility TEXT,
                    previous_status TEXT,
                    new_status TEXT,
                    related_fact_id TEXT REFERENCES facts(id),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS hooks (
                    id TEXT PRIMARY KEY CHECK (
                        length(id) = 37 AND substr(id, 1, 5) = 'hook:'
                        AND substr(id, 6) NOT GLOB '*[^0-9a-f]*'
                    ),
                    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
                    summary TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open' CHECK (
                        status IN ('open', 'dormant', 'resolved', 'abandoned')
                    ),
                    anchor_entity_id TEXT REFERENCES entities(id),
                    priority INTEGER NOT NULL DEFAULT 0,
                    opened_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    last_reinforced_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    closed_turn_id INTEGER REFERENCES turns(id),
                    CHECK (last_reinforced_turn_id >= opened_turn_id)
                );

                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY CHECK (
                        length(id) = 38 AND substr(id, 1, 6) = 'event:'
                        AND substr(id, 7) NOT GLOB '*[^0-9a-f]*'
                    ),
                    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
                    summary TEXT NOT NULL CHECK (length(trim(summary)) > 0),
                    first_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    last_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    created_at TEXT NOT NULL,
                    CHECK (last_turn_id >= first_turn_id)
                );

                CREATE TABLE IF NOT EXISTS event_sources (
                    event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                    turn_id INTEGER NOT NULL REFERENCES turns(id),
                    evidence TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (event_id, turn_id)
                );

                CREATE TABLE IF NOT EXISTS event_entities (
                    event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                    entity_id TEXT NOT NULL REFERENCES entities(id),
                    role TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (event_id, entity_id)
                );

                CREATE TABLE IF NOT EXISTS arcs (
                    id TEXT PRIMARY KEY CHECK (
                        length(id) = 36 AND substr(id, 1, 4) = 'arc:'
                        AND substr(id, 5) NOT GLOB '*[^0-9a-f]*'
                    ),
                    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
                    summary TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open' CHECK (
                        status IN ('open', 'closed')
                    ),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS arc_events (
                    arc_id TEXT NOT NULL REFERENCES arcs(id) ON DELETE CASCADE,
                    event_id TEXT NOT NULL REFERENCES events(id),
                    position INTEGER NOT NULL CHECK (position >= 0),
                    PRIMARY KEY (arc_id, event_id),
                    UNIQUE (arc_id, position)
                );

                CREATE TABLE IF NOT EXISTS background_jobs (
                    id TEXT PRIMARY KEY CHECK (
                        length(id) = 36 AND substr(id, 1, 4) = 'job:'
                        AND substr(id, 5) NOT GLOB '*[^0-9a-f]*'
                    ),
                    job_kind TEXT NOT NULL CHECK (length(trim(job_kind)) > 0),
                    status TEXT NOT NULL DEFAULT 'queued' CHECK (
                        status IN ('queued', 'running', 'accepted', 'failed')
                    ),
                    dedupe_key TEXT NOT NULL UNIQUE,
                    source_revision INTEGER NOT NULL,
                    first_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    last_turn_id INTEGER NOT NULL REFERENCES turns(id),
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT,
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    CHECK (last_turn_id >= first_turn_id)
                );

                CREATE TABLE IF NOT EXISTS background_job_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES background_jobs(id)
                        ON DELETE CASCADE,
                    attempt INTEGER NOT NULL CHECK (attempt >= 1),
                    outcome TEXT NOT NULL CHECK (
                        outcome IN (
                            'accepted', 'validation_rejected',
                            'worker_error', 'fallback'
                        )
                    ),
                    error TEXT NOT NULL DEFAULT '',
                    output_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS entity_name_lookup_idx
                    ON entities(lower(trim(name)));
                CREATE INDEX IF NOT EXISTS entity_alias_lookup_idx
                    ON entity_aliases(normalized_alias);
                CREATE INDEX IF NOT EXISTS entity_parent_idx
                    ON entities(parent_id);
                CREATE INDEX IF NOT EXISTS relation_subject_idx
                    ON entity_relations(subject_id, status);
                CREATE INDEX IF NOT EXISTS relation_object_idx
                    ON entity_relations(object_id, status);
                CREATE INDEX IF NOT EXISTS fact_subject_idx
                    ON facts(subject_id, status, visibility);
                CREATE INDEX IF NOT EXISTS fact_changes_fact_idx
                    ON fact_changes(fact_id, source_turn_id);
                CREATE INDEX IF NOT EXISTS hook_anchor_idx
                    ON hooks(anchor_entity_id, status);
                CREATE INDEX IF NOT EXISTS event_turn_range_idx
                    ON events(first_turn_id, last_turn_id);
                CREATE INDEX IF NOT EXISTS job_status_idx
                    ON background_jobs(status, created_at);
                CREATE INDEX IF NOT EXISTS job_attempt_idx
                    ON background_job_attempts(job_id, attempt, id);

                CREATE VIRTUAL TABLE IF NOT EXISTS facts_search USING fts5(
                    record_id UNINDEXED, text, tokenize = 'unicode61'
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS events_search USING fts5(
                    record_id UNINDEXED, title, summary, tokenize = 'unicode61'
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS arcs_search USING fts5(
                    record_id UNINDEXED, title, summary, tokenize = 'unicode61'
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS turns_search USING fts5(
                    record_id UNINDEXED, body, tokenize = 'unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS facts_search_insert
                AFTER INSERT ON facts BEGIN
                    INSERT INTO facts_search(record_id, text) VALUES (new.id, new.text);
                END;
                CREATE TRIGGER IF NOT EXISTS facts_search_update
                AFTER UPDATE OF text ON facts BEGIN
                    DELETE FROM facts_search WHERE record_id = old.id;
                    INSERT INTO facts_search(record_id, text) VALUES (new.id, new.text);
                END;
                CREATE TRIGGER IF NOT EXISTS facts_search_delete
                AFTER DELETE ON facts BEGIN
                    DELETE FROM facts_search WHERE record_id = old.id;
                END;

                CREATE TRIGGER IF NOT EXISTS events_search_insert
                AFTER INSERT ON events BEGIN
                    INSERT INTO events_search(record_id, title, summary)
                    VALUES (new.id, new.title, new.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS events_search_update
                AFTER UPDATE OF title, summary ON events BEGIN
                    DELETE FROM events_search WHERE record_id = old.id;
                    INSERT INTO events_search(record_id, title, summary)
                    VALUES (new.id, new.title, new.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS events_search_delete
                AFTER DELETE ON events BEGIN
                    DELETE FROM events_search WHERE record_id = old.id;
                END;

                CREATE TRIGGER IF NOT EXISTS arcs_search_insert
                AFTER INSERT ON arcs BEGIN
                    INSERT INTO arcs_search(record_id, title, summary)
                    VALUES (new.id, new.title, new.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS arcs_search_update
                AFTER UPDATE OF title, summary ON arcs BEGIN
                    DELETE FROM arcs_search WHERE record_id = old.id;
                    INSERT INTO arcs_search(record_id, title, summary)
                    VALUES (new.id, new.title, new.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS arcs_search_delete
                AFTER DELETE ON arcs BEGIN
                    DELETE FROM arcs_search WHERE record_id = old.id;
                END;

                CREATE TRIGGER IF NOT EXISTS turns_search_insert
                AFTER INSERT ON turns BEGIN
                    INSERT INTO turns_search(record_id, body) VALUES (
                        new.id,
                        new.player_input || ' ' || new.narrative || ' '
                        || coalesce(new.aftermath, '') || ' '
                        || coalesce(new.state_changes_json, '') || ' '
                        || coalesce(new.accepted_changes_json, '')
                    );
                END;
                CREATE TRIGGER IF NOT EXISTS turns_search_delete
                AFTER DELETE ON turns BEGIN
                    DELETE FROM turns_search WHERE record_id = old.id;
                END;
                """
            )
            db.executescript(schema + f"PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;")
            initialize_encounters(db)
            consequences.initialize(db)
            if "recap" not in {row["name"] for row in db.execute("PRAGMA table_info(turns)")}:
                db.execute("ALTER TABLE turns ADD COLUMN recap TEXT NOT NULL DEFAULT ''")
            # Existing rows predate the search triggers. Populate only missing IDs so
            # opening a campaign stays idempotent and does not duplicate results. The IDs are
            # read once: a search table has no index on them, so asking per row takes seconds.
            db.executescript(
                """
                INSERT INTO facts_search(record_id, text)
                SELECT f.id, f.text FROM facts f
                WHERE f.id NOT IN (SELECT record_id FROM facts_search);
                INSERT INTO events_search(record_id, title, summary)
                SELECT e.id, e.title, e.summary FROM events e
                WHERE e.id NOT IN (SELECT record_id FROM events_search);
                INSERT INTO arcs_search(record_id, title, summary)
                SELECT a.id, a.title, a.summary FROM arcs a
                WHERE a.id NOT IN (SELECT record_id FROM arcs_search);
                INSERT INTO turns_search(record_id, body)
                SELECT t.id,
                       t.player_input || ' ' || t.narrative || ' '
                       || coalesce(t.aftermath, '') || ' '
                       || coalesce(t.state_changes_json, '') || ' '
                       || coalesce(t.accepted_changes_json, '')
                FROM turns t
                WHERE t.id NOT IN (SELECT CAST(record_id AS INTEGER) FROM turns_search);
                """
            )

    @staticmethod
    def _upsert_state(db: sqlite3.Connection, state_data: dict, player_name: str,
                      current_turn: int, now: str) -> None:
        payload = json.dumps(state_data, ensure_ascii=False, separators=(",", ":"))
        db.execute(
            """
            INSERT INTO campaign (
                id, schema_version, state_json, player_name, current_turn,
                created_at, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                schema_version = excluded.schema_version,
                state_json = excluded.state_json,
                player_name = excluded.player_name,
                current_turn = excluded.current_turn,
                updated_at = excluded.updated_at
            """,
            (SCHEMA_VERSION, payload, player_name, current_turn, now, now),
        )

    def deadline_context(self, day: int, time_of_day: float) -> str:
        with self._connect() as db:
            rows = db.execute("""SELECT f.id,f.text,f.visibility,f.status,r.*,e.name FROM fact_rules r
                JOIN facts f ON f.id=r.fact_id JOIN entities e ON e.id=f.subject_id
                WHERE f.status IN ('active','disputed') AND r.due_day IS NOT NULL
                ORDER BY r.due_day,r.due_minute""").fetchall()
        lines = []
        for row in rows:
            current = (day, int(time_of_day * 60 + 1e-6))
            due = (row["due_day"], row["due_minute"])
            state = "OVERDUE" if current > due else "due now" if current == due else "pending"
            if row["status"] == "disputed":
                state = "DISPUTED; do not assume this commitment is established"
            lines.append(f"- {row['id']} [{row['visibility']}, {state}] {row['name']}: {row['text']} "
                         f"Due day {row['due_day']} at {row['due_minute']//60:02}:{row['due_minute']%60:02}.")
        return ("DEADLINES: overdue does not mean fulfilled. Do not invent completion.\n" + "\n".join(lines)) if lines else ""

    def save_state(self, state_data: dict, player_name: str, current_turn: int) -> None:
        now = _utc_now()
        with self._write_lock, self._connect() as db:
            self._upsert_state(db, state_data, player_name, current_turn, now)

    def load_state(self) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT schema_version, state_json FROM campaign WHERE id = 1"
            ).fetchone()
        if row is None or row["schema_version"] != SCHEMA_VERSION:
            return None
        return json.loads(row["state_json"])

    def metadata(self) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                """SELECT player_name, current_turn, created_at, updated_at
                   FROM campaign WHERE id = 1"""
            ).fetchone()
        return dict(row) if row else None

    def copy_to(self, destination: str | Path) -> None:
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock, self._connect() as source:
            with sqlite3.connect(target) as copy:
                source.backup(copy)

    def markdown_export(self) -> str:
        """Render a readable audit copy. SQLite remains authoritative."""
        with self._connect() as db:
            campaign = db.execute(
                """SELECT player_name, current_turn, created_at, updated_at
                   FROM campaign WHERE id = 1"""
            ).fetchone()
            entities = db.execute(
                """SELECT id, kind, name, parent_id, retired_turn_id
                   FROM entities ORDER BY kind, name, id"""
            ).fetchall()
            aliases = db.execute(
                "SELECT entity_id, alias FROM entity_aliases ORDER BY alias"
            ).fetchall()
            facts = db.execute(
                """SELECT id, subject_id, text, visibility, status, source_turn_id
                   FROM facts ORDER BY source_turn_id, id"""
            ).fetchall()
            fact_changes = db.execute(
                """SELECT fact_id, action, source_turn_id, related_fact_id
                   FROM fact_changes ORDER BY source_turn_id, id"""
            ).fetchall()
            relations = db.execute(
                """SELECT subject_id, relation, object_id, status, note,
                          source_turn_id, ended_turn_id
                   FROM entity_relations ORDER BY source_turn_id, id"""
            ).fetchall()
            hooks = db.execute(
                """SELECT id, title, summary, status, anchor_entity_id, priority,
                          opened_turn_id, closed_turn_id
                   FROM hooks ORDER BY opened_turn_id, id"""
            ).fetchall()
            arcs = db.execute(
                """SELECT id, title, summary, status FROM arcs
                   ORDER BY created_at, id"""
            ).fetchall()
            arc_events = db.execute(
                """SELECT ae.arc_id, ae.position, e.id, e.title, e.summary,
                          first.turn_number AS first_turn,
                          last.turn_number AS last_turn
                   FROM arc_events ae JOIN events e ON e.id = ae.event_id
                   JOIN turns first ON first.id = e.first_turn_id
                   JOIN turns last ON last.id = e.last_turn_id
                   ORDER BY ae.arc_id, ae.position"""
            ).fetchall()
            standalone_events = db.execute(
                """SELECT e.id, e.title, e.summary,
                          first.turn_number AS first_turn,
                          last.turn_number AS last_turn
                   FROM events e
                   JOIN turns first ON first.id = e.first_turn_id
                   JOIN turns last ON last.id = e.last_turn_id
                   WHERE NOT EXISTS (
                       SELECT 1 FROM arc_events ae WHERE ae.event_id = e.id
                   ) ORDER BY e.first_turn_id, e.id"""
            ).fetchall()
            event_sources = db.execute(
                """SELECT event_id, turn_id, evidence FROM event_sources
                   ORDER BY event_id, turn_id"""
            ).fetchall()
            turns = db.execute(
                "SELECT * FROM turns ORDER BY turn_number"
            ).fetchall()

        names = {row["id"]: row["name"] for row in entities}
        aliases_by_entity: dict[str, list[str]] = {}
        for row in aliases:
            aliases_by_entity.setdefault(row["entity_id"], []).append(row["alias"])
        sources_by_event: dict[str, list[sqlite3.Row]] = {}
        for row in event_sources:
            sources_by_event.setdefault(row["event_id"], []).append(row)
        events_by_arc: dict[str, list[sqlite3.Row]] = {}
        for row in arc_events:
            events_by_arc.setdefault(row["arc_id"], []).append(row)
        changes_by_fact: dict[str, list[sqlite3.Row]] = {}
        for row in fact_changes:
            changes_by_fact.setdefault(row["fact_id"], []).append(row)

        title = campaign["player_name"] if campaign else self.path.stem
        lines = [f"# Campaign export: {title}", ""]
        if campaign:
            lines.extend([
                f"- Current turn: {campaign['current_turn']}",
                f"- Created: {campaign['created_at']}",
                f"- Updated: {campaign['updated_at']}",
                "",
            ])
        lines.extend([
            "> Read-only export. The SQLite campaign database is the source of truth.",
            "",
            "## Story arcs",
            "",
        ])
        if not arcs:
            lines.extend(["None.", ""])
        for arc in arcs:
            lines.extend([
                f"### {arc['title']} [{arc['id']}]",
                "",
                f"Status: {arc['status']}",
                "",
                arc["summary"] or "No summary.",
                "",
            ])
            for event in events_by_arc.get(arc["id"], []):
                lines.append(
                    f"- {event['position'] + 1}. {event['title']} [{event['id']}] "
                    f"(turns {event['first_turn']}-{event['last_turn']}): "
                    f"{event['summary']}"
                )
                source_ids = [
                    str(source["turn_id"])
                    for source in sources_by_event.get(event["id"], [])
                ]
                if source_ids:
                    lines.append("  Source turn IDs: " + ", ".join(source_ids))
            lines.append("")
        lines.extend(["## Standalone events", ""])
        if not standalone_events:
            lines.extend(["None.", ""])
        for event in standalone_events:
            lines.extend([
                f"### {event['title']} [{event['id']}]",
                "",
                f"Turns {event['first_turn']}-{event['last_turn']}. "
                f"{event['summary']}",
                "",
            ])
            for source in sources_by_event.get(event["id"], []):
                lines.append(
                    f"- Source turn ID {source['turn_id']}: {source['evidence']}"
                )
            lines.append("")
        lines.extend(["## World records", ""])
        if not entities:
            lines.extend(["None.", ""])
        for entity in entities:
            details = [entity["kind"], entity["id"]]
            if entity["parent_id"]:
                details.append(f"inside {names.get(entity['parent_id'], entity['parent_id'])}")
            if entity["retired_turn_id"]:
                details.append(f"retired at turn ID {entity['retired_turn_id']}")
            lines.append(f"### {entity['name']} [{'; '.join(details)}]")
            entity_aliases = aliases_by_entity.get(entity["id"], [])
            if entity_aliases:
                lines.append("Aliases: " + ", ".join(entity_aliases))
            entity_facts = [row for row in facts if row["subject_id"] == entity["id"]]
            for fact in entity_facts:
                lines.append(
                    f"- Fact [{fact['visibility']}, {fact['status']}, {fact['id']}]: "
                    f"{fact['text']} (source turn ID {fact['source_turn_id']})"
                )
                for change in changes_by_fact.get(fact["id"], []):
                    related = (
                        f", related fact {change['related_fact_id']}"
                        if change["related_fact_id"] else ""
                    )
                    lines.append(
                        f"  - {change['action']} at source turn ID "
                        f"{change['source_turn_id']}{related}"
                    )
            lines.append("")
        lines.extend(["## Relationships", ""])
        if not relations:
            lines.extend(["None.", ""])
        for relation in relations:
            note = f"; {relation['note']}" if relation["note"] else ""
            lines.append(
                f"- {names.get(relation['subject_id'], relation['subject_id'])} "
                f"{relation['relation']} "
                f"{names.get(relation['object_id'], relation['object_id'])} "
                f"[{relation['status']}; source turn ID {relation['source_turn_id']}{note}]"
            )
        lines.extend(["", "## Open and closed threads", ""])
        if not hooks:
            lines.extend(["None.", ""])
        for hook in hooks:
            anchor = names.get(hook["anchor_entity_id"], hook["anchor_entity_id"])
            anchor_text = f"; anchor {anchor}" if anchor else ""
            lines.append(
                f"- {hook['title']} [{hook['id']}; {hook['status']}; "
                f"priority {hook['priority']}{anchor_text}]: {hook['summary']}"
            )
        lines.extend(["", "## Exact turn history", ""])
        if not turns:
            lines.extend(["None.", ""])
        for row in turns:
            lines.extend([self._row_to_turn(row).prompt_text(), ""])
        return "\n".join(lines).rstrip() + "\n"

    def export_markdown(self, destination: str | Path) -> Path:
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.markdown_export(), encoding="utf-8")
        return target

    def prepare_narrator_memory(
        self, proposals: NarratorMemoryProposals
    ) -> PreparedNarratorMemory:
        """Resolve temporary references without writing anything.

        The game thread calls this before it mutates live engine state. A rejected
        proposal therefore cannot leave half a turn in memory or in the live world.
        """
        if not (
            proposals.new_entities or proposals.aliases or proposals.facts or proposals.hooks
            or proposals.relations
        ):
            return PreparedNarratorMemory()

        with self._connect() as db:
            entity_rows = db.execute(
                "SELECT id, kind, name FROM entities WHERE retired_turn_id IS NULL"
            ).fetchall()
            alias_rows = db.execute(
                "SELECT entity_id, normalized_alias FROM entity_aliases"
            ).fetchall()
            fact_rows = db.execute(
                """SELECT id, subject_id, text, visibility, status FROM facts
                   WHERE status IN ('active', 'disputed')"""
            ).fetchall()
            hook_rows = db.execute(
                "SELECT id, status, title, anchor_entity_id FROM hooks"
            ).fetchall()
            relation_rows = db.execute(
                """SELECT id, subject_id, relation, object_id, status
                   FROM entity_relations
                   WHERE status IN ('active', 'disputed')"""
            ).fetchall()

        entity_kind = {row["id"]: row["kind"] for row in entity_rows}
        entity_name = {row["id"]: normalize_alias(row["name"]) for row in entity_rows}
        aliases: dict[str, set[str]] = {}
        for row in entity_rows:
            aliases.setdefault(normalize_alias(row["name"]), set()).add(row["id"])
        for row in alias_rows:
            aliases.setdefault(row["normalized_alias"], set()).add(row["entity_id"])

        temp_to_stable: dict[str, str] = {}
        pending_entities: list[tuple[EntityProposal, str, tuple[str, ...]]] = []
        prepared_aliases: dict[tuple[str, str], str] = {}
        batch_aliases: dict[str, str] = {}

        for proposal in proposals.new_entities:
            if proposal.temporary_id in temp_to_stable:
                raise MemoryValidationError(
                    f"duplicate temporary entity ID: {proposal.temporary_id}"
                )
            display_aliases_list = []
            normalized = set()
            for value in (proposal.name, *proposal.aliases):
                display = value.strip()
                key = normalize_alias(display)
                if display and key not in normalized:
                    display_aliases_list.append(display)
                    normalized.add(key)
            display_aliases = tuple(display_aliases_list)
            for alias in normalized:
                owner = batch_aliases.get(alias)
                if owner is not None:
                    raise MemoryValidationError(
                        f"two proposed entities share alias {alias!r}: "
                        f"{owner} and {proposal.temporary_id}"
                    )

            candidates = {
                entity_id
                for alias in normalized
                for entity_id in aliases.get(alias, set())
            }
            # Another kind's nickname is not this thing's identity.
            candidates = {
                entity_id for entity_id in candidates
                if entity_kind.get(entity_id) == proposal.kind
                or entity_name.get(entity_id) in normalized
            }
            if len(candidates) > 1:
                raise MemoryValidationError(
                    f"entity aliases are ambiguous for {proposal.temporary_id}"
                )
            if candidates:
                stable_id = next(iter(candidates))
                if entity_kind[stable_id] != proposal.kind:
                    raise MemoryValidationError(
                        f"alias for {proposal.temporary_id} belongs to a different kind"
                    )
                for display in display_aliases:
                    prepared_aliases[(stable_id, normalize_alias(display))] = display
            else:
                stable_id = new_stable_id(proposal.kind)
                entity_kind[stable_id] = proposal.kind
                pending_entities.append((proposal, stable_id, display_aliases))

            temp_to_stable[proposal.temporary_id] = stable_id
            for alias in normalized:
                batch_aliases[alias] = proposal.temporary_id
                aliases.setdefault(alias, set()).add(stable_id)

        def resolve_entity(reference: str | None, label: str) -> str | None:
            if reference is None:
                return None
            stable_id = temp_to_stable.get(reference, reference)
            if stable_id_kind(stable_id) not in {
                "location", "person", "creature", "item", "faction",
            } or stable_id not in entity_kind:
                raise MemoryValidationError(f"unknown {label}: {reference}")
            return stable_id

        prepared_entities = []
        for proposal in proposals.aliases:
            entity_id = resolve_entity(proposal.entity_ref, "alias entity")
            for value in proposal.aliases:
                display = value.strip()
                key = normalize_alias(display)
                if not key:
                    raise MemoryValidationError("an alias cannot be blank")
                owners = aliases.get(key, set()) - {entity_id}
                if any(entity_kind.get(owner) == entity_kind[entity_id] for owner in owners):
                    raise MemoryValidationError(f"alias already belongs to another entity: {display}")
                if owners:
                    continue
                aliases.setdefault(key, set()).add(entity_id)
                prepared_aliases[(entity_id, key)] = display
        for proposal, stable_id, display_aliases in pending_entities:
            parent_id = resolve_entity(proposal.parent_ref, "parent entity")
            if parent_id is not None:
                if proposal.kind != "location" or entity_kind[parent_id] != "location":
                    raise MemoryValidationError(
                        "only a location can have a location parent"
                    )
                if parent_id == stable_id:
                    raise MemoryValidationError("an entity cannot be its own parent")
            prepared_entities.append(PreparedEntity(
                id=stable_id,
                kind=proposal.kind,
                name=proposal.name.strip(),
                aliases=display_aliases,
                parent_id=parent_id,
            ))

        facts_by_id = {row["id"]: row for row in fact_rows}
        fact_ids_by_key = {
            (row["subject_id"], normalize_alias(row["text"])): row["id"]
            for row in fact_rows
        }
        prepared_facts: list[PreparedFact] = []
        touched_facts: set[str] = set()
        for proposal in proposals.facts:
            if proposal.action == "establish":
                subject_id = resolve_entity(proposal.subject_ref, "fact subject")
                key = (subject_id, normalize_alias(proposal.text))
                if key in fact_ids_by_key:
                    continue
                fact_id = new_stable_id("fact")
                fact_ids_by_key[key] = fact_id
                due = ((proposal.due_day, int(proposal.due_time[:2]) * 60 + int(proposal.due_time[3:]))
                       if proposal.due_day is not None else None)
                prepared_facts.append(PreparedFact(
                    id=fact_id,
                    subject_id=subject_id,
                    text=proposal.text.strip(),
                    visibility=proposal.visibility,
                    due_day=proposal.due_day,
                    due_time=proposal.due_time,
                    consequences=consequences.prepare(
                        proposal.consequences, fact_id, due, resolve_entity, entity_kind),
                ))
                continue

            fact_id = proposal.fact_ref or ""
            current = facts_by_id.get(fact_id)
            if current is None:
                raise MemoryValidationError(f"unknown active fact: {fact_id}")
            if fact_id in touched_facts:
                raise MemoryValidationError(f"fact changed twice in one turn: {fact_id}")
            if proposal.action == "confirm" and current["status"] != "disputed":
                raise MemoryValidationError(f"fact is not disputed: {fact_id}")
            touched_facts.add(fact_id)
            competing_id = None
            if proposal.action == "dispute" and proposal.text.strip():
                key = (current["subject_id"], normalize_alias(proposal.text))
                competing_id = fact_ids_by_key.get(key)
                if competing_id == fact_id:
                    competing_id = None
                elif competing_id is not None:
                    if competing_id in touched_facts:
                        raise MemoryValidationError(
                            f"fact changed twice in one turn: {competing_id}"
                        )
                    touched_facts.add(competing_id)
                else:
                    competing_id = new_stable_id("fact")
                    fact_ids_by_key[key] = competing_id
            prepared_facts.append(PreparedFact(
                id=fact_id,
                subject_id=current["subject_id"],
                text=(proposal.text.strip() if proposal.action == "dispute"
                      else current["text"]),
                visibility=("known" if proposal.action == "reveal"
                            else proposal.visibility),
                action=proposal.action,
                competing_id=competing_id,
                consequences=tuple(consequences.PreparedRule(
                    rule.when, None, None, (), "rules belong to a newly established fact")
                    for rule in proposal.consequences),
            ))

        hooks = {row["id"]: row["status"] for row in hook_rows}
        open_hooks = {
            (row["anchor_entity_id"], _hook_title(row["title"])): row["id"]
            for row in hook_rows if row["status"] in {"open", "dormant"}
        }
        touched_hooks: set[str] = set()
        prepared_hooks = []
        for proposal in proposals.hooks:
            anchor_id = resolve_entity(proposal.anchor_ref, "hook anchor")
            action = proposal.action
            if proposal.action == "open":
                key = (anchor_id, _hook_title(proposal.title))
                hook_id = open_hooks.get(key)
                if hook_id is None:
                    hook_id = new_stable_id("hook")
                    open_hooks[key] = hook_id
                else:
                    action = "reinforce"
            else:
                hook_id = proposal.hook_ref or ""
                if hook_id not in hooks:
                    raise MemoryValidationError(f"unknown hook: {hook_id}")
                if hooks[hook_id] in {"resolved", "abandoned"}:
                    raise MemoryValidationError(f"hook is already closed: {hook_id}")
            if hook_id in touched_hooks:
                raise MemoryValidationError(f"hook changed twice in one turn: {hook_id}")
            touched_hooks.add(hook_id)
            prepared_hooks.append(PreparedHook(
                action=action,
                id=hook_id,
                title=proposal.title.strip(),
                summary=proposal.summary.strip(),
                anchor_id=anchor_id,
                priority=proposal.priority,
            ))

        relations: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
        for row in relation_rows:
            key = (
                row["subject_id"], normalize_alias(row["relation"]), row["object_id"]
            )
            relations.setdefault(key, []).append(row)
        touched_relations: set[tuple[str, str, str]] = set()
        prepared_relations = []
        for proposal in proposals.relations:
            subject_id = resolve_entity(proposal.subject_ref, "relationship subject")
            object_id = resolve_entity(proposal.object_ref, "relationship object")
            if subject_id == object_id:
                raise MemoryValidationError("a relationship cannot point to itself")
            relation = normalize_alias(proposal.relation)
            key = (subject_id, relation, object_id)
            if key in touched_relations:
                raise MemoryValidationError(
                    "a relationship changed twice in one turn"
                )
            touched_relations.add(key)
            matches = relations.get(key, [])
            if len(matches) > 1:
                raise MemoryValidationError("relationship records are ambiguous")
            current = matches[0] if matches else None
            if proposal.action == "establish":
                if current is not None and current["status"] == "active":
                    continue
                record_id = current["id"] if current is not None else None
            else:
                if current is None:
                    raise MemoryValidationError(
                        f"unknown active relationship: {proposal.relation}"
                    )
                record_id = current["id"]
            prepared_relations.append(PreparedRelation(
                action=proposal.action,
                record_id=record_id,
                subject_id=subject_id,
                relation=relation,
                object_id=object_id,
                note=proposal.note.strip(),
            ))

        return PreparedNarratorMemory(
            entities=tuple(prepared_entities),
            aliases=tuple((entity_id, display) for (entity_id, _), display in prepared_aliases.items()),
            facts=tuple(prepared_facts),
            hooks=tuple(prepared_hooks),
            relations=tuple(prepared_relations),
        )

    def append_turn(
        self,
        turn_number: int,
        player_input: str,
        narrative: str,
        state_changes: dict,
        accepted_changes: dict | None = None,
        combat: dict | None = None,
        aftermath: str = "",
    ) -> int:
        with self._write_lock, self._connect() as db:
            cursor = db.execute(
                """
                INSERT INTO turns (
                    turn_number, player_input, narrative, state_changes_json,
                    accepted_changes_json, combat_json, aftermath, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn_number,
                    player_input,
                    narrative,
                    json.dumps(state_changes, ensure_ascii=False),
                    json.dumps(accepted_changes or {}, ensure_ascii=False),
                    json.dumps(combat, ensure_ascii=False) if combat else None,
                    aftermath,
                    _utc_now(),
                ),
            )
            return int(cursor.lastrowid)

    def commit_completed_turn(
        self,
        *,
        state_data: dict,
        player_name: str,
        current_turn: int,
        player_input: str,
        narrative: str,
        state_changes: dict,
        accepted_changes: dict,
        combat: dict | None = None,
        aftermath: str = "",
        narrator_memory: PreparedNarratorMemory | None = None,
        recap: str = "",
    ) -> int:
        """Commit the source turn, state snapshot, and memory as one update."""
        now = _utc_now()
        with self._write_lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                """
                INSERT INTO turns (
                    turn_number, player_input, narrative, state_changes_json,
                    accepted_changes_json, combat_json, aftermath, created_at, recap
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    current_turn,
                    player_input,
                    narrative,
                    json.dumps(state_changes, ensure_ascii=False),
                    json.dumps(accepted_changes, ensure_ascii=False),
                    json.dumps(combat, ensure_ascii=False) if combat else None,
                    aftermath,
                    now,
                    " ".join(recap.split()),
                ),
            )
            turn_id = int(cursor.lastrowid)
            if narrator_memory is not None:
                self._write_narrator_memory(
                    db, narrator_memory, source_turn_id=turn_id, now=now
                )
            self._sync_npc_presence(db, state_data, turn_id)
            record_encounters(self, db, turn_id, state_data, state_changes, accepted_changes)
            consequences.commit(db, narrator_memory.facts if narrator_memory else (),
                                state_data, turn_id, now)
            self._upsert_state(db, state_data, player_name, current_turn, now)
            db.commit()
            return turn_id

    def _sync_npc_presence(self, db: sqlite3.Connection, state_data: dict,
                           source_turn_id: int) -> None:
        """Mirror accepted NPC locations in the same transaction as the turn."""
        placements = [
            npc for npc in state_data.get("npcs", {}).values()
            if npc.get("name") and normalize_alias(npc.get("location") or "") not in NO_LOCATION
        ]
        records = [
            ("person", npc["name"], (npc["id"], *npc.get("aliases", [])))
            for npc in state_data.get("npcs", {}).values() if npc.get("name")
        ] + [("location", npc["location"], ()) for npc in placements]
        identities = self.ensure_entities(
            records, connection=db, source_turn_id=source_turn_id
        )
        locations: dict[str, list[str | None]] = {}
        for npc in state_data.get("npcs", {}).values():
            subject = identities.get(("person", normalize_alias(npc.get("name", ""))))
            if subject is not None:
                locations.setdefault(subject, []).append(npc.get("location"))
            if subject is None and npc.get("aliases"):
                raise MemoryValidationError("NPC nickname has an ambiguous world identity")
            for alias in npc.get("aliases", []):
                if db.execute("""SELECT 1 FROM entity_aliases a JOIN entities e ON e.id=a.entity_id
                                 WHERE a.normalized_alias=? AND a.entity_id!=? AND e.kind='person'""",
                              (normalize_alias(alias), subject)).fetchone():
                    raise MemoryValidationError("NPC nickname already identifies another person")

        def end_presence(subject: str, keep: str | None = None) -> None:
            db.execute(
                """UPDATE entity_relations SET status = 'ended', ended_turn_id = ?
                   WHERE subject_id = ? AND relation = ?
                     AND status IN ('active', 'disputed')
                     AND (object_id IS NOT ? OR status = 'disputed')""",
                (source_turn_id, subject, PRESENCE_RELATION, keep),
            )

        for subject, values in locations.items():
            # None means no location was ever given. NPCs can share one identity,
            # so the link ends only when none of them may still be there.
            if all(value is not None and normalize_alias(value) in NO_LOCATION
                   for value in values):
                end_presence(subject)
        for npc in placements:
            subject = identities.get(("person", normalize_alias(npc["name"])))
            location = identities.get(("location", normalize_alias(npc["location"])))
            if not subject or not location:
                continue  # Do not guess when an identity is ambiguous.
            end_presence(subject, keep=location)
            db.execute(
                """INSERT INTO entity_relations
                       (subject_id, relation, object_id, source_turn_id, note)
                   SELECT ?, ?, ?, ?, 'From accepted NPC location.'
                   WHERE NOT EXISTS (
                       SELECT 1 FROM entity_relations WHERE subject_id = ?
                       AND relation = ? AND object_id = ? AND status = 'active')""",
                (subject, PRESENCE_RELATION, location, source_turn_id,
                 subject, PRESENCE_RELATION, location),
            )

    @staticmethod
    def _write_narrator_memory(
        db: sqlite3.Connection,
        memory: PreparedNarratorMemory,
        *,
        source_turn_id: int,
        now: str,
    ) -> None:
        # Insert without parents first so a child may refer to another entity created
        # in the same response, regardless of proposal order.
        for entity in memory.entities:
            db.execute(
                """
                INSERT INTO entities (
                    id, kind, name, parent_id, created_turn_id, created_at
                ) VALUES (?, ?, ?, NULL, ?, ?)
                """,
                (entity.id, entity.kind, entity.name, source_turn_id, now),
            )
        for entity in memory.entities:
            if entity.parent_id is not None:
                db.execute(
                    "UPDATE entities SET parent_id = ? WHERE id = ?",
                    (entity.parent_id, entity.id),
                )
            for alias in entity.aliases:
                db.execute(
                    """
                    INSERT INTO entity_aliases (
                        entity_id, alias, normalized_alias, source_turn_id
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (entity.id, alias, normalize_alias(alias), source_turn_id),
                )

        for entity_id, alias in memory.aliases:
            key = normalize_alias(alias)
            if db.execute(
                "SELECT 1 FROM entity_aliases WHERE normalized_alias = ? AND entity_id != ?",
                (key, entity_id),
            ).fetchone():
                raise MemoryValidationError(f"alias already belongs to another entity: {alias}")
            db.execute(
                """INSERT OR IGNORE INTO entity_aliases
                   (entity_id, alias, normalized_alias, source_turn_id) VALUES (?, ?, ?, ?)""",
                (entity_id, alias, key, source_turn_id),
            )

        def record_fact_change(
            fact_id: str,
            action: str,
            previous_visibility: str | None,
            new_visibility: str | None,
            previous_status: str | None,
            new_status: str | None,
            related_fact_id: str | None = None,
        ) -> None:
            db.execute(
                """INSERT INTO fact_changes (
                       fact_id, action, source_turn_id,
                       previous_visibility, new_visibility,
                       previous_status, new_status, related_fact_id, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    fact_id, action, source_turn_id,
                    previous_visibility, new_visibility,
                    previous_status, new_status, related_fact_id, now,
                ),
            )

        for fact in memory.facts:
            if fact.action == "establish":
                db.execute(
                    """INSERT INTO facts (
                           id, subject_id, text, visibility, status, origin,
                           source_turn_id, created_at
                       ) VALUES (?, ?, ?, ?, 'active', 'narrator', ?, ?)""",
                    (
                        fact.id, fact.subject_id, fact.text, fact.visibility,
                        source_turn_id, now,
                    ),
                )
                record_fact_change(
                    fact.id, "establish", None, fact.visibility,
                    None, "active",
                )
                if fact.due_day is not None:
                    db.execute("INSERT INTO fact_rules (fact_id, due_day, due_minute) VALUES (?, ?, ?)",
                               (fact.id, fact.due_day, int(fact.due_time[:2]) * 60 + int(fact.due_time[3:])))
                continue

            current = db.execute(
                """SELECT visibility, status FROM facts
                   WHERE id = ? AND status IN ('active', 'disputed')""",
                (fact.id,),
            ).fetchone()
            if current is None:
                raise MemoryValidationError(f"fact changed before commit: {fact.id}")
            if fact.action == "reveal":
                cursor = db.execute(
                    """UPDATE facts SET visibility = 'known'
                       WHERE id = ? AND status IN ('active', 'disputed')""",
                    (fact.id,),
                )
                if cursor.rowcount != 1:
                    raise MemoryValidationError(
                        f"fact changed before commit: {fact.id}"
                    )
                record_fact_change(
                    fact.id, "reveal", current["visibility"], "known",
                    current["status"], current["status"],
                )
            elif fact.action == "end":
                cursor = db.execute(
                    """UPDATE facts SET status = 'ended', ended_turn_id = ?
                       WHERE id = ? AND status IN ('active', 'disputed')""",
                    (source_turn_id, fact.id),
                )
                if cursor.rowcount != 1:
                    raise MemoryValidationError(
                        f"fact changed before commit: {fact.id}"
                    )
                record_fact_change(
                    fact.id, "end", current["visibility"], current["visibility"],
                    current["status"], "ended",
                )
            elif fact.action == "confirm":
                cursor = db.execute(
                    """UPDATE facts SET status = 'active'
                       WHERE id = ? AND status = 'disputed'""",
                    (fact.id,),
                )
                if cursor.rowcount != 1:
                    raise MemoryValidationError(
                        f"fact is not disputed at commit: {fact.id}"
                    )
                record_fact_change(
                    fact.id, "confirm",
                    current["visibility"], current["visibility"],
                    current["status"], "active",
                )
            elif fact.action == "dispute":
                cursor = db.execute(
                    """UPDATE facts SET status = 'disputed'
                       WHERE id = ? AND status IN ('active', 'disputed')""",
                    (fact.id,),
                )
                if cursor.rowcount != 1:
                    raise MemoryValidationError(
                        f"fact changed before commit: {fact.id}"
                    )
                if fact.competing_id is not None:
                    competing = db.execute(
                        """SELECT visibility, status FROM facts
                           WHERE id = ? AND status IN ('active', 'disputed')""",
                        (fact.competing_id,),
                    ).fetchone()
                    if competing is None:
                        db.execute(
                            """INSERT INTO facts (
                                   id, subject_id, text, visibility, status, origin,
                                   source_turn_id, created_at
                               ) VALUES (?, ?, ?, ?, 'disputed', 'narrator', ?, ?)""",
                            (
                                fact.competing_id, fact.subject_id, fact.text,
                                fact.visibility, source_turn_id, now,
                            ),
                        )
                        competing_visibility = fact.visibility
                        competing_status = None
                    else:
                        db.execute(
                            "UPDATE facts SET status = 'disputed' WHERE id = ?",
                            (fact.competing_id,),
                        )
                        competing_visibility = competing["visibility"]
                        competing_status = competing["status"]
                    record_fact_change(
                        fact.competing_id, "dispute",
                        competing_visibility, competing_visibility,
                        competing_status, "disputed", fact.id,
                    )
                record_fact_change(
                    fact.id, "dispute",
                    current["visibility"], current["visibility"],
                    current["status"], "disputed", fact.competing_id,
                )
            else:
                raise MemoryValidationError(f"unknown fact action: {fact.action}")

        for hook in memory.hooks:
            if hook.action == "open":
                db.execute(
                    """
                    INSERT INTO hooks (
                        id, title, summary, status, anchor_entity_id, priority,
                        opened_turn_id, last_reinforced_turn_id
                    ) VALUES (?, ?, ?, 'open', ?, ?, ?, ?)
                    """,
                    (
                        hook.id, hook.title, hook.summary, hook.anchor_id,
                        hook.priority or 0, source_turn_id, source_turn_id,
                    ),
                )
            elif hook.action == "reinforce":
                cursor = db.execute(
                    """
                    UPDATE hooks
                    SET summary = CASE WHEN ? = '' THEN summary ELSE ? END,
                        anchor_entity_id = COALESCE(?, anchor_entity_id),
                        priority = COALESCE(?, priority), status = 'open',
                        last_reinforced_turn_id = ?
                    WHERE id = ? AND status IN ('open', 'dormant')
                    """,
                    (
                        hook.summary, hook.summary, hook.anchor_id, hook.priority,
                        source_turn_id, hook.id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise MemoryValidationError(f"hook changed before commit: {hook.id}")
            else:
                status = "resolved" if hook.action == "resolve" else "abandoned"
                cursor = db.execute(
                    """
                    UPDATE hooks
                    SET status = ?, closed_turn_id = ?,
                        last_reinforced_turn_id = ?
                    WHERE id = ? AND status IN ('open', 'dormant')
                    """,
                    (status, source_turn_id, source_turn_id, hook.id),
                )
                if cursor.rowcount != 1:
                    raise MemoryValidationError(f"hook changed before commit: {hook.id}")

        for relation in memory.relations:
            if relation.action == "establish" and relation.record_id is None:
                db.execute(
                    """
                    INSERT INTO entity_relations (
                        subject_id, relation, object_id, status,
                        source_turn_id, note
                    ) VALUES (?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        relation.subject_id, relation.relation, relation.object_id,
                        source_turn_id, relation.note,
                    ),
                )
                continue

            if relation.action == "establish":
                status = "active"
                ended_turn_id = None
            elif relation.action == "dispute":
                status = "disputed"
                ended_turn_id = None
            else:
                status = "ended"
                ended_turn_id = source_turn_id
            cursor = db.execute(
                """
                UPDATE entity_relations
                SET status = ?, ended_turn_id = ?,
                    note = CASE WHEN ? = '' THEN note ELSE ? END
                WHERE id = ? AND status IN ('active', 'disputed')
                """,
                (
                    status, ended_turn_id, relation.note, relation.note,
                    relation.record_id,
                ),
            )
            if cursor.rowcount != 1:
                raise MemoryValidationError(
                    "relationship changed before commit"
                )

    @staticmethod
    def _row_to_turn(row: sqlite3.Row) -> TurnRecord:
        return TurnRecord(
            id=row["id"],
            turn_number=row["turn_number"],
            player_input=row["player_input"],
            narrative=row["narrative"],
            state_changes=json.loads(row["state_changes_json"]),
            accepted_changes=json.loads(row["accepted_changes_json"]),
            combat=json.loads(row["combat_json"]) if row["combat_json"] else None,
            aftermath=row["aftermath"],
        )

    def recaps(self, limit: int = 1000) -> list[tuple[int, str]]:
        """The player's journal, oldest first: one line per turn that has one."""
        with self._connect() as db:
            rows = db.execute(
                """SELECT turn_number, recap FROM turns WHERE recap <> ''
                   ORDER BY turn_number DESC LIMIT ?""", (limit,)).fetchall()
        return [(row["turn_number"], row["recap"]) for row in reversed(rows)]

    # What a turn's text needs. The rest is a full before-and-after record of every
    # change, which grows to megabytes and takes far longer to read than the story.
    _TEXT_COLUMNS = """t.id, t.turn_number, t.player_input, t.narrative, t.combat_json,
        t.aftermath, '{}' AS state_changes_json, '{}' AS accepted_changes_json"""

    def recent_turns(self, limit: int | None = None, text_only: bool = False) -> list[TurnRecord]:
        """Return prompt-visible source turns.

        Overflow remains visible while background story memory is pending. Once its
        job is accepted, those sources leave the recent prompt but remain stored and
        retrievable by ID.
        """
        limit_clause = "LIMIT ?" if limit is not None else ""
        params = (limit,) if limit is not None else ()
        with self._connect() as db:
            rows = db.execute(
                f"""
                SELECT {self._TEXT_COLUMNS if text_only else "t.*"} FROM turns t
                WHERE NOT EXISTS (
                      SELECT 1 FROM background_jobs j
                      WHERE j.job_kind = 'story_memory'
                        AND j.status = 'accepted'
                        AND t.id BETWEEN j.first_turn_id AND j.last_turn_id
                  )
                ORDER BY t.turn_number DESC
                {limit_clause}
                """,
                params,
            ).fetchall()
        return [self._row_to_turn(row) for row in reversed(rows)]

    def turns_by_id(self, turn_ids: list[int]) -> list[TurnRecord]:
        if not turn_ids:
            return []
        marks = ",".join("?" for _ in turn_ids)
        with self._connect() as db:
            rows = db.execute(
                f"SELECT * FROM turns WHERE id IN ({marks}) ORDER BY turn_number",
                turn_ids,
            ).fetchall()
        return [self._row_to_turn(row) for row in rows]


    def queue_compaction_job(self) -> str | None:
        """Persist one oldest-first work item when the full history grows too large."""
        now = _utc_now()
        with self._write_lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                f"""SELECT {self._TEXT_COLUMNS} FROM turns t
                   WHERE NOT EXISTS (
                         SELECT 1 FROM background_jobs j
                         WHERE j.job_kind = 'story_memory'
                           AND j.status = 'accepted'
                           AND t.id BETWEEN j.first_turn_id AND j.last_turn_id
                     )
                   ORDER BY t.turn_number""",
            ).fetchall()
            selected = rows[:turns_to_archive(
                [self._row_to_turn(row).prompt_text() for row in rows])]
            if not selected:
                db.commit()
                return None
            turn_ids = [int(row["id"]) for row in selected]
            revision = max(turn_ids)
            dedupe_key = (
                f"story-memory:v3:s{SCHEMA_VERSION}:"
                f"{turn_ids[0]}:{turn_ids[-1]}:{revision}"
            )
            existing = db.execute(
                """SELECT * FROM background_jobs
                   WHERE dedupe_key = ?""",
                (dedupe_key,),
            ).fetchone()
            if existing is None:
                job_id = new_stable_id("job")
                payload = {
                    "proposal_version": 3,
                    "schema_version": SCHEMA_VERSION,
                    "turn_ids": turn_ids,
                }
                db.execute(
                    """INSERT INTO background_jobs (
                           id, job_kind, status, dedupe_key, source_revision,
                           first_turn_id, last_turn_id, payload_json,
                           created_at, updated_at
                       ) VALUES (?, 'story_memory', 'queued', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        job_id, dedupe_key, revision, turn_ids[0], turn_ids[-1],
                        json.dumps(payload, separators=(",", ":")), now, now,
                    ),
                )
            else:
                job_id = existing["id"]
                if existing["status"] == "failed":
                    if int(existing["attempts"]) >= MAX_BACKGROUND_ATTEMPTS:
                        candidate = ArchiveCandidate(
                            revision=revision,
                            turns=tuple(self._row_to_turn(row) for row in db.execute(
                                f"""SELECT * FROM turns WHERE id IN (
                                    {",".join("?" for _ in turn_ids)}) ORDER BY turn_number""",
                                turn_ids)),
                            job_id=job_id,
                            schema_version=SCHEMA_VERSION,
                        )
                        self._record_job_attempt(
                            db, job_id, int(existing["attempts"]), "fallback",
                            existing["error"],
                        )
                        self._accept_fallback_in_transaction(
                            db, job_id, candidate, existing["error"]
                        )
                        db.commit()
                        return job_id
                    nonretryable = existing["error"].startswith((
                        "stale job schema", "stale source revision",
                        "stale story memory proposal",
                        "source turns changed", "invalid job payload",
                    ))
                    if nonretryable:
                        db.commit()
                        return None
                    db.execute(
                        """UPDATE background_jobs
                           SET status = 'queued', updated_at = ?
                           WHERE id = ? AND status = 'failed'""",
                        (now, job_id),
                    )
            db.commit()
            return job_id

    def recover_interrupted_jobs(self) -> int:
        """Return jobs left running by a stopped process to the durable queue."""
        with self._write_lock, self._connect() as db:
            cursor = db.execute(
                """UPDATE background_jobs
                   SET status = 'queued', error = 'process stopped before acceptance',
                       updated_at = ?
                   WHERE status = 'running'""",
                (_utc_now(),),
            )
            return cursor.rowcount

    def requeue_retryable_jobs(self) -> int:
        """Retry model and validation failures while leaving stale work stopped."""
        stopped_prefixes = (
            "stale job schema", "stale source revision",
            "stale story memory proposal", "stale arc summary proposal",
            "source turns changed", "invalid job payload",
        )
        with self._write_lock, self._connect() as db:
            rows = db.execute(
                """SELECT id, error, attempts FROM background_jobs
                   WHERE status = 'failed'"""
            ).fetchall()
            retry_ids = [
                row["id"] for row in rows
                if int(row["attempts"]) < MAX_BACKGROUND_ATTEMPTS
                and not row["error"].startswith(stopped_prefixes)
            ]
            if not retry_ids:
                return 0
            marks = ",".join("?" for _ in retry_ids)
            cursor = db.execute(
                f"""UPDATE background_jobs
                    SET status = 'queued', updated_at = ?
                    WHERE status = 'failed' AND id IN ({marks})""",
                [_utc_now(), *retry_ids],
            )
            return cursor.rowcount

    def claim_background_job(
        self, *, include_world: bool = False,
    ) -> ArchiveCandidate | ArcRefreshCandidate | WorldReviewCandidate | None:
        """Claim the oldest queued job, regardless of its worker kind."""
        while True:
            with self._connect() as db:
                row = db.execute(
                    """SELECT job_kind FROM background_jobs
                       WHERE status = 'queued' AND (job_kind IN ('story_memory','arc_summary')
                            OR (? AND job_kind = 'world_review'))
                       ORDER BY created_at, id LIMIT 1""", (include_world,)
                ).fetchone()
            if row is None:
                return None
            if row["job_kind"] == "story_memory":
                candidate = self.claim_compaction_job()
            elif row["job_kind"] == "arc_summary":
                candidate = self.claim_arc_refresh_job()
            else:
                from game.world import claim_world_review
                candidate = claim_world_review(self)
            if candidate is not None:
                return candidate
            # A rejected queued job is now failed. Do not let it hide valid work.

    def claim_compaction_job(self) -> ArchiveCandidate | None:
        """Claim one queued job and reconstruct its immutable source candidate."""
        with self._write_lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                """SELECT * FROM background_jobs
                   WHERE job_kind = 'story_memory' AND status = 'queued'
                   ORDER BY created_at, id LIMIT 1"""
            ).fetchone()
            if job is None:
                db.commit()
                return None
            try:
                payload = json.loads(job["payload_json"])
                turn_ids = [int(value) for value in payload["turn_ids"]]
                payload_schema = int(payload["schema_version"])
                proposal_version = int(payload["proposal_version"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                self._fail_job_in_transaction(db, job["id"], "invalid job payload")
                db.commit()
                return None
            if payload_schema != SCHEMA_VERSION or proposal_version != 3:
                self._fail_job_in_transaction(db, job["id"], "stale job schema")
                db.commit()
                return None
            if (
                not turn_ids
                or len(turn_ids) > ARCHIVE_BATCH_SIZE
                or max(turn_ids) != job["source_revision"]
                or turn_ids[0] != job["first_turn_id"]
                or turn_ids[-1] != job["last_turn_id"]
            ):
                self._fail_job_in_transaction(db, job["id"], "stale source revision")
                db.commit()
                return None
            marks = ",".join("?" for _ in turn_ids)
            rows = db.execute(
                f"""SELECT * FROM turns WHERE id IN ({marks})
                    ORDER BY turn_number""",
                turn_ids,
            ).fetchall()
            if (
                len(rows) != len(turn_ids)
                or [row["id"] for row in rows] != turn_ids
                or any(db.execute(
                    """SELECT 1 FROM background_jobs
                       WHERE job_kind = 'story_memory'
                         AND status = 'accepted' AND id != ?
                         AND ? BETWEEN first_turn_id AND last_turn_id""",
                    (job["id"], row["id"]),
                ).fetchone() for row in rows)
            ):
                self._fail_job_in_transaction(db, job["id"], "source turns changed")
                db.commit()
                return None
            cursor = db.execute(
                """UPDATE background_jobs
                   SET status = 'running', attempts = attempts + 1,
                       error = '', updated_at = ?
                   WHERE id = ? AND status = 'queued'""",
                (_utc_now(), job["id"]),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return None
            db.commit()
        turns = tuple(self._row_to_turn(row) for row in rows)
        entities, hooks, arcs = self._worker_context(turns)
        return ArchiveCandidate(
            revision=job["source_revision"], turns=turns,
            job_id=job["id"], schema_version=payload_schema,
            entities=entities, hooks=hooks, arcs=arcs,
            previous_error=job["error"],
        )

    def claim_arc_refresh_job(self) -> ArcRefreshCandidate | None:
        """Claim one arc refresh and rebuild its source-complete input."""
        with self._write_lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                """SELECT * FROM background_jobs
                   WHERE job_kind = 'arc_summary' AND status = 'queued'
                   ORDER BY created_at, id LIMIT 1"""
            ).fetchone()
            if job is None:
                db.commit()
                return None
            try:
                payload = json.loads(job["payload_json"])
                arc_id = str(payload["arc_id"])
                event_ids = [str(value) for value in payload["event_ids"]]
                turn_ids = [int(value) for value in payload["turn_ids"]]
                payload_schema = int(payload["schema_version"])
                proposal_version = int(payload["proposal_version"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                self._fail_job_in_transaction(db, job["id"], "invalid job payload")
                db.commit()
                return None
            if payload_schema != SCHEMA_VERSION or proposal_version != 1:
                self._fail_job_in_transaction(db, job["id"], "stale job schema")
                db.commit()
                return None
            arc = db.execute(
                "SELECT id, title FROM arcs WHERE id = ?", (arc_id,)
            ).fetchone()
            current_events = db.execute(
                """SELECT e.id, e.title, e.summary, ae.position
                   FROM arc_events ae JOIN events e ON e.id = ae.event_id
                   WHERE ae.arc_id = ? ORDER BY ae.position""",
                (arc_id,),
            ).fetchall()
            current_event_ids = [row["id"] for row in current_events]
            source_rows = db.execute(
                """SELECT DISTINCT es.turn_id FROM event_sources es
                   JOIN arc_events ae ON ae.event_id = es.event_id
                   WHERE ae.arc_id = ? ORDER BY es.turn_id""",
                (arc_id,),
            ).fetchall()
            current_turn_ids = [int(row[0]) for row in source_rows]
            stale = (
                arc is None or not event_ids or not turn_ids
                or event_ids != current_event_ids
                or turn_ids != current_turn_ids
                or max(turn_ids) != job["source_revision"]
                or turn_ids[0] != job["first_turn_id"]
                or turn_ids[-1] != job["last_turn_id"]
            )
            if stale:
                self._record_job_attempt(
                    db, job["id"], int(job["attempts"]),
                    "validation_rejected", "stale source revision",
                )
                self._fail_job_in_transaction(
                    db, job["id"], "stale source revision"
                )
                db.commit()
                return None
            marks = ",".join("?" for _ in turn_ids)
            turn_rows = db.execute(
                f"SELECT * FROM turns WHERE id IN ({marks}) ORDER BY turn_number",
                turn_ids,
            ).fetchall()
            if len(turn_rows) != len(turn_ids):
                self._fail_job_in_transaction(
                    db, job["id"], "source turns changed"
                )
                db.commit()
                return None
            sources_by_event: dict[str, list[int]] = {event_id: [] for event_id in event_ids}
            for row in db.execute(
                """SELECT es.event_id, es.turn_id FROM event_sources es
                   JOIN arc_events ae ON ae.event_id = es.event_id
                   WHERE ae.arc_id = ? ORDER BY ae.position, es.turn_id""",
                (arc_id,),
            ):
                sources_by_event[row["event_id"]].append(int(row["turn_id"]))
            cursor = db.execute(
                """UPDATE background_jobs
                   SET status = 'running', attempts = attempts + 1,
                       error = '', updated_at = ?
                   WHERE id = ? AND status = 'queued'""",
                (_utc_now(), job["id"]),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return None
            db.commit()
        return ArcRefreshCandidate(
            revision=job["source_revision"], job_id=job["id"],
            schema_version=payload_schema, arc_id=arc_id, title=arc["title"],
            events=tuple(ArcEventContext(
                row["id"], row["title"], row["summary"], row["position"],
                tuple(sources_by_event[row["id"]]),
            ) for row in current_events),
            turns=tuple(self._row_to_turn(row) for row in turn_rows),
        )

    def _worker_context(
        self, turns: tuple[TurnRecord, ...]
    ) -> tuple[
        tuple[WorkerEntityContext, ...],
        tuple[WorkerHookContext, ...],
        tuple[WorkerArcContext, ...],
    ]:
        """Return stable records the worker may link to, never guessed IDs."""
        turn_ids = [turn.id for turn in turns]
        if not turn_ids:
            return (), (), ()
        source_text = "\n".join(_compaction_source_text(turn) for turn in turns)
        entity_ids = set(self.resolve_mentions(source_text, limit=64))
        marks = ",".join("?" for _ in turn_ids)
        with self._connect() as db:
            linked_rows = db.execute(
                f"""SELECT id FROM entities WHERE created_turn_id IN ({marks})
                    UNION SELECT subject_id FROM facts
                          WHERE source_turn_id IN ({marks})
                    UNION SELECT subject_id FROM entity_relations
                          WHERE source_turn_id IN ({marks})
                    UNION SELECT object_id FROM entity_relations
                          WHERE source_turn_id IN ({marks})
                    UNION SELECT anchor_entity_id FROM hooks
                          WHERE anchor_entity_id IS NOT NULL AND (
                              opened_turn_id IN ({marks})
                              OR last_reinforced_turn_id IN ({marks})
                          )""",
                [*turn_ids, *turn_ids, *turn_ids, *turn_ids,
                 *turn_ids, *turn_ids],
            ).fetchall()
            entity_ids.update(row[0] for row in linked_rows if row[0])
            if entity_ids:
                entity_marks = ",".join("?" for _ in entity_ids)
                entity_rows = db.execute(
                    f"""SELECT id, kind, name FROM entities
                        WHERE retired_turn_id IS NULL
                          AND id IN ({entity_marks})
                        ORDER BY name, id""",
                    list(entity_ids),
                ).fetchall()
                hook_rows = db.execute(
                    f"""SELECT id, title, summary, status, anchor_entity_id,
                               opened_turn_id, last_reinforced_turn_id
                        FROM hooks
                        WHERE status IN ('open', 'dormant') AND (
                            anchor_entity_id IN ({entity_marks})
                            OR opened_turn_id IN ({marks})
                            OR last_reinforced_turn_id IN ({marks})
                        )
                        ORDER BY priority DESC, last_reinforced_turn_id DESC""",
                    [*entity_ids, *turn_ids, *turn_ids],
                ).fetchall()
                arc_rows = db.execute(
                    f"""SELECT a.id, a.title, a.summary, a.updated_at,
                               ee.entity_id
                        FROM arcs a
                        JOIN arc_events ae ON ae.arc_id = a.id
                        JOIN event_entities ee ON ee.event_id = ae.event_id
                        WHERE a.status = 'open'
                          AND ee.entity_id IN ({entity_marks})
                        ORDER BY a.updated_at DESC, a.id, ee.entity_id""",
                    list(entity_ids),
                ).fetchall()
            else:
                entity_rows = []
                hook_rows = db.execute(
                    f"""SELECT id, title, summary, status, anchor_entity_id,
                               opened_turn_id, last_reinforced_turn_id
                        FROM hooks
                        WHERE status IN ('open', 'dormant') AND (
                            opened_turn_id IN ({marks})
                            OR last_reinforced_turn_id IN ({marks})
                        )
                        ORDER BY priority DESC, last_reinforced_turn_id DESC""",
                    [*turn_ids, *turn_ids],
                ).fetchall()
                arc_rows = []

        arcs_by_id: dict[str, dict] = {}
        for row in arc_rows:
            if row["id"] not in arcs_by_id and len(arcs_by_id) >= 12:
                continue
            arc = arcs_by_id.setdefault(row["id"], {
                "title": row["title"], "summary": row["summary"], "entities": [],
            })
            if row["entity_id"] not in arc["entities"]:
                arc["entities"].append(row["entity_id"])
        return (
            tuple(WorkerEntityContext(row["id"], row["kind"], row["name"])
                  for row in entity_rows),
            tuple(WorkerHookContext(
                row["id"], row["title"], row["summary"], row["status"],
                row["anchor_entity_id"],
                row["opened_turn_id"], row["last_reinforced_turn_id"],
            ) for row in hook_rows),
            tuple(WorkerArcContext(
                arc_id, data["title"], data["summary"], tuple(data["entities"]),
            ) for arc_id, data in arcs_by_id.items()),
        )

    @staticmethod
    def _fail_job_in_transaction(
        db: sqlite3.Connection, job_id: str, error: str
    ) -> None:
        db.execute(
            """UPDATE background_jobs
               SET status = 'failed', error = ?, updated_at = ?
               WHERE id = ? AND status IN ('queued', 'running')""",
            (error[:1000], _utc_now(), job_id),
        )

    @staticmethod
    def _record_job_attempt(
        db: sqlite3.Connection,
        job_id: str,
        attempt: int,
        outcome: str,
        error: str = "",
        output: BaseModel | None = None,
    ) -> None:
        """Keep enough detail to explain every background-worker outcome."""
        output_json = (
            json.dumps(output.model_dump(mode="json"), ensure_ascii=False)
            if output is not None else None
        )
        db.execute(
            """INSERT INTO background_job_attempts (
                   job_id, attempt, outcome, error, output_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                job_id, max(1, int(attempt)), outcome, error[:4000],
                output_json, _utc_now(),
            ),
        )

    @staticmethod
    def _accept_fallback_in_transaction(
        db: sqlite3.Connection,
        job_id: str,
        candidate: ArchiveCandidate,
        reason: str,
    ) -> bool:
        """Accept deterministic source excerpts after repeated model failures."""
        output = _fallback_story_output(candidate)
        written = CampaignStore._write_story_memory(
            db, CompactionProposal(candidate, output)
        )
        result = {
            "proposal_version": 3,
            "fallback": True,
            "fallback_reason": reason[:1000],
            **written,
            "output": output.model_dump(mode="json"),
        }
        cursor = db.execute(
            """UPDATE background_jobs
               SET status = 'accepted', result_json = ?, error = '', updated_at = ?
               WHERE id = ? AND status IN ('running', 'failed')""",
            (json.dumps(result, ensure_ascii=False), _utc_now(), job_id),
        )
        return cursor.rowcount == 1

    def fail_background_job(self, job_id: str | None, error: str) -> bool:
        if not job_id:
            return False
        with self._write_lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                "SELECT * FROM background_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if (
                job is not None
                and job["status"] == "running"
                and job["job_kind"] == "story_memory"
                and int(job["attempts"]) >= MAX_BACKGROUND_ATTEMPTS
            ):
                try:
                    payload = json.loads(job["payload_json"])
                    turn_ids = [int(value) for value in payload["turn_ids"]]
                except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                    turn_ids = []
                if turn_ids:
                    marks = ",".join("?" for _ in turn_ids)
                    rows = db.execute(
                        f"SELECT * FROM turns WHERE id IN ({marks}) ORDER BY turn_number",
                        turn_ids,
                    ).fetchall()
                    if (
                        len(rows) == len(turn_ids)
                        and [row["id"] for row in rows] == turn_ids
                    ):
                        candidate = ArchiveCandidate(
                            revision=int(job["source_revision"]),
                            turns=tuple(self._row_to_turn(row) for row in rows),
                            job_id=job_id,
                            schema_version=SCHEMA_VERSION,
                        )
                        self._record_job_attempt(
                            db, job_id, int(job["attempts"]), "fallback", error
                        )
                        accepted = self._accept_fallback_in_transaction(
                            db, job_id, candidate, error
                        )
                        db.commit()
                        return accepted
            if job is not None and job["status"] == "running":
                self._record_job_attempt(
                    db, job_id, int(job["attempts"]), "worker_error", error
                )
            cursor = db.execute(
                """UPDATE background_jobs
                   SET status = 'failed', error = ?, updated_at = ?
                   WHERE id = ? AND status = 'running'""",
                (error[:1000], _utc_now(), job_id),
            )
            db.commit()
            return cursor.rowcount == 1

    def release_background_job(self, job_id: str | None) -> bool:
        """Undo a claim that was never submitted to the worker."""
        if not job_id:
            return False
        with self._write_lock, self._connect() as db:
            cursor = db.execute(
                """UPDATE background_jobs
                   SET status = 'queued', attempts = MAX(0, attempts - 1), updated_at = ?
                   WHERE id = ? AND status = 'running'""",
                (_utc_now(), job_id),
            )
            return cursor.rowcount == 1

    def background_job(self, job_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM background_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(row) if row else None

    def background_job_attempts(self, job_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT attempt, outcome, error, output_json, created_at
                   FROM background_job_attempts
                   WHERE job_id = ? ORDER BY id""",
                (job_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def background_job_used_fallback(self, job_id: str | None) -> bool:
        if not job_id:
            return False
        job = self.background_job(job_id)
        if not job or job["status"] != "accepted" or not job["result_json"]:
            return False
        try:
            return bool(json.loads(job["result_json"]).get("fallback"))
        except (TypeError, json.JSONDecodeError):
            return False


    def apply_job_compaction(self, proposal: CompactionProposal) -> bool:
        """Validate and accept one typed story-memory job atomically."""
        job_id = proposal.candidate.job_id
        if not job_id:
            return False
        with self._write_lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                "SELECT * FROM background_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                db.rollback()
                return False
            if job["status"] == "accepted":
                db.commit()
                return True
            payload = {}
            try:
                payload = json.loads(job["payload_json"])
                payload_ids = tuple(int(value) for value in payload["turn_ids"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                payload_ids = ()
            stale = (
                job["status"] != "running"
                or int(payload.get("schema_version", -1)) != SCHEMA_VERSION
                or int(payload.get("proposal_version", -1)) != 3
                or job["source_revision"] != proposal.candidate.revision
                or payload_ids != proposal.candidate.turn_ids
                or proposal.candidate.schema_version != SCHEMA_VERSION
            )
            if stale:
                self._record_job_attempt(
                    db, job_id, int(job["attempts"]),
                    "validation_rejected", "stale story memory proposal",
                    proposal.output,
                )
                self._fail_job_in_transaction(
                    db, job_id, "stale story memory proposal"
                )
                db.commit()
                return False
            error = self._story_memory_error(db, proposal)
            if error is not None:
                full_error = f"invalid story memory proposal: {error}"
                if int(job["attempts"]) >= MAX_BACKGROUND_ATTEMPTS:
                    self._record_job_attempt(
                        db, job_id, int(job["attempts"]), "fallback",
                        full_error, proposal.output,
                    )
                    accepted = self._accept_fallback_in_transaction(
                        db, job_id, proposal.candidate, full_error
                    )
                    db.commit()
                    return accepted
                self._record_job_attempt(
                    db, job_id, int(job["attempts"]),
                    "validation_rejected", full_error, proposal.output,
                )
                self._fail_job_in_transaction(db, job_id, full_error)
                db.commit()
                return False
            try:
                written = self._write_story_memory(db, proposal)
            except (sqlite3.IntegrityError, MemoryValidationError) as exc:
                db.rollback()
                db.execute("BEGIN IMMEDIATE")
                self._record_job_attempt(
                    db, job_id, int(job["attempts"]),
                    "validation_rejected",
                    f"invalid story memory proposal: {exc}", proposal.output,
                )
                self._fail_job_in_transaction(
                    db, job_id, f"invalid story memory proposal: {exc}"
                )
                db.commit()
                return False
            result = {
                "proposal_version": 3,
                **written,
                "output": proposal.output.model_dump(mode="json"),
            }
            self._record_job_attempt(
                db, job_id, int(job["attempts"]), "accepted",
                output=proposal.output,
            )
            cursor = db.execute(
                """UPDATE background_jobs
                   SET status = 'accepted', result_json = ?, error = '', updated_at = ?
                   WHERE id = ? AND status = 'running'""",
                (json.dumps(result, ensure_ascii=False), _utc_now(), job_id),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return False
            db.commit()
            return True

    def apply_arc_summary(self, proposal: CompactionProposal) -> bool:
        """Accept an arc summary only if it covers the current linked sources."""
        candidate = proposal.candidate
        output = proposal.output
        if (
            not isinstance(candidate, ArcRefreshCandidate)
            or not isinstance(output, ArcSummaryOutput)
            or proposal.error
        ):
            return False
        with self._write_lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                "SELECT * FROM background_jobs WHERE id = ?", (candidate.job_id,)
            ).fetchone()
            if job is None:
                db.rollback()
                return False
            if job["status"] == "accepted":
                db.commit()
                return True
            try:
                payload = json.loads(job["payload_json"])
                payload_events = tuple(str(value) for value in payload["event_ids"])
                payload_turns = tuple(int(value) for value in payload["turn_ids"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                payload = {}
                payload_events = ()
                payload_turns = ()
            current_events = tuple(
                row[0] for row in db.execute(
                    """SELECT event_id FROM arc_events
                       WHERE arc_id = ? ORDER BY position""",
                    (candidate.arc_id,),
                )
            )
            current_turns = tuple(
                int(row[0]) for row in db.execute(
                    """SELECT DISTINCT es.turn_id FROM event_sources es
                       JOIN arc_events ae ON ae.event_id = es.event_id
                       WHERE ae.arc_id = ? ORDER BY es.turn_id""",
                    (candidate.arc_id,),
                )
            )
            stale = (
                job["status"] != "running"
                or job["job_kind"] != "arc_summary"
                or int(payload.get("schema_version", -1)) != SCHEMA_VERSION
                or int(payload.get("proposal_version", -1)) != 1
                or payload.get("arc_id") != candidate.arc_id
                or payload_events != candidate.event_ids
                or payload_turns != candidate.turn_ids
                or current_events != candidate.event_ids
                or current_turns != candidate.turn_ids
                or job["source_revision"] != candidate.revision
                or candidate.schema_version != SCHEMA_VERSION
            )
            if stale:
                self._record_job_attempt(
                    db, candidate.job_id, int(job["attempts"]),
                    "validation_rejected", "stale arc summary proposal",
                    proposal.output,
                )
                self._fail_job_in_transaction(
                    db, candidate.job_id, "stale arc summary proposal"
                )
                db.commit()
                return False
            event_coverage = tuple(output.covered_event_ids)
            turn_coverage = tuple(output.covered_source_turn_ids)
            invalid = (
                not output.summary.strip()
                or len(event_coverage) != len(set(event_coverage))
                or len(turn_coverage) != len(set(turn_coverage))
                or set(event_coverage) != set(candidate.event_ids)
                or set(turn_coverage) != set(candidate.turn_ids)
            )
            if invalid:
                self._record_job_attempt(
                    db, candidate.job_id, int(job["attempts"]),
                    "validation_rejected",
                    "invalid arc summary proposal: incomplete source coverage",
                    proposal.output,
                )
                self._fail_job_in_transaction(
                    db, candidate.job_id,
                    "invalid arc summary proposal: incomplete source coverage",
                )
                db.commit()
                return False
            cursor = db.execute(
                "UPDATE arcs SET summary = ?, updated_at = ? WHERE id = ?",
                (output.summary.strip(), _utc_now(), candidate.arc_id),
            )
            if cursor.rowcount != 1:
                self._record_job_attempt(
                    db, candidate.job_id, int(job["attempts"]),
                    "validation_rejected", "stale arc summary proposal",
                    proposal.output,
                )
                self._fail_job_in_transaction(
                    db, candidate.job_id, "stale arc summary proposal"
                )
                db.commit()
                return False
            result = {
                "proposal_version": 1,
                "arc_id": candidate.arc_id,
                "output": output.model_dump(mode="json"),
            }
            self._record_job_attempt(
                db, candidate.job_id, int(job["attempts"]), "accepted",
                output=output,
            )
            cursor = db.execute(
                """UPDATE background_jobs
                   SET status = 'accepted', result_json = ?, error = '', updated_at = ?
                   WHERE id = ? AND status = 'running'""",
                (
                    json.dumps(result, ensure_ascii=False), _utc_now(),
                    candidate.job_id,
                ),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return False
            db.commit()
            return True

    @staticmethod
    def _story_memory_error(
        db: sqlite3.Connection, proposal: CompactionProposal
    ) -> str | None:
        output = proposal.output
        if proposal.error or not isinstance(output, StoryMemoryOutput):
            return "worker returned no typed output"

        candidate = proposal.candidate
        candidate_ids = set(candidate.turn_ids)
        source_by_id = {
            turn.id: _compaction_source_text(turn) for turn in candidate.turns
        }
        if not candidate_ids:
            return "job has no source turns"

        marks = ",".join("?" for _ in candidate_ids)
        source_rows = db.execute(
            f"""SELECT t.id,
                       EXISTS (
                           SELECT 1 FROM background_jobs other
                           WHERE other.job_kind = 'story_memory'
                             AND other.status = 'accepted'
                             AND other.id != ?
                             AND t.id BETWEEN other.first_turn_id
                                          AND other.last_turn_id
                       ) AS covered_elsewhere
                FROM turns t
                WHERE t.id IN ({marks})""",
            [candidate.job_id, *candidate_ids],
        ).fetchall()
        if (
            len(source_rows) != len(candidate_ids)
            or any(row["covered_elsewhere"] for row in source_rows)
        ):
            return "source turns changed"

        def valid_source(source: WorkerSourceLink) -> bool:
            return source.turn_id in source_by_id

        covered_turns: set[int] = set()
        allowed_entities = {entity.id for entity in candidate.entities}
        allowed_hooks = {hook.id for hook in candidate.hooks}
        allowed_arcs = {arc.id: set(arc.entity_ids) for arc in candidate.arcs}
        event_entities: dict[str, set[str]] = {}
        event_arc_refs: dict[str, str] = {}
        event_ids: set[str] = set()

        for event in output.events:
            if event.temporary_id in event_ids:
                return "the proposal repeats a temporary event ID"
            event_ids.add(event.temporary_id)
            if not event.title.strip() or not event.summary.strip():
                return "an event has an empty title or summary"
            event_turns = [source.turn_id for source in event.sources]
            if len(event_turns) != len(set(event_turns)):
                return "an event cites the same source turn twice"
            linked_entities = [link.entity_id for link in event.entities]
            if len(linked_entities) != len(set(linked_entities)):
                return "an event links the same entity twice"
            if not set(linked_entities).issubset(allowed_entities):
                return "an event links an entity the worker was not given"
            event_entities[event.temporary_id] = set(linked_entities)
            if event.arc_ref is not None:
                event_arc_refs[event.temporary_id] = event.arc_ref
            covered_turns.update(event_turns)
        if covered_turns != candidate_ids:
            missing = sorted(candidate_ids - covered_turns)
            extra = sorted(covered_turns - candidate_ids)
            return (
                "events do not cover every source turn exactly as a set; "
                f"missing turn IDs {missing}; unexpected turn IDs {extra}"
            )

        new_arcs: dict[str, WorkerArcDraft] = {}
        for arc in output.new_arcs:
            if arc.temporary_id in new_arcs:
                return "the proposal repeats a temporary arc ID"
            if not arc.title.strip() or not arc.summary.strip():
                return "a new arc has an empty title or summary"
            new_arcs[arc.temporary_id] = arc

        referenced_new_arcs: set[str] = set()
        referenced_existing_arcs: set[str] = set()
        grouped_events: dict[str, list[str]] = {}
        for event_id, arc_ref in event_arc_refs.items():
            grouped_events.setdefault(arc_ref, []).append(event_id)
            if arc_ref in new_arcs:
                referenced_new_arcs.add(arc_ref)
                continue
            arc_entities = allowed_arcs.get(arc_ref)
            if arc_entities is None:
                return "an event uses an arc the worker was not given"
            if not event_entities[event_id] & arc_entities:
                return "an existing arc and its new event share no linked entity"
            referenced_existing_arcs.add(arc_ref)
        if referenced_new_arcs != set(new_arcs):
            return "a declared new arc has no event"
        for arc_ref in referenced_new_arcs:
            shared_entities: set[str] | None = None
            for event_id in grouped_events[arc_ref]:
                linked = event_entities[event_id]
                shared_entities = (
                    set(linked) if shared_entities is None
                    else shared_entities & linked
                )
            if not shared_entities:
                return "events in a new arc share no linked entity"

        seen_facts: set[tuple[str, str]] = set()
        for fact in output.facts:
            if not fact.text.strip():
                return "a fact has empty text"
            if fact.subject_id not in allowed_entities:
                return "a fact uses an entity the worker was not given"
            if not valid_source(fact.source):
                return "a fact has missing or inexact source evidence"
            key = (fact.subject_id, normalize_alias(fact.text))
            if key in seen_facts:
                return "the proposal repeats a fact"
            seen_facts.add(key)

        touched_hooks: set[str] = set()
        for hook in output.hooks:
            if not valid_source(hook.source):
                return "a hook has missing or inexact source evidence"
            if (
                hook.anchor_entity_id is not None
                and hook.anchor_entity_id not in allowed_entities
            ):
                return "a hook uses an entity the worker was not given"
            if hook.action != "open":
                hook_id = hook.hook_id or ""
                if hook_id not in allowed_hooks:
                    return "a hook update uses a hook the worker was not given"
                existing = next(item for item in candidate.hooks if item.id == hook_id)
                if hook.source.turn_id < existing.opened_turn_id:
                    return (f"hook {hook_id} opened at source {existing.opened_turn_id}; "
                            f"cannot update it from earlier source {hook.source.turn_id}")
                if hook_id in touched_hooks:
                    return "the proposal changes one hook twice"
                touched_hooks.add(hook_id)

        referenced_entities = set(allowed_entities)
        if referenced_entities:
            entity_marks = ",".join("?" for _ in referenced_entities)
            current_entities = {
                row[0] for row in db.execute(
                    f"""SELECT id FROM entities
                        WHERE retired_turn_id IS NULL
                          AND id IN ({entity_marks})""",
                    list(referenced_entities),
                )
            }
            if current_entities != referenced_entities:
                return "an entity changed before acceptance"
        if allowed_hooks:
            hook_marks = ",".join("?" for _ in allowed_hooks)
            current_hooks = {
                row[0] for row in db.execute(
                    f"""SELECT id FROM hooks
                        WHERE status IN ('open', 'dormant')
                          AND id IN ({hook_marks})""",
                    list(allowed_hooks),
                )
            }
            if current_hooks != allowed_hooks:
                return "a hook changed before acceptance"
        if referenced_existing_arcs:
            arc_marks = ",".join("?" for _ in referenced_existing_arcs)
            current_arcs = {
                row[0] for row in db.execute(
                    f"""SELECT id FROM arcs
                        WHERE status = 'open' AND id IN ({arc_marks})""",
                    list(referenced_existing_arcs),
                )
            }
            if current_arcs != referenced_existing_arcs:
                return "an arc changed before acceptance"
        return None

    @staticmethod
    def _write_story_memory(
        db: sqlite3.Connection, proposal: CompactionProposal
    ) -> dict[str, object]:
        output = proposal.output
        if not isinstance(output, StoryMemoryOutput):
            raise MemoryValidationError("typed story memory is required")
        now = _utc_now()
        event_ids: list[str] = []
        fact_ids: list[str] = []
        hook_ids: list[str] = []
        event_id_map: dict[str, str] = {}
        arc_id_map: dict[str, str] = {}
        existing_arcs_touched: set[str] = set()
        source_turns = {turn.id: turn for turn in proposal.candidate.turns}

        for arc in output.new_arcs:
            arc_id = new_stable_id("arc")
            db.execute(
                """INSERT INTO arcs (
                       id, title, summary, status, created_at, updated_at
                   ) VALUES (?, ?, ?, 'open', ?, ?)""",
                (arc_id, arc.title.strip(), arc.summary.strip(), now, now),
            )
            arc_id_map[arc.temporary_id] = arc_id

        for event in output.events:
            event_id = new_stable_id("event")
            turn_ids = [source.turn_id for source in event.sources]
            db.execute(
                """INSERT INTO events (
                       id, title, summary, first_turn_id, last_turn_id, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    event_id, event.title.strip(), event.summary.strip(),
                    min(turn_ids), max(turn_ids), now,
                ),
            )
            for source in event.sources:
                turn = source_turns[source.turn_id]
                source_text = _compaction_source_text(turn)
                evidence = (
                    source.evidence
                    if source.evidence and source.evidence in source_text
                    else _event_source_evidence(turn)
                )
                db.execute(
                    """INSERT INTO event_sources (event_id, turn_id, evidence)
                       VALUES (?, ?, ?)""",
                    (event_id, source.turn_id, evidence),
                )
            for link in event.entities:
                db.execute(
                    """INSERT INTO event_entities (event_id, entity_id, role)
                       VALUES (?, ?, ?)""",
                    (event_id, link.entity_id, link.role.strip()),
                )
            event_ids.append(event_id)
            event_id_map[event.temporary_id] = event_id

        next_positions: dict[str, int] = {}
        chronological_events = sorted(
            output.events,
            key=lambda event: min(source.turn_id for source in event.sources),
        )
        for event in chronological_events:
            if event.arc_ref is None:
                continue
            arc_id = arc_id_map.get(event.arc_ref, event.arc_ref)
            if event.arc_ref not in arc_id_map:
                existing_arcs_touched.add(arc_id)
            if arc_id not in next_positions:
                row = db.execute(
                    """SELECT COALESCE(MAX(position), -1) + 1
                       FROM arc_events WHERE arc_id = ?""",
                    (arc_id,),
                ).fetchone()
                next_positions[arc_id] = int(row[0])
            db.execute(
                """INSERT INTO arc_events (arc_id, event_id, position)
                   VALUES (?, ?, ?)""",
                (
                    arc_id, event_id_map[event.temporary_id],
                    next_positions[arc_id],
                ),
            )
            next_positions[arc_id] += 1
            db.execute(
                "UPDATE arcs SET updated_at = ? WHERE id = ?",
                (now, arc_id),
            )

        existing_fact_rows = list(db.execute(
            """SELECT subject_id, text, source_turn_id FROM facts
               WHERE status IN ('active', 'disputed')"""
        ))
        existing_facts = {
            (row["subject_id"], normalize_alias(row["text"]))
            for row in existing_fact_rows
        }
        for fact in output.facts:
            key = (fact.subject_id, normalize_alias(fact.text))
            same_source_copy = any(
                row["subject_id"] == fact.subject_id
                and row["source_turn_id"] == fact.source.turn_id
                and _near_duplicate_fact(row["text"], fact.text)
                for row in existing_fact_rows
            )
            if key in existing_facts or same_source_copy:
                continue
            fact_id = new_stable_id("fact")
            source_turn = source_turns[fact.source.turn_id]
            source_text = _compaction_source_text(source_turn)
            evidence = (
                fact.source.evidence
                if fact.source.evidence and fact.source.evidence in source_text
                else _event_source_evidence(source_turn)
            )
            db.execute(
                """INSERT INTO facts (
                       id, subject_id, text, visibility, status, origin,
                       source_turn_id, evidence, created_at
                   ) VALUES (?, ?, ?, ?, 'active', 'worker', ?, ?, ?)""",
                (
                    fact_id, fact.subject_id, fact.text.strip(), fact.visibility,
                    fact.source.turn_id, evidence, now,
                ),
            )
            db.execute(
                """INSERT INTO fact_changes (
                       fact_id, action, source_turn_id, new_visibility,
                       new_status, created_at
                   ) VALUES (?, 'establish', ?, ?, 'active', ?)""",
                (fact_id, fact.source.turn_id, fact.visibility, now),
            )
            existing_facts.add(key)
            existing_fact_rows.append({
                "subject_id": fact.subject_id,
                "text": fact.text,
                "source_turn_id": fact.source.turn_id,
            })
            fact_ids.append(fact_id)

        for hook in output.hooks:
            source_turn_id = hook.source.turn_id
            if hook.action == "open":
                matching = db.execute(
                    """SELECT id, title FROM hooks WHERE anchor_entity_id IS ?
                       AND status IN ('open', 'dormant')""", (hook.anchor_entity_id,)
                ).fetchall()
                existing_id = next((row["id"] for row in matching
                                    if _hook_title(row["title"]) == _hook_title(hook.title)), None)
                if existing_id is not None:
                    # The live turn already opened it. Its history remains in the event.
                    hook_ids.append(existing_id)
                    continue
                hook_id = new_stable_id("hook")
                db.execute(
                    """INSERT INTO hooks (
                           id, title, summary, status, anchor_entity_id, priority,
                           opened_turn_id, last_reinforced_turn_id
                       ) VALUES (?, ?, ?, 'open', ?, ?, ?, ?)""",
                    (
                        hook_id, hook.title.strip(), hook.summary.strip(),
                        hook.anchor_entity_id, hook.priority or 0,
                        source_turn_id, source_turn_id,
                    ),
                )
            else:
                hook_id = hook.hook_id or ""
                latest = db.execute(
                    "SELECT last_reinforced_turn_id FROM hooks WHERE id = ?", (hook_id,)
                ).fetchone()
                if latest is not None and source_turn_id < latest[0]:
                    # The event still records this historical evidence. It must not
                    # overwrite the hook's more recent live summary or status.
                    continue
                if hook.action == "reinforce":
                    cursor = db.execute(
                        """UPDATE hooks
                           SET summary = CASE WHEN ? = '' THEN summary ELSE ? END,
                               anchor_entity_id = COALESCE(?, anchor_entity_id),
                               priority = COALESCE(?, priority), status = 'open',
                               last_reinforced_turn_id = ?
                           WHERE id = ? AND status IN ('open', 'dormant')""",
                        (
                            hook.summary.strip(), hook.summary.strip(),
                            hook.anchor_entity_id, hook.priority,
                            source_turn_id, hook_id,
                        ),
                    )
                else:
                    status = "resolved" if hook.action == "resolve" else "abandoned"
                    cursor = db.execute(
                        """UPDATE hooks
                           SET status = ?, closed_turn_id = ?,
                               last_reinforced_turn_id = ?
                           WHERE id = ? AND status IN ('open', 'dormant')""",
                        (status, source_turn_id, source_turn_id, hook_id),
                    )
                if cursor.rowcount != 1:
                    raise MemoryValidationError(
                        f"hook changed before commit: {hook_id}"
                    )
            hook_ids.append(hook_id)

        arc_refresh_job_ids = [
            job_id
            for arc_id in sorted(existing_arcs_touched)
            if (job_id := CampaignStore._queue_arc_refresh_in_transaction(
                db, arc_id, now
            )) is not None
        ]

        return {
            "event_ids": event_ids,
            "fact_ids": fact_ids,
            "hook_ids": hook_ids,
            "arc_ids": list(arc_id_map.values()),
            "event_id_map": event_id_map,
            "arc_id_map": arc_id_map,
            "arc_refresh_job_ids": arc_refresh_job_ids,
        }

    @staticmethod
    def _queue_arc_refresh_in_transaction(
        db: sqlite3.Connection, arc_id: str, now: str
    ) -> str | None:
        """Queue one source-complete refresh for an existing arc."""
        event_ids = [
            row[0] for row in db.execute(
                """SELECT event_id FROM arc_events
                   WHERE arc_id = ? ORDER BY position""",
                (arc_id,),
            )
        ]
        turn_ids = [
            int(row[0]) for row in db.execute(
                """SELECT DISTINCT es.turn_id FROM event_sources es
                   JOIN arc_events ae ON ae.event_id = es.event_id
                   WHERE ae.arc_id = ? ORDER BY es.turn_id""",
                (arc_id,),
            )
        ]
        if not event_ids or not turn_ids:
            return None
        fingerprint = hashlib.sha256(
            "|".join(event_ids).encode("utf-8")
        ).hexdigest()[:16]
        dedupe_key = (
            f"arc-summary:v1:s{SCHEMA_VERSION}:{arc_id}:{fingerprint}"
        )
        existing = db.execute(
            "SELECT id FROM background_jobs WHERE dedupe_key = ?",
            (dedupe_key,),
        ).fetchone()
        if existing is not None:
            return str(existing["id"])
        job_id = new_stable_id("job")
        payload = {
            "proposal_version": 1,
            "schema_version": SCHEMA_VERSION,
            "arc_id": arc_id,
            "event_ids": event_ids,
            "turn_ids": turn_ids,
        }
        db.execute(
            """INSERT INTO background_jobs (
                   id, job_kind, status, dedupe_key, source_revision,
                   first_turn_id, last_turn_id, payload_json,
                   created_at, updated_at
               ) VALUES (?, 'arc_summary', 'queued', ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id, dedupe_key, max(turn_ids), turn_ids[0], turn_ids[-1],
                json.dumps(payload, separators=(",", ":")), now, now,
            ),
        )
        return job_id

    # ── typed reads for the context packet ────────────────────────────────

    def known_facts(self) -> list[dict]:
        """Facts safe for player commands and character exports, newest first."""
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT f.id, f.subject_id, e.name AS subject_name, f.text, f.status
                   FROM facts f JOIN entities e ON e.id=f.subject_id
                   WHERE f.visibility='known' AND f.status IN ('active', 'disputed')
                   ORDER BY f.source_turn_id DESC, f.id"""
            )]

    def resolve_alias(self, name: str, kind: str | None = None) -> str | None:
        """Return the one entity an exact name or alias identifies.

        Ambiguous and unknown names return None. Guessing from partial text is
        retrieval's job, not identity's.
        """
        key = normalize_alias(name or "")
        if not key:
            return None
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT e.id, e.kind FROM entities e
                WHERE e.retired_turn_id IS NULL AND (
                    lower(trim(e.name)) = ?
                    OR e.id IN (SELECT entity_id FROM entity_aliases
                                WHERE normalized_alias = ?)
                )
                """,
                (key, key),
            ).fetchall()
        return self._only_match(rows, kind)

    @staticmethod
    def _only_match(rows, kind: str | None) -> str | None:
        matches = {row["id"] for row in rows if kind is None or row["kind"] == kind}
        return next(iter(matches)) if len(matches) == 1 else None

    def alias_resolver(self) -> Callable[..., str | None]:
        """`resolve_alias` for many names at once, from one read of the campaign."""
        found: dict[str, list[sqlite3.Row]] = {}
        with self._connect() as db:
            for row in db.execute(
                """SELECT id, kind, lower(trim(name)) AS key FROM entities
                   WHERE retired_turn_id IS NULL
                   UNION ALL
                   SELECT e.id, e.kind, a.normalized_alias FROM entity_aliases a
                   JOIN entities e ON e.id = a.entity_id WHERE e.retired_turn_id IS NULL"""):
                found.setdefault(row["key"], []).append(row)
        return lambda name, kind=None: self._only_match(
            found.get(normalize_alias(name or ""), ()), kind)

    def ensure_entities(
        self,
        records: list[tuple[str, str, tuple[str, ...]]],
        *,
        connection: sqlite3.Connection | None = None,
        source_turn_id: int | None = None,
    ) -> dict[tuple[str, str], str]:
        """Give already-established engine objects stable memory identities.

        Context assembly uses unsourced existing state. A turn commit can pass its
        connection and source ID to create identities without a separate transaction.
        """
        resolved: dict[tuple[str, str], str] = {}
        now = _utc_now()
        with self._write_lock, (nullcontext(connection) if connection is not None
                               else self._connect()) as db:
            if connection is None:
                db.execute("BEGIN IMMEDIATE")
            for kind, raw_name, raw_aliases in records:
                name = raw_name.strip()
                if not name or kind not in {
                    "location", "person", "creature", "item", "faction",
                }:
                    continue
                aliases = []
                normalized = set()
                for value in (name, *raw_aliases):
                    display = value.strip()
                    key = normalize_alias(display)
                    if display and key not in normalized:
                        aliases.append((display, key))
                        normalized.add(key)
                # A nickname can match something of another kind. That thing keeps the
                # name here, and the engine still holds the nickname.
                taken = {row[0] for row in db.execute(
                    f"""SELECT a.normalized_alias FROM entity_aliases a
                        JOIN entities e ON e.id = a.entity_id
                        WHERE e.retired_turn_id IS NULL
                          AND a.normalized_alias IN ({",".join("?" for _ in normalized)})
                        GROUP BY a.normalized_alias HAVING SUM(e.kind = ?) = 0""",
                    [*normalized, kind],
                )} - {normalize_alias(name)}
                normalized -= taken
                aliases = [(display, key) for display, key in aliases if key not in taken]
                marks = ",".join("?" for _ in normalized)
                candidates = db.execute(
                    f"""SELECT e.id, e.kind, e.name
                        FROM entities e
                        WHERE e.retired_turn_id IS NULL AND (
                            lower(trim(e.name)) IN ({marks})
                            OR e.id IN (SELECT entity_id FROM entity_aliases
                                        WHERE normalized_alias IN ({marks}))
                        )""",
                    [*normalized, *normalized],
                ).fetchall()
                matching = {row["id"] for row in candidates if row["kind"] == kind}
                if len(matching) == 1:
                    entity_id = next(iter(matching))
                elif not matching and all(
                        normalize_alias(row["name"]) not in normalized for row in candidates):
                    # Another kind may hold this name, but only as a nickname.
                    entity_id = new_stable_id(kind)
                    db.execute(
                        """INSERT INTO entities (
                               id, kind, name, created_turn_id, created_at
                           ) VALUES (?, ?, ?, ?, ?)""",
                        (entity_id, kind, name, source_turn_id, now),
                    )
                else:
                    continue
                for display, key in aliases:
                    db.execute(
                        """INSERT OR IGNORE INTO entity_aliases (
                               entity_id, alias, normalized_alias, source_turn_id
                           ) VALUES (?, ?, ?, ?)""",
                        (entity_id, display, key, source_turn_id),
                    )
                resolved[(kind, normalize_alias(name))] = entity_id
            if connection is None:
                db.commit()
        return resolved

    def resolve_mentions(self, text: str, limit: int = 64) -> list[str]:
        """Resolve complete entity names and aliases mentioned in free text.

        A partial or ambiguous name never becomes an identity guess. Longer aliases
        win first, so "North Gate" resolves before the more general "gate".
        """
        if not text.strip() or limit <= 0:
            return []
        with self._connect() as db:
            return self._match_mentions(text, self._mention_index(db), limit)

    @staticmethod
    def _mention_index(db):
        owners = {}
        for entity, name in db.execute(
            """SELECT id, name FROM entities WHERE retired_turn_id IS NULL
               UNION ALL SELECT a.entity_id, a.normalized_alias FROM entity_aliases a
               JOIN entities e ON e.id=a.entity_id WHERE e.retired_turn_id IS NULL"""):
            alias = normalize_alias(name)
            if alias:
                owners.setdefault(alias, set()).add(entity)
        return [(alias, next(iter(ids))) for alias, ids in
                sorted(owners.items(), key=lambda pair: (-len(pair[0]), pair[0])) if len(ids) == 1]

    @staticmethod
    def _match_mentions(text, aliases, limit):
        haystack = normalize_alias(text)
        matches = []
        for alias, entity in aliases:
            if alias in haystack and entity not in matches and re.search(
                    rf"(?<!\w){re.escape(alias)}(?!\w)", haystack):
                matches.append(entity)
                if len(matches) >= limit:
                    break
        return matches

    @staticmethod
    def _ended_facts(db: sqlite3.Connection, entity_ids: list[str],
                     limit: int = 4) -> list[sqlite3.Row]:
        """Ended facts about these entities, timed or acquisition holds first."""
        marks = ",".join("?" for _ in entity_ids)
        return db.execute(
            f"""SELECT f.id, e.name AS subject_name, f.text, f.visibility,
                       f.source_turn_id, f.ended_turn_id
                FROM facts f
                JOIN entities e ON e.id = f.subject_id
                LEFT JOIN fact_rules r ON r.fact_id = f.id
                LEFT JOIN fact_consequences c ON c.fact_id = f.id AND c.trigger_kind = 'acquired'
                     AND c.refusal IS NULL
                WHERE f.status = 'ended' AND f.ended_turn_id IS NOT NULL
                  AND (f.subject_id IN ({marks}) OR c.trigger_ref IN ({marks}))
                GROUP BY f.id
                ORDER BY r.fact_id IS NULL AND c.id IS NULL, f.ended_turn_id DESC, f.id LIMIT ?""",
            [*entity_ids, *entity_ids, limit],
        ).fetchall()

    def linked_memory(
        self,
        entity_ids: list[str],
        *,
        max_facts: int = 200,
        max_relations: int = 100,
        max_events: int = 40,
        max_arcs: int = 20,
        max_hooks: int = 40,
    ) -> str:
        """Render records directly connected to known entity IDs.

        This is the conservative automatic-recall path. It follows database links;
        it does not infer identity from similar words.
        """
        ids = list(dict.fromkeys(entity_ids))
        if not ids:
            return ""
        with self._connect() as db:
            entities = self._entities_by_id(db, ids)
            valid_ids = list(entities)
            if not valid_ids:
                return ""
            valid_marks = ",".join("?" for _ in valid_ids)
            fact_rows = db.execute(
                f"""SELECT id, subject_id, text, visibility, status FROM facts
                    WHERE status IN ('active', 'disputed')
                      AND subject_id IN ({valid_marks})
                    ORDER BY source_turn_id DESC LIMIT ?""",
                [*valid_ids, max_facts],
            ).fetchall()
            ended_rows = self._ended_facts(db, valid_ids)
            history = encounter_context(db, valid_ids)
            hook_rows = db.execute(
                f"""SELECT id, title, summary, status FROM hooks
                    WHERE status IN ('open', 'dormant')
                      AND anchor_entity_id IN ({valid_marks})
                    ORDER BY last_reinforced_turn_id DESC LIMIT ?""",
                [*valid_ids, max_hooks],
            ).fetchall()
            relation_rows = db.execute(
                f"""SELECT r.id, r.subject_id, r.relation, r.object_id, r.note,
                            subject.name AS subject_name, object.name AS object_name
                    FROM entity_relations r
                    JOIN entities subject ON subject.id = r.subject_id
                    JOIN entities object ON object.id = r.object_id
                    WHERE r.status = 'active'
                      AND (r.subject_id IN ({valid_marks})
                           OR r.object_id IN ({valid_marks}))
                    ORDER BY r.id DESC LIMIT ?""",
                [*valid_ids, *valid_ids, max_relations],
            ).fetchall()
            event_rows = db.execute(
                f"""SELECT DISTINCT e.id, e.title, e.summary,
                            first.turn_number AS first_turn,
                            last.turn_number AS last_turn
                    FROM events e
                    JOIN event_entities ee ON ee.event_id = e.id
                    JOIN turns first ON first.id = e.first_turn_id
                    JOIN turns last ON last.id = e.last_turn_id
                    WHERE ee.entity_id IN ({valid_marks})
                    ORDER BY e.first_turn_id DESC LIMIT ?""",
                [*valid_ids, max_events],
            ).fetchall()
            event_ids = [row["id"] for row in event_rows]
            if event_ids:
                event_marks = ",".join("?" for _ in event_ids)
                arc_rows = db.execute(
                    f"""SELECT DISTINCT a.id, a.title, a.summary, a.status
                        FROM arcs a
                        JOIN arc_events ae ON ae.arc_id = a.id
                        WHERE ae.event_id IN ({event_marks})
                        ORDER BY a.updated_at DESC LIMIT ?""",
                    [*event_ids, max_arcs],
                ).fetchall()
            else:
                arc_rows = []

        names = {entity_id: entity.name for entity_id, entity in entities.items()}
        lines = ["RELATED STORED MEMORY (matched by exact entity identity):"]
        lines.append("Entities: " + ", ".join(
            f"{entity.name} [{entity.id}]" for entity in entities.values()
        ))
        if history:
            lines.append(history)

        if fact_rows:
            lines.append("Facts:")
            for row in fact_rows:
                status = " [DISPUTED]" if row["status"] == "disputed" else ""
                lines.append(
                    f"- {row['id']} | {names.get(row['subject_id'], row['subject_id'])}: "
                    f"{row['text']}{_visibility_tag(row)}{status}"
                )
        if ended_rows:
            lines.append("Ended facts (history, not in force now; the ending alone "
                         "does not show what happened next):")
            lines.extend(
                f"- {row['id']} | {row['subject_name']}: {row['text']}{_visibility_tag(row)} "
                f"[ENDED; source turn IDs: made {row['source_turn_id']}, "
                f"ended {row['ended_turn_id']}]"
                for row in ended_rows
            )
        if relation_rows:
            lines.append("Relationships:")
            for row in relation_rows:
                note = f" | {row['note']}" if row["note"] else ""
                lines.append(
                    f"- {row['subject_name']} [{row['subject_id']}] "
                    f"{row['relation']} {row['object_name']} [{row['object_id']}]{note}"
                )
        if hook_rows:
            lines.append("Unfinished threads:")
            lines.extend(f"- {row['id']} | {row['status']} | {row['title']}: {row['summary']}"
                         for row in hook_rows)
        if event_rows:
            lines.append("Events:")
            for row in event_rows:
                lines.append(
                    f"- {row['id']} | turns {row['first_turn']}-{row['last_turn']} | "
                    f"{row['title']}: {row['summary']}"
                )
        if arc_rows:
            lines.append("Arcs:")
            for row in arc_rows:
                summary = f": {row['summary']}" if row["summary"] else ""
                lines.append(
                    f"- {row['id']} | {row['status']} | {row['title']}{summary}"
                )
        return "\n".join(lines)

    def carried_context(self, focus: list[str], items: list[str]) -> str:
        """A loan may be recorded against the item, with only its lender named."""
        if not focus or not items:
            return ""
        focus = list(dict.fromkeys(focus))
        targets = ",".join("?" for _ in focus)
        held = ",".join("?" for _ in items)
        with self._connect() as db:
            linked = {row[0] for row in db.execute(
                f"""SELECT object_id FROM entity_relations
                    WHERE status='active' AND subject_id IN ({targets}) AND object_id IN ({held})
                    UNION SELECT subject_id FROM entity_relations
                    WHERE status='active' AND object_id IN ({targets}) AND subject_id IN ({held})""",
                [*focus, *items, *focus, *items])}
            names = [row[0] for row in db.execute(
                f"""SELECT DISTINCT a.normalized_alias FROM entity_aliases a
                    WHERE a.entity_id IN ({targets}) AND NOT EXISTS (
                        SELECT 1 FROM entity_aliases b JOIN entities e ON e.id=b.entity_id
                        WHERE b.normalized_alias=a.normalized_alias AND b.entity_id!=a.entity_id
                          AND e.retired_turn_id IS NULL)""", focus)]
            if names:
                mention = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, names))})(?!\w)")
                linked.update(row[0] for row in db.execute(
                    f"""SELECT subject_id, text FROM facts WHERE subject_id IN ({held})
                        AND visibility='known' AND status IN ('active','disputed')""", items)
                    if mention.search(normalize_alias(row[1])))
        return self.linked_memory([item for item in items if item in linked], max_events=0)

    def automatic_recall(self, player_input: str) -> str:
        """Return only records linked to an exact entity mention."""
        return self.linked_memory(self.resolve_mentions(player_input))

    @staticmethod
    def _word_search_expression(queries: list[str]) -> str:
        clauses = []
        for query in queries[:4]:
            words = sorted(_terms(query))[:10]
            if words:
                clauses.append("(" + " AND ".join(f'"{word}"' for word in words) + ")")
        return " OR ".join(clauses)

    def word_search(
        self, queries: list[str], limit_per_kind: int = 4
    ) -> list[MemorySearchHit]:
        """Search durable records without loading every row into Python."""
        expression = self._word_search_expression(queries)
        if not expression or limit_per_kind <= 0:
            return []
        hits: list[MemorySearchHit] = []
        with self._connect() as db:
            facts = db.execute(
                """SELECT f.id, f.text, f.status, f.visibility, bm25(facts_search) AS rank
                   FROM facts_search
                   JOIN facts f ON f.id = facts_search.record_id
                   WHERE facts_search MATCH ?
                     AND f.status IN ('active', 'disputed')
                   ORDER BY rank LIMIT ?""",
                (expression, limit_per_kind),
            ).fetchall()
            events = db.execute(
                """SELECT e.id, e.title, e.summary,
                          bm25(events_search, 0.0, 3.0, 1.0) AS rank
                   FROM events_search
                   JOIN events e ON e.id = events_search.record_id
                   WHERE events_search MATCH ?
                   ORDER BY rank LIMIT ?""",
                (expression, limit_per_kind),
            ).fetchall()
            arcs = db.execute(
                """SELECT a.id, a.title, a.summary,
                          bm25(arcs_search, 0.0, 3.0, 1.0) AS rank
                   FROM arcs_search
                   JOIN arcs a ON a.id = arcs_search.record_id
                   WHERE arcs_search MATCH ?
                   ORDER BY rank LIMIT ?""",
                (expression, limit_per_kind),
            ).fetchall()
            turns = db.execute(
                """SELECT t.id, t.turn_number, t.player_input, t.narrative,
                          bm25(turns_search) AS rank
                   FROM turns_search
                   JOIN turns t ON t.id = CAST(turns_search.record_id AS INTEGER)
                   WHERE turns_search MATCH ?
                   ORDER BY rank LIMIT ?""",
                (expression, limit_per_kind),
            ).fetchall()

        hits.extend(MemorySearchHit(
            "fact", row["id"], "",
            row["text"] + _visibility_tag(row) + (" [DISPUTED]" if row["status"] == "disputed" else ""),
            row["rank"],
        ) for row in facts)
        hits.extend(
            MemorySearchHit(
                "event", row["id"], row["title"], row["summary"], row["rank"]
            ) for row in events
        )
        hits.extend(
            MemorySearchHit(
                "arc", row["id"], row["title"], row["summary"], row["rank"]
            ) for row in arcs
        )
        hits.extend(MemorySearchHit(
            "turn", str(row["id"]), f"Turn {row['turn_number']}",
            f"Player: {row['player_input']}\nNarrator: {row['narrative']}", row["rank"]
        ) for row in turns)
        return sorted(hits, key=lambda hit: (hit.rank, hit.kind, hit.record_id))

    def _entities_by_id(self, db: sqlite3.Connection,
                        ids: list[str]) -> dict[str, WorldEntity]:
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = db.execute(
            f"SELECT id, kind, name, parent_id FROM entities WHERE id IN ({marks})",
            ids,
        ).fetchall()
        alias_rows = db.execute(
            f"SELECT entity_id, alias FROM entity_aliases WHERE entity_id IN ({marks})",
            ids,
        ).fetchall()
        aliases: dict[str, list[str]] = {}
        for row in alias_rows:
            aliases.setdefault(row["entity_id"], []).append(row["alias"])
        return {
            row["id"]: WorldEntity(
                id=row["id"], kind=row["kind"], name=row["name"],
                parent_id=row["parent_id"],
                aliases=tuple(
                    alias for alias in aliases.get(row["id"], [])
                    if normalize_alias(alias) != normalize_alias(row["name"])
                )[:4],
            )
            for row in rows
        }

    def story_activity(self) -> StoryActivity:
        """Read thread timing from source turn numbers, including archived sources.

        A background proposal links to its original turn, so applying it later does
        not make an old thread look newly introduced or newly pursued.
        """
        with self._connect() as db:
            stats = db.execute(
                """SELECT COALESCE(SUM(h.status IN ('open', 'dormant')), 0) AS count,
                          COALESCE(MAX(opened.turn_number), 0) AS opened,
                          COALESCE(MAX(updated.turn_number), 0) AS updated
                   FROM hooks h
                   JOIN turns opened ON opened.id = h.opened_turn_id
                   JOIN turns updated ON updated.id = h.last_reinforced_turn_id"""
            ).fetchone()
            recent = db.execute(
                """SELECT h.*, t.turn_number
                   FROM hooks h JOIN turns t ON t.id = h.last_reinforced_turn_id
                   WHERE h.status IN ('open', 'dormant')
                     AND h.last_reinforced_turn_id > h.opened_turn_id
                   ORDER BY t.turn_number DESC, h.priority DESC, h.id LIMIT 1"""
            ).fetchone()
        return StoryActivity(
            open_threads=stats['count'],
            last_opened_turn=stats['opened'],
            last_updated_turn=stats['updated'],
            recent_thread=(WorldHook(
                recent['id'], recent['title'], recent['summary'], recent['status'],
                recent['anchor_entity_id'], recent['priority'],
            ) if recent else None),
            recent_thread_turn=recent['turn_number'] if recent else 0,
        )

    def local_world(self, location_name: str, max_present: int = 100,
                    max_facts: int = 400, max_hooks: int = 100,
                    max_ancestors: int = 4) -> LocalWorld:
        """Read the typed records anchored to where the player is standing.

        Everything reached here is reached by stable ID or exact alias, never by
        word overlap, so nothing arrives because two sentences shared a word.
        """
        location_id = self.resolve_alias(location_name, kind="location")
        if location_id is None:
            return LocalWorld()

        with self._connect() as db:
            wanted = {location_id}

            ancestors: list[WorldEntity] = []
            cursor_id = location_id
            seen = {location_id}
            for _ in range(max_ancestors):
                row = db.execute(
                    """SELECT parent_id FROM entities
                       WHERE id = ? AND parent_id IS NOT NULL""",
                    (cursor_id,),
                ).fetchone()
                if row is None or row["parent_id"] in seen:
                    break
                cursor_id = row["parent_id"]
                seen.add(cursor_id)
                ancestors.append(cursor_id)

            children = [
                row["id"] for row in db.execute(
                    """SELECT id FROM entities
                       WHERE parent_id = ? AND retired_turn_id IS NULL
                       ORDER BY created_at DESC LIMIT ?""",
                    (location_id, max_present),
                )
            ]
            relation_rows = db.execute(
                """SELECT id, subject_id, relation, object_id, status, note
                   FROM entity_relations
                   WHERE status = 'active' AND (subject_id = ? OR object_id = ?)
                   ORDER BY id DESC""",
                (location_id, location_id),
            ).fetchall()

            linked = [
                row["object_id"] if row["subject_id"] == location_id
                else row["subject_id"]
                for row in relation_rows
            ]
            ids = list(dict.fromkeys([location_id, *ancestors, *children, *linked]))
            entities = self._entities_by_id(db, ids)

            connections: list[tuple[WorldRelation, WorldEntity]] = []
            for child_id in children:
                child = entities.get(child_id)
                if child is not None:
                    connections.append((WorldRelation(
                        subject_id=location_id, relation="contains",
                        object_id=child_id, status="active", note="",
                    ), child))
            present_ids: list[str] = []
            for row in relation_rows:
                other_id = (row["object_id"] if row["subject_id"] == location_id
                            else row["subject_id"])
                other = entities.get(other_id)
                if other is None:
                    continue
                relation = WorldRelation(
                    subject_id=row["subject_id"], relation=row["relation"],
                    object_id=row["object_id"], status=row["status"],
                    note=row["note"],
                )
                if other.kind == "location":
                    connections.append((relation, other))
                elif (
                    normalize_alias(row["relation"]) == PRESENCE_RELATION
                    and row["subject_id"] == other_id
                    and row["object_id"] == location_id
                    and other_id not in present_ids
                ):
                    present_ids.append(other_id)

            present = [
                entities[entity_id] for entity_id in present_ids[:max_present]
                if entity_id in entities and entity_id != location_id
            ]
            subjects = [location_id, *ancestors, *(e.id for e in present)]
            marks = ",".join("?" for _ in subjects)
            facts = self._facts_about(db, subjects, max_facts)
            # Open hooks anchored here, plus the campaign's unanchored open threads.
            hook_rows = db.execute(
                f"""SELECT h.id, title, summary, status, anchor_entity_id, priority,
                           t.turn_number
                    FROM hooks h JOIN turns t ON t.id = h.last_reinforced_turn_id
                    WHERE status IN ('open', 'dormant')
                      AND (anchor_entity_id IN ({marks}) OR anchor_entity_id IS NULL)
                    ORDER BY (status = 'open') DESC, priority DESC,
                             last_reinforced_turn_id DESC
                    LIMIT ?""",
                [*subjects, max_hooks],
            ).fetchall()

            history = encounter_context(db, [location_id, *(e.id for e in present)])
        return LocalWorld(
            location=entities.get(location_id),
            history=history,
            ancestors=tuple(entities[i] for i in ancestors if i in entities),
            connections=tuple(connections),
            present=tuple(present),
            facts=facts,
            hooks=tuple(
                WorldHook(row["id"], row["title"], row["summary"], row["status"],
                          row["anchor_entity_id"], row["priority"], row["turn_number"])
                for row in hook_rows
            ),
        )

    @staticmethod
    def _facts_about(db: sqlite3.Connection, subjects: list[str],
                     limit: int) -> tuple[WorldFactRecord, ...]:
        rows = db.execute(
            f"""SELECT f.id, f.subject_id, e.name AS subject, f.text, f.visibility, f.status,
                       COALESCE(t.turn_number, 0) AS turn, r.due_day IS NOT NULL AS promise
                FROM facts f JOIN entities e ON e.id = f.subject_id
                LEFT JOIN turns t ON t.id = f.source_turn_id
                LEFT JOIN fact_rules r ON r.fact_id = f.id
                WHERE f.status IN ('active', 'disputed')
                  AND f.subject_id IN ({",".join("?" for _ in subjects)})
                ORDER BY f.source_turn_id DESC LIMIT ?""", [*subjects, limit])
        return tuple(WorldFactRecord(
            row["id"], row["subject_id"], row["text"], row["visibility"], row["status"],
            row["turn"], bool(row["promise"]), row["subject"]) for row in rows)

    def tied_facts(self, focus: list[str]) -> tuple[WorldFactRecord, ...]:
        """Facts about whatever is one recorded link away, such as a focused person's sister."""
        if not focus:
            return ()
        marks = ",".join("?" for _ in focus)
        with self._connect() as db:
            tied = {row[0] for row in db.execute(
                f"""SELECT object_id FROM entity_relations
                    WHERE status = 'active' AND relation <> ? AND subject_id IN ({marks})
                    UNION SELECT subject_id FROM entity_relations
                    WHERE status = 'active' AND relation <> ? AND object_id IN ({marks})""",
                [PRESENCE_RELATION, *focus, PRESENCE_RELATION, *focus])} - set(focus)
            return self._facts_about(db, sorted(tied), 400) if tied else ()

    def entity_names(self, entity_ids: list[str]) -> dict[str, str]:
        """Display names for stable IDs the packet needs to print."""
        ids = [i for i in dict.fromkeys(entity_ids) if i]
        if not ids:
            return {}
        with self._connect() as db:
            return {
                entity.id: entity.name
                for entity in self._entities_by_id(db, ids).values()
            }

    def campaign_index(self, arc_limit: int = 100) -> list[str]:
        """The compact campaign index: what older memory exists and how to ask for it.

        Returned as separate blocks so the packet builder can drop the least
        useful one instead of truncating the middle of a list.
        """
        with self._connect() as db:
            recent_hooks = db.execute(
                """SELECT id, title, summary, status FROM hooks
                   WHERE status IN ('open', 'dormant')
                   ORDER BY last_reinforced_turn_id DESC LIMIT 40"""
            ).fetchall()
            arcs = db.execute(
                """SELECT id, title, summary, status FROM arcs
                   ORDER BY updated_at DESC LIMIT ?""",
                (arc_limit,),
            ).fetchall()
            events = db.execute(
                """SELECT e.id, e.title, e.summary,
                          first.turn_number AS first_turn,
                          last.turn_number AS last_turn
                   FROM events e
                   JOIN turns first ON first.id = e.first_turn_id
                   JOIN turns last ON last.id = e.last_turn_id
                   ORDER BY e.first_turn_id""",
            ).fetchall()
            event_entities = db.execute(
                """SELECT ee.event_id, en.name FROM event_entities ee
                   JOIN entities en ON en.id = ee.entity_id"""
            ).fetchall() if events else []

        blocks: list[str] = []
        if recent_hooks:
            blocks.append("RECENT UNFINISHED THREADS (IDs remain valid across movement):\n"
                          + "\n".join(
                              f"- {row['id']} | {row['status']} | {row['title']}: {row['summary']}"
                              for row in recent_hooks))
        if arcs:
            lines = ["STORY ARCS (larger threads; ask for one by its arc ID):"]
            lines += [
                f"- {row['id']} | {row['status']} | {row['title']}"
                + (f" — {row['summary']}" if row["summary"] else "")
                for row in arcs
            ]
            blocks.append("\n".join(lines))

        if events:
            tags: dict[str, list[str]] = {}
            for row in event_entities:
                tags.setdefault(row["event_id"], []).append(row["name"])
            blocks.append("STORY EVENTS (ask for one by its event ID):")
            for row in events:
                who = tags.get(row["id"], [])[:6]
                suffix = f" | {', '.join(who)}" if who else ""
                blocks.append(
                    f"- {row['id']} | turns {row['first_turn']}-{row['last_turn']} | "
                    f"{row['title']}: {row['summary']}{suffix}"
                )

        return blocks


    def retrieve_request(self, request: MemoryRequest) -> RetrievalResult:
        """Resolve exact request targets first, then use word search as fallback.

        The returned text is still untrimmed. The packet builder owns the final token
        limit for the second LLM call.
        """
        blocks: list[str] = []
        missing: list[str] = []
        ambiguous: list[str] = []
        found = 0
        included: set[tuple[str, str]] = set()
        excerpt_ids = list(dict.fromkeys(request.source_turn_ids))
        included.update(("turn", str(turn_id)) for turn_id in excerpt_ids)
        source_entities: list[str] = []
        source_events: list[str] = []
        source_arcs: list[str] = []
        source_facts: list[str] = []

        entity_ids = list(dict.fromkeys(request.entity_ids))
        if entity_ids:
            entity_names = self.entity_names(entity_ids)
            existing = [entity_id for entity_id in entity_ids if entity_id in entity_names]
            missing.extend(
                f"entity:{entity_id}" for entity_id in entity_ids
                if entity_id not in entity_names
            )
            if existing:
                blocks.append(self.linked_memory(existing))
                found += len(existing)
                included.update(("entity", entity_id) for entity_id in existing)
                source_entities.extend(existing)

        event_ids = list(dict.fromkeys(request.event_ids))
        if event_ids:
            marks = ",".join("?" for _ in event_ids)
            with self._connect() as db:
                event_rows = db.execute(
                    f"""SELECT e.id, e.title, e.summary,
                               first.turn_number AS first_turn,
                               last.turn_number AS last_turn
                        FROM events e
                        JOIN turns first ON first.id = e.first_turn_id
                        JOIN turns last ON last.id = e.last_turn_id
                        WHERE e.id IN ({marks})""",
                    event_ids,
                ).fetchall()
                entity_rows = db.execute(
                    f"""SELECT ee.event_id, en.id, en.name, ee.role
                        FROM event_entities ee
                        JOIN entities en ON en.id = ee.entity_id
                        WHERE ee.event_id IN ({marks})
                        ORDER BY ee.event_id, en.name""",
                    event_ids,
                ).fetchall()
                source_rows = db.execute(
                    f"""SELECT event_id, turn_id FROM event_sources
                        WHERE event_id IN ({marks}) ORDER BY turn_id""",
                    event_ids,
                ).fetchall()

            event_entities: dict[str, list[str]] = {}
            for row in entity_rows:
                role = f" as {row['role']}" if row["role"] else ""
                event_entities.setdefault(row["event_id"], []).append(
                    f"{row['name']} [{row['id']}]{role}"
                )
            event_sources: dict[str, list[int]] = {}
            for row in source_rows:
                event_sources.setdefault(row["event_id"], []).append(row["turn_id"])
            by_id = {row["id"]: row for row in event_rows}
            for event_id in event_ids:
                row = by_id.get(event_id)
                if row is None:
                    missing.append(f"event:{event_id}")
                    continue
                lines = [
                    f"[Event {event_id}, turns {row['first_turn']}-{row['last_turn']}]",
                    f"{row['title']}: {row['summary']}",
                ]
                if event_entities.get(event_id):
                    lines.append("Entities: " + ", ".join(event_entities[event_id]))
                sources = event_sources.get(event_id, [])
                if sources:
                    lines.append("Source turn IDs: " + ", ".join(map(str, sources)))
                    if request.include_source_excerpts:
                        included.update(("turn", str(turn_id)) for turn_id in sources)
                blocks.append("\n".join(lines))
                found += 1
                included.add(("event", event_id))
                source_events.append(event_id)

        arc_ids = list(dict.fromkeys(request.arc_ids))
        if arc_ids:
            marks = ",".join("?" for _ in arc_ids)
            with self._connect() as db:
                arc_rows = db.execute(
                    f"""SELECT id, title, summary, status FROM arcs
                        WHERE id IN ({marks})""",
                    arc_ids,
                ).fetchall()
                arc_event_rows = db.execute(
                    f"""SELECT ae.arc_id, ae.position, e.id, e.title, e.summary
                        FROM arc_events ae
                        JOIN events e ON e.id = ae.event_id
                        WHERE ae.arc_id IN ({marks})
                        ORDER BY ae.arc_id, ae.position LIMIT 48""",
                    arc_ids,
                ).fetchall()

            arc_events: dict[str, list[sqlite3.Row]] = {}
            for row in arc_event_rows:
                arc_events.setdefault(row["arc_id"], []).append(row)
            by_id = {row["id"]: row for row in arc_rows}
            for arc_id in arc_ids:
                row = by_id.get(arc_id)
                if row is None:
                    missing.append(f"arc:{arc_id}")
                    continue
                lines = [f"[Arc {arc_id}, {row['status']}]", row["title"]]
                if row["summary"]:
                    lines[-1] += f": {row['summary']}"
                events = arc_events.get(arc_id, [])[:12]
                if events:
                    lines.append("Events:")
                    lines.extend(
                        f"- {event['id']} | {event['title']}: {event['summary']}"
                        for event in events
                    )
                blocks.append("\n".join(lines))
                found += 1
                included.add(("arc", arc_id))
                source_arcs.append(arc_id)

        search_hits: dict[tuple[str, str], MemorySearchHit] = {}
        for query in [q.strip() for q in request.queries if q.strip()]:
            hits = self.word_search([query], limit_per_kind=3)
            if len(hits) > 1:
                ambiguous.append(query)
            for hit in hits:
                key = (hit.kind, hit.record_id)
                if key not in included and key not in search_hits:
                    search_hits[key] = hit
                if len(search_hits) >= 16:
                    break
            if len(search_hits) >= 16:
                break
        if search_hits:
            lines = ["WORD SEARCH RESULTS:"]
            for hit in search_hits.values():
                label = f" | {hit.title}" if hit.title else ""
                lines.append(
                    f"[{hit.kind} {hit.record_id}{label}]\n{hit.text}"
                )
            blocks.append("\n\n".join(lines))
            found += len(search_hits)
            source_facts.extend(
                hit.record_id for hit in search_hits.values() if hit.kind == "fact"
            )
            source_events.extend(
                hit.record_id for hit in search_hits.values() if hit.kind == "event"
            )
            source_arcs.extend(
                hit.record_id for hit in search_hits.values() if hit.kind == "arc"
            )

        if request.include_source_excerpts:
            excerpt_ids.extend(self._source_turn_ids_for_records(
                entity_ids=source_entities,
                fact_ids=source_facts,
                event_ids=source_events,
                arc_ids=source_arcs,
            ))

        excerpt_ids = list(dict.fromkeys(excerpt_ids))[:12]
        if excerpt_ids:
            # Keep priority order: the packet builder trims long lookups from the end.
            turns = sorted(self.turns_by_id(excerpt_ids),
                           key=lambda turn: excerpt_ids.index(turn.id))
            found_turns = {turn.id for turn in turns}
            missing.extend(
                f"source_turn:{turn_id}" for turn_id in excerpt_ids
                if turn_id not in found_turns
            )
            if turns:
                blocks.append(
                    "SOURCE TURN EXCERPTS:\n\n"
                    + "\n\n".join(turn.prompt_text() for turn in turns)
                )
                found += len(turns)

        text = "\n\n".join(block for block in blocks if block.strip())
        if not text:
            text = (
                "No stored memory matched this request. Do not invent the missing "
                "campaign history; keep the final narration uncertain where needed."
            )
        elif missing:
            text += "\n\nMISSING REQUESTED TARGETS:\n- " + "\n- ".join(missing)
        return RetrievalResult(
            text=text,
            found_records=found,
            missing_targets=tuple(missing),
            ambiguous_queries=tuple(ambiguous),
        )

    def _source_turn_ids_for_records(
        self,
        *,
        entity_ids: list[str] | tuple[str, ...] = (),
        fact_ids: list[str] | tuple[str, ...] = (),
        event_ids: list[str] | tuple[str, ...] = (),
        arc_ids: list[str] | tuple[str, ...] = (),
        limit: int = 12,
    ) -> list[int]:
        """Follow typed memory links back to retained source turns.

        Earlier groups win when the limit cuts the list, so a lookup that reports an
        ended fact also returns the turns where it was made and ended.
        """
        found: list[int] = []

        def add(rows) -> None:
            for row in rows:
                if row[0] is None:
                    continue
                turn_id = int(row[0])
                if turn_id not in found:
                    found.append(turn_id)

        with self._connect() as db:
            entities = list(dict.fromkeys(entity_ids))
            if entities:
                for row in self._ended_facts(db, entities):
                    add([(row["source_turn_id"],), (row["ended_turn_id"],)])
            events = list(dict.fromkeys(event_ids))
            if events:
                marks = ",".join("?" for _ in events)
                add(db.execute(
                    f"SELECT turn_id FROM event_sources WHERE event_id IN ({marks})",
                    events,
                ))
            if entities:
                marks = ",".join("?" for _ in entities)
                add(db.execute(
                    f"""SELECT source_turn_id FROM facts
                        WHERE subject_id IN ({marks})
                        UNION
                        SELECT es.turn_id FROM event_sources es
                        JOIN event_entities ee ON ee.event_id = es.event_id
                        WHERE ee.entity_id IN ({marks})""",
                    [*entities, *entities],
                ))
            facts = list(dict.fromkeys(fact_ids))
            if facts:
                marks = ",".join("?" for _ in facts)
                add(db.execute(
                    f"SELECT source_turn_id FROM facts WHERE id IN ({marks})", facts
                ))
            arcs = list(dict.fromkeys(arc_ids))
            if arcs:
                marks = ",".join("?" for _ in arcs)
                add(db.execute(
                    f"""SELECT es.turn_id FROM event_sources es
                        JOIN arc_events ae ON ae.event_id = es.event_id
                        WHERE ae.arc_id IN ({marks})""",
                    arcs,
                ))
        return found[:limit]


COMPACTION_SYSTEM_PROMPT = """You turn older text RPG turns into durable story memory.

Return typed story events, supported facts, and useful hook changes. Do not continue the
story and do not invent anything.

Rules:
- Every source turn ID must appear in at least one event source.
- Return at most eight events. When there are more than eight source turns, combine
  related or uneventful turns into shared events instead of making one event per turn.
- Before responding, check that the union of all event source IDs contains every supplied
  source turn ID.
- For event sources, supply the turn ID and leave evidence empty. The engine attaches an
  exact retained excerpt itself.
- Use only entity and hook IDs listed in the supplied catalogues. Never make up an ID.
- Deadlines are not proof they were met. Compare them with accepted engine day/time;
  if the sources do not establish timely completion, do not say it was in time.
- If ALLOWED ENTITIES says none, return no facts. Do not use generic substitutes such as
  "world" or "player" as an ID. Events may still preserve what happened.
- A worker fact must describe something stated in its cited source. Supply its turn ID and
  leave evidence empty. The engine attaches an exact retained excerpt. Worker facts may
  be known or hinted, never hidden.
- Keep each fact limited to what that single cited turn supports. Split claims from
  different turns rather than adding later details to an earlier source. Player requests
  and narrator proposals are not proof of success; use the narration and accepted changes.
- Attribute testimony to its speaker. A false claim does not overturn an observed fact.
- Open a hook only for a clearly unresolved matter. Update an existing hook by its listed
  ID. Supply the supporting turn ID and leave evidence empty.
- `reinforce`, `resolve`, and `abandon` require a listed hook ID. If there is no matching
  hook, use `open` only if the matter remains unresolved at the end of the batch. Do not
  reopen a promise that these turns already show fulfilled.
- Give every event a unique temporary_id. Leave arc_ref null for a standalone event.
- Create a new arc only for a storyline likely to continue across several events. Events
  in one new arc must share a listed entity ID. Give the arc a short initial summary based
  only on the supplied source turns.
- Attach an event to an existing arc only when it shares a listed entity ID with that arc.
  The old arc summary is identification context, not source material. Do not rewrite it.
- Keep summaries factual and compact. Preserve outcomes, consequences, commitments,
  discoveries, surviving threats, moved items, and unresolved matters."""


def _compaction_source_text(turn: TurnRecord) -> str:
    """The exact source block shown to the worker and used for evidence checks."""
    return (
        f"SOURCE ID {turn.id}\n{turn.prompt_text()}\n"
        f"Narrator state proposal: "
        f"{json.dumps(turn.state_changes, ensure_ascii=False)}\n"
        f"Accepted engine delta: "
        f"{json.dumps(turn.accepted_changes, ensure_ascii=False)}"
    )


def _event_source_evidence(turn: TurnRecord) -> str:
    """Return a bounded exact excerpt without asking the model to copy one."""
    text = turn.narrative.strip() or turn.player_input.strip() or turn.prompt_text()
    return text[:500]


def _fallback_story_output(candidate: ArchiveCandidate) -> StoryMemoryOutput:
    """Build safe, searchable memory when the model fails three times."""
    per_turn = max(60, 1700 // max(1, len(candidate.turns)))
    lines = []
    for turn in candidate.turns:
        text = " ".join((turn.narrative or turn.player_input).split())
        if len(text) > per_turn:
            text = text[:per_turn - 3].rstrip() + "..."
        lines.append(f"Turn {turn.turn_number}: {text}")
    return StoryMemoryOutput(events=[StoryEventDraft(
        temporary_id="new:event-fallback-history",
        title=(
            f"Retained history, turns {candidate.turns[0].turn_number}-"
            f"{candidate.turns[-1].turn_number}"
        ),
        summary="\n".join(lines)[:2000],
        sources=[WorkerSourceLink(turn_id=turn.id) for turn in candidate.turns],
        covered_state_keys=[
            key for turn in candidate.turns for key in mandatory_state_keys(turn)
        ],
    )])


def mandatory_state_keys(turn: TurnRecord) -> list[str]:
    changes = turn.state_changes
    keys = []
    simple = (
        "location", "hp_delta", "coin_delta", "weather", "advance_days",
        "quest_added", "quest_updated", "advancement", "capability",
        "rumor_heard", "rumor_resolved", "condition", "condition_ended",
    )
    for name in simple:
        value = changes.get(name)
        if value not in (None, "", 0, [], {}):
            keys.append(f"turn:{turn.id}:{name}")
    inventory = changes.get("inventory") or {}
    if any(inventory.get(name) for name in inventory):
        keys.append(f"turn:{turn.id}:inventory")
    for npc in changes.get("npcs") or []:
        npc_id = npc.get("id") if isinstance(npc, dict) else None
        if npc_id:
            keys.append(f"turn:{turn.id}:npc:{npc_id}")
    if changes.get("combat_triggered") or turn.combat:
        keys.append(f"turn:{turn.id}:combat")
    durable_state = {
        "location", "day", "weather", "coin", "hp", "max_hp", "weapons",
        "armor", "consumables", "trinkets", "quests", "effects",
        "equipped_weapon", "equipped_armor", "visited_locations", "npcs",
        "location_types", "location_graph",
        "location_descriptions", "advancements", "pending_advancement",
        "capabilities", "conditions", "active_npc", "fronts", "rumors",
    }
    for name in sorted(durable_state & turn.accepted_changes.keys()):
        keys.append(f"turn:{turn.id}:accepted:{name}")
    return keys


def _worker_response_format(candidate: ArchiveCandidate) -> type[StoryMemoryOutput]:
    """Make supplied record IDs selectable values, not free-form copied strings."""
    # Leave room for the fixed action and visibility enum values in sibling fields.
    use_enum = len(candidate.entities) + len(candidate.hooks) + len(candidate.arcs) <= 990

    def choices(name, ids):
        if not use_enum:
            # Structured Outputs limits total enum choices. A closed string pattern
            # keeps the same membership constraint for a larger catalogue.
            return Annotated[str, Field(pattern="^(?:" + "|".join(map(re.escape, ids)) + ")$")]
        return Enum(name, {f"record_{i}": value for i, value in enumerate(ids)}, type=str)

    entity_ref = choices("WorkerEntityID", [e.id for e in candidate.entities]) if candidate.entities else str
    hook_ref = choices("WorkerHookID", [h.id for h in candidate.hooks]) if candidate.hooks else type(None)
    entity_link = create_model("BoundEventEntity", __base__=WorkerEventEntityLink,
                               entity_id=(entity_ref, ...))
    fact = create_model("BoundWorkerFact", __base__=WorkerFactDraft,
                        subject_id=(entity_ref, ...))
    new_hook = create_model("BoundNewHook", __base__=WorkerHookDraft,
                            action=(Literal["open"], ...), hook_id=(type(None), None),
                            title=(str, Field(min_length=1, max_length=200)),
                            anchor_entity_id=(entity_ref | None if candidate.entities else type(None), None))
    hook = new_hook
    if candidate.hooks:
        existing_hook = create_model("BoundExistingHook", __base__=WorkerHookDraft,
            action=(Literal["reinforce", "resolve", "abandon"], ...), hook_id=(hook_ref, ...),
            anchor_entity_id=(entity_ref | None if candidate.entities else type(None), None))
        hook = new_hook | existing_hook
    arc_ref = Annotated[str, Field(pattern=r"^new:arc-[a-z0-9][a-z0-9-]{0,57}$")]
    if candidate.arcs:
        arc_ref = arc_ref | choices("WorkerArcID", [a.id for a in candidate.arcs])
    event = create_model("BoundStoryEvent", __base__=StoryEventDraft,
                         entities=(list[entity_link], Field(default_factory=list,
                                   max_length=12 if candidate.entities else 0)),
                         arc_ref=(arc_ref | None, None))
    return create_model("BoundStoryMemory", __base__=StoryMemoryOutput,
                        events=(list[event], Field(min_length=1, max_length=8)),
                        facts=(list[fact], Field(default_factory=list,
                               max_length=24 if candidate.entities else 0)),
                        hooks=(list[hook], Field(default_factory=list, max_length=12)))


def _parse_worker(client, stats, label, **kwargs):
    started = time.perf_counter()
    try:
        completion = client.chat.completions.parse(**kwargs)
        if completion.choices[0].message.parsed is None:
            error = RuntimeError("memory worker returned no structured result")
            error.completion = completion
            raise error
    except Exception as error:
        if stats is not None:
            stats.record_error(error, model=kwargs["model"], player_input=label,
                               latency_ms=(time.perf_counter()-started)*1000)
        raise
    if stats is not None:
        usage = getattr(completion, "usage", None)
        input_tokens, output_tokens, cached_input_tokens = usage_counts(usage)
        stats.record(CallRecord(
            turn=-1,
            player_input=label,
            success=True,
            failure_type=None,
            retry_succeeded=False,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            latency_ms=(time.perf_counter() - started) * 1000,
            model=kwargs["model"],
            usage_available=usage is not None,
        ))
    return completion


def compact_candidate(
    client, candidate: ArchiveCandidate, model: str, session_stats=None
) -> StoryMemoryOutput:
    entities = "\n".join(
        f"- {entity.id} | {entity.kind} | {entity.name}"
        for entity in candidate.entities
    ) or "- none"
    hooks = "\n".join(
        f"- {hook.id} | {hook.status} | {hook.title} | "
        f"anchor {hook.anchor_id or 'none'} | opened source {hook.opened_turn_id} | "
        f"last updated source {hook.last_reinforced_turn_id} | {hook.summary}"
        for hook in candidate.hooks
    ) or "- none"
    arcs = "\n".join(
        f"- {arc.id} | {arc.title} | linked entities "
        f"{', '.join(arc.entity_ids)} | current summary: {arc.summary}"
        for arc in candidate.arcs
    ) or "- none"
    sources = "\n\n".join(
        _compaction_source_text(turn) for turn in candidate.turns
    )
    retry = (
        f"RETRY FEEDBACK\nThe previous attempt failed with this error:\n"
        f"{candidate.previous_error}\nCorrect that error in this response.\n\n"
        if candidate.previous_error else ""
    )
    source = (
        retry + f"ALLOWED ENTITIES\n{entities}\n\n"
        f"OPEN OR DORMANT HOOKS\n{hooks}\n\n"
        f"RELATED OPEN ARCS\n{arcs}\n\n"
        f"SOURCE TURNS\n{sources}"
    )
    completion = _parse_worker(client, session_stats, "[story-memory]",
        model=model,
        max_completion_tokens=6000,
        messages=[
            {"role": "system", "content": COMPACTION_SYSTEM_PROMPT},
            {"role": "user", "content": source},
        ],
        response_format=_worker_response_format(candidate),
        **reasoning_kwargs(STORY_REASONING_EFFORT),
    )
    result = completion.choices[0].message.parsed
    return StoryMemoryOutput.model_validate(result.model_dump(mode="json"))


ARC_SUMMARY_SYSTEM_PROMPT = """Refresh one story-arc summary from its ordered events
and exact source turns. Do not continue the story and do not invent anything. Ignore
any previous arc summary. Preserve the important outcomes, commitments, discoveries,
surviving threats, and unresolved matters. Return every supplied event ID and source
turn ID in the coverage fields. Keep the summary compact and factual."""


def refresh_arc_candidate(
    client, candidate: ArcRefreshCandidate, model: str, session_stats=None
) -> ArcSummaryOutput:
    events = "\n".join(
        f"- {event.id} | position {event.position} | {event.title}: "
        f"{event.summary} | source IDs {', '.join(map(str, event.source_turn_ids))}"
        for event in candidate.events
    )
    sources = "\n\n".join(
        _compaction_source_text(turn) for turn in candidate.turns
    )
    source = (
        f"ARC\n{candidate.arc_id} | {candidate.title}\n\n"
        f"ORDERED EVENTS\n{events}\n\n"
        f"EXACT SOURCE TURNS\n{sources}"
    )
    completion = _parse_worker(client, session_stats, "[arc-summary]",
        model=model,
        max_completion_tokens=1000,
        messages=[
            {"role": "system", "content": ARC_SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": source},
        ],
        response_format=ArcSummaryOutput,
        **reasoning_kwargs("none"),
    )
    return completion.choices[0].message.parsed


class CompactionWorker:
    """One bounded background compactor. It never writes campaign data itself."""

    def __init__(
        self,
        compact: Callable[
            [ArchiveCandidate | ArcRefreshCandidate | WorldReviewCandidate],
            StoryMemoryOutput | ArcSummaryOutput | WorldReviewOutput,
        ],
    ):
        self._compact = compact
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="memory")
        self._future: Future[CompactionProposal] | None = None
        self._lock = threading.Lock()

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._future is not None

    def submit(self, candidate: ArchiveCandidate | ArcRefreshCandidate | WorldReviewCandidate) -> bool:
        with self._lock:
            if self._future is not None:
                return False
            self._future = self._executor.submit(self._run, candidate)
            return True

    def _run(
        self, candidate: ArchiveCandidate | ArcRefreshCandidate | WorldReviewCandidate
    ) -> CompactionProposal:
        try:
            return CompactionProposal(candidate, self._compact(candidate))
        except Exception as exc:
            return CompactionProposal(candidate, None, str(exc))

    def drain(self) -> list[CompactionProposal]:
        with self._lock:
            future = self._future
            if future is None or not future.done():
                return []
            self._future = None
        if future.cancelled():
            return []
        return [future.result()]

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


def format_recent_transcript(turns: list[TurnRecord]) -> list[str]:
    """One chronological transcript, oldest first, as blocks the packet can trim.

    Every supplied turn is offered. The store hands over exactly the turns that
    have not been archived, including any batch a background worker has queued but
    not yet covered. Those pending turns stay visible so a
    slow worker cannot open a hole in the campaign's memory. The token budget,
    not a fixed count, decides how many of them actually fit.
    """
    return [turn.prompt_text() for turn in turns]
