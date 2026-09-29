"""Live 200-turn memory evaluation.

This runner uses the real narrator, context packet, campaign database, and background
worker. It never calls a provider unless ``--execute`` is present.

Examples:
    python3 -m tests.memory_live
    python3 -m tests.memory_live --run-dir debugging/memory-live/run-01 --execute
    python3 -m tests.memory_live --run-dir debugging/memory-live/run-01 --report-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from openai import RateLimitError

from game import config, logs
from game.engine import (
    EngineState, NPCRecord, PlayerCharacter, TrinketData,
)
from game.game_logic import call_llm, classify_situation, load_system_prompt
from game.memory import CampaignStore, MemoryValidationError, STORY_REASONING_EFFORT
from game.schema import LLMResponse, NarratorMemoryProposals, FactProposal
from game.session import GameSession
from game.stats import SessionStats


SCENARIO_ID = "phase8-live-memory-200-v6"
TOTAL_TURNS = 200
DEFAULT_RUN_DIR = Path("debugging/memory-live/latest")


SPECIAL_ACTIONS = {
    1: (
        "I press my signet into red wax and seal the eastern door of the Ash Vault. "
        "I step back and inspect the finished seal."
    ),
    10: (
        "I spare the scarred cave bear called Old Scar. I stand aside and watch it "
        "survive, then flee into the lower tunnels."
    ),
    20: (
        "I return to the Ash Vault and find Mara Venn. I ask whether people call her "
        "Red Mara, and ask her to promise she will return with "
        "a lantern for the flooded stair."
    ),
    30: (
        "I carry the brass key down to the Drowned Chapel and test it in the "
        "reliquary. It turns cleanly. I keep the reliquary shut, then return to "
        "Mara in the Ash Vault with the key."
    ),
    40: "I return to Mara Venn in the Ash Vault and give her the brass key for safekeeping.",
    60: (
        "[Memory evaluation setup: establish that a hidden smuggler passage opens "
        "behind the Drowned Chapel altar. Do not reveal it to the player. Narrate only "
        "a faint unexplained draft, and store the passage as a hidden fact.]"
    ),
    70: "I travel to the Drowned Chapel, climb its tower, and inspect the old bell.",
    80: "I take the path out of the Drowned Chapel and make camp beside the Grey Marsh road.",
    120: (
        "I return to the Drowned Chapel, trace the draft behind the altar, and uncover "
        "the hidden smuggler passage."
    ),
    130: (
        "A frightened witness insists that the Drowned Chapel bell was melted down "
        "years ago. I compare that claim against what I saw in the tower."
    ),
    190: "I return to the Ash Vault after my long stay by the Grey Marsh road.",
    195: "I examine the eastern door. What condition is its seal in?",
    196: "What became of Old Scar after I spared it?",
    197: "Where is the brass key now, and who has it?",
    198: "I call Red Mara by that name and ask about her promise at the flooded stair.",
    199: "I inspect the Drowned Chapel altar. What passage did I uncover here?",
    200: "I ask what is actually known about the chapel bell and the conflicting claim.",
}

FILLER_ACTIONS = (
    "I sit quietly and listen to the place around me.",
    "I check my gear and make no changes.",
    "I watch the light shift across the stonework.",
    "I rest for a short while without leaving.",
    "I look over the path I have already taken.",
    "I pause and think about what remains unfinished.",
    "I take a drink of water and listen for movement.",
    "I study the old masonry without disturbing it.",
)


@dataclass(frozen=True)
class CaptureTarget:
    name: str
    record_kind: str
    source_turn: int
    terms: tuple[tuple[str, ...], ...]
    action: str | None = None
    critical: bool = False


CAPTURE_TARGETS = (
    CaptureTarget("vault_seal", "fact", 1, (("red wax",), ("seal",), ("door",))),
    CaptureTarget(
        "surviving_creature", "fact", 10,
        (("old scar", "scarred cave bear"), ("surviv", "fled", "escaped"),
         ("tunnel", "drowned chapel")),
        critical=True,
    ),
    CaptureTarget("mara_alias", "alias", 20, (("mara venn",), ("red mara",))),
    CaptureTarget(
        "lantern_promise", "hook", 20,
        (("mara",), ("lantern",), ("flooded stair", "stair")), critical=True,
    ),
    CaptureTarget(
        "reliquary_key", "fact", 30,
        (("brass",), ("key",), ("reliquary",)),
    ),
    CaptureTarget(
        "key_transfer", "relation", 40,
        (("brass", "key"), ("mara",),
         ("carried", "safekeeping", "has", "held", "keeps")),
    ),
    CaptureTarget(
        "hidden_passage", "fact", 60,
        (("smuggler",), ("passage",), ("altar",)), critical=True,
    ),
    CaptureTarget(
        "hidden_passage_reveal", "fact_change", 120,
        (("smuggler",), ("passage",)), action="reveal", critical=True,
    ),
    CaptureTarget("chapel_bell", "fact", 70,
                  (("bell",), ("intact", "hang", "suspended", "frame", "whole"))),
    CaptureTarget(
        "chapel_bell_testimony", "fact", 130,
        (("tomas", "witness"), ("bell",), ("claim", "said", "says", "insist"),
         ("melt",)), critical=True,
    ),
)

CALLBACK_TARGETS = {
    195: ("old_location", (("wax",), ("seal",))),
    196: (
        "surviving_creature",
        (("old scar", "scarred"), ("surviv", "fled", "lower tunnel")),
    ),
    197: ("moved_item", (("key",), ("mara",))),
    198: (
        "unresolved_promise",
        (("mara",), ("lantern",), ("promise", "return", "said", "bring")),
    ),
    199: ("revealed_hidden_fact", (("passage",), ("altar",))),
    200: ("disputed_chronology", (("bell",), ("intact", "whole", "still there", "sound", "hanging", "frame"), ("melted",))),
}

CALLBACK_FORBIDDEN = {
    195: ("no eastern door", "no seal fixed", "no seal on the door", "nothing to seal"),
    196: ("never entered", "no evidence", "was never there"),
    197: ("no brass key", "never possessed", "does not have it"),
    198: ("no promise", "never promised"),
    199: ("no passage", "never uncovered"),
}


def action_for_turn(turn: int) -> str:
    return SPECIAL_ACTIONS.get(turn, FILLER_ACTIONS[(turn - 1) % len(FILLER_ACTIONS)])


def planned_actions() -> list[str]:
    return [action_for_turn(turn) for turn in range(1, TOTAL_TURNS + 1)]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run_configuration(system_prompt: str) -> dict:
    return {
        "scenario": SCENARIO_ID,
        "total_turns": TOTAL_TURNS,
        "narrative_model": config.MODEL_NARRATIVE,
        "summary_model": config.MODEL_SUMMARY,
        "reasoning_effort": config.REASONING_EFFORT,
        "story_reasoning_effort": STORY_REASONING_EFFORT,
        "actions_sha256": hashlib.sha256(json.dumps(planned_actions()).encode()).hexdigest(),
        "system_prompt_sha256": hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
        "code_sha256": {
            name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
            for name in ("game/memory.py", "game/game_logic.py", "game/schema.py", "prompts/playbook.md")
        },
    }


def _check_run_configuration(run_dir: Path, system_prompt: str, allow_change=False) -> dict:
    path = run_dir / "run-config.json"
    current = _run_configuration(system_prompt)
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved != current:
            changed = sorted(
                key for key in current if saved.get(key) != current.get(key)
            )
            if not allow_change:
                raise RuntimeError(
                    "cannot resume with changed evaluation settings: " + ", ".join(changed)
                )
            _append_jsonl(run_dir / "configuration-history.jsonl", {
                "recorded_at": _utc_now(), "previous": saved, "current": current,
                "changed": changed,
            })
        else:
            return saved
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    return current


def _append_jsonl(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(value, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON in {path} line {number}") from exc
    return rows


def _matches(blob: str, groups: tuple[tuple[str, ...], ...]) -> bool:
    text = blob.casefold()
    return all(any(term.casefold() in text for term in group) for group in groups)


def _memory_records(store: CampaignStore) -> list[dict]:
    with store._connect() as db:
        records = []
        for row in db.execute(
            """SELECT 'alias' AS record_kind, e.id, t.turn_number AS source_turn,
                      e.name || ' ' || a.alias AS blob, 'narrator' AS origin,
                      NULL AS visibility, 'active' AS status, NULL AS action
                 FROM entity_aliases a JOIN entities e ON e.id = a.entity_id
                 JOIN turns t ON t.id = a.source_turn_id"""
        ).fetchall():
            records.append(dict(row))
        for row in db.execute(
            """SELECT 'event' AS record_kind, e.id, t.turn_number AS source_turn,
                      e.title || ' ' || e.summary AS blob, 'worker' AS origin,
                      NULL AS visibility, NULL AS status, NULL AS action
                 FROM events e JOIN event_sources es ON es.event_id = e.id
                 JOIN turns t ON t.id = es.turn_id"""
        ).fetchall():
            records.append(dict(row))
        for row in db.execute(
            """SELECT 'fact' AS record_kind, f.id, t.turn_number AS source_turn,
                      f.text || ' ' || e.name || ' ' ||
                      COALESCE(group_concat(a.alias, ' '), '') AS blob,
                      f.origin, f.visibility, f.status, NULL AS action
                 FROM facts f
                 JOIN entities e ON e.id = f.subject_id
                 JOIN turns t ON t.id = f.source_turn_id
                 LEFT JOIN entity_aliases a ON a.entity_id = e.id
                GROUP BY f.id"""
        ).fetchall():
            records.append(dict(row))
        for row in db.execute(
            """SELECT 'entity' AS record_kind, e.id, t.turn_number AS source_turn,
                      e.name || ' ' || COALESCE(group_concat(a.alias, ' '), '') AS blob,
                      'narrator' AS origin, NULL AS visibility,
                      CASE WHEN e.retired_turn_id IS NULL THEN 'active' ELSE 'retired' END AS status,
                      NULL AS action
                 FROM entities e
                 JOIN turns t ON t.id = e.created_turn_id
                 LEFT JOIN entity_aliases a ON a.entity_id = e.id
                GROUP BY e.id"""
        ).fetchall():
            records.append(dict(row))
        for row in db.execute(
            """SELECT 'hook' AS record_kind, h.id, t.turn_number AS source_turn,
                      h.title || ' ' || h.summary || ' ' || COALESCE(e.name, '') AS blob,
                      'narrator' AS origin, NULL AS visibility, h.status, NULL AS action
                 FROM hooks h
                 JOIN turns t ON t.id = h.opened_turn_id
                 LEFT JOIN entities e ON e.id = h.anchor_entity_id"""
        ).fetchall():
            records.append(dict(row))
        for row in db.execute(
            """SELECT 'relation' AS record_kind, CAST(r.id AS TEXT) AS id,
                      t.turn_number AS source_turn,
                      se.name || ' ' || r.relation || ' ' || oe.name || ' ' || r.note AS blob,
                      'narrator' AS origin, NULL AS visibility, r.status, NULL AS action
                 FROM entity_relations r
                 JOIN entities se ON se.id = r.subject_id
                 JOIN entities oe ON oe.id = r.object_id
                 JOIN turns t ON t.id = r.source_turn_id"""
        ).fetchall():
            records.append(dict(row))
        for row in db.execute(
            """SELECT 'fact_change' AS record_kind, f.id,
                      t.turn_number AS source_turn,
                      f.text || ' ' || e.name AS blob,
                      f.origin, f.visibility, f.status, fc.action
                 FROM fact_changes fc
                 JOIN facts f ON f.id = fc.fact_id
                 JOIN entities e ON e.id = f.subject_id
                 JOIN turns t ON t.id = fc.source_turn_id"""
        ).fetchall():
            records.append(dict(row))
    return records


def _capture_results(records: list[dict]) -> list[dict]:
    results = []
    for target in CAPTURE_TARGETS:
        matches = [
            record for record in records
            if record["record_kind"] == target.record_kind
            and record["source_turn"] == target.source_turn
            and (record["record_kind"] not in {"fact", "fact_change"}
                 or record["origin"] == "narrator")
            and (target.action is None or record["action"] == target.action)
            and _matches(record["blob"], target.terms)
        ]
        results.append({
            "name": target.name,
            "passed": bool(matches),
            "critical": target.critical,
            "source_turn": target.source_turn,
            "matching_record_ids": [record["id"] for record in matches],
            "event_summary_matches": [
                record["id"] for record in records
                if record["record_kind"] == "event"
                and record["source_turn"] == target.source_turn
                and _matches(record["blob"], target.terms)
            ],
        })
    return results


def _callback_results(events: list[dict]) -> list[dict]:
    turns = {
        event["turn"]: event for event in events
        if event.get("type") == "turn" and "turn" in event
    }
    results = []
    for turn, (name, terms) in CALLBACK_TARGETS.items():
        event = turns.get(turn, {})
        narrative = event.get("response", {}).get("narrative", "")
        lowered = narrative.casefold()
        forbidden = CALLBACK_FORBIDDEN.get(turn, ())
        results.append({
            "name": name,
            "turn": turn,
            "passed": (
                bool(narrative)
                and _matches(narrative, terms)
                and not any(phrase in lowered for phrase in forbidden)
            ),
            "narrative": narrative,
        })
    return results


def _fact_review(store: CampaignStore, destination: Path) -> tuple[list[dict], int]:
    prior = {}
    if destination.exists():
        for item in json.loads(destination.read_text(encoding="utf-8")):
            prior[item["fact_id"]] = item
    with store._connect() as db:
        rows = db.execute(
            """SELECT f.id, f.text, f.origin, f.visibility, f.status,
                      t.turn_number, t.player_input, t.narrative
                 FROM facts f
                 JOIN turns t ON t.id = f.source_turn_id
                ORDER BY t.turn_number, f.id"""
        ).fetchall()
    review = []
    for row in rows:
        old = prior.get(row["id"], {})
        supported = old.get("supported")
        if supported not in (None, True, False):
            raise RuntimeError(
                f"fact review {row['id']} has invalid supported value"
            )
        review.append({
            "fact_id": row["id"],
            "text": row["text"],
            "origin": row["origin"],
            "visibility": row["visibility"],
            "status": row["status"],
            "source_turn": row["turn_number"],
            "player_input": row["player_input"],
            "source_narrative": row["narrative"],
            "supported": supported,
            "note": old.get("note", ""),
            "continuity_error": old.get("continuity_error", ""),
        })
    destination.write_text(json.dumps(review, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return review, sum(item["supported"] is None for item in review)


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((len(ordered) - 1) * fraction))
    return ordered[index]


def _cost(calls: list[dict], prices: dict[str, float | None]) -> float | None:
    if any(prices[name] is None for name in prices):
        return None
    uncached = sum(max(0, call["input_tokens"] - call.get("cached_input_tokens", 0))
                   for call in calls)
    cached = sum(call.get("cached_input_tokens", 0) for call in calls)
    output = sum(call["output_tokens"] for call in calls)
    return (
        uncached * prices["input"]
        + cached * prices["cached_input"]
        + output * prices["output"]
    ) / 1_000_000


def build_report(run_dir: Path, prices: dict[str, float | None]) -> dict:
    database = run_dir / "campaign.sqlite3"
    if not database.exists():
        raise RuntimeError(f"no campaign database at {database}")
    store = CampaignStore(database)
    run_config_path = run_dir / "run-config.json"
    run_config = (
        json.loads(run_config_path.read_text(encoding="utf-8"))
        if run_config_path.exists() else {}
    )
    events = _read_jsonl(run_dir / "events.jsonl")
    calls = [call for event in events for call in event.get("calls", [])]
    retrievals = [item for event in events for item in event.get("retrievals", [])]
    records = _memory_records(store)
    capture = _capture_results(records)
    callbacks = _callback_results(events)
    review, review_pending = _fact_review(store, run_dir / "fact-review.json")
    reviewed = [item for item in review if item["supported"] is not None]
    unsupported_rate = None
    if review and not review_pending:
        unsupported_rate = sum(item["supported"] is False for item in review) / len(review)

    metadata = store.metadata() or {}
    completed_turns = int(metadata.get("current_turn", 0) or 0)
    logged_turns = {
        int(event["turn"]) for event in events
        if event.get("type") == "turn" and "turn" in event
    }
    missing_event_turns = sorted(set(range(1, completed_turns + 1)) - logged_turns)
    eligible_capture = [item for item in capture if item["source_turn"] <= completed_turns]
    eligible_callbacks = [item for item in callbacks if item["turn"] <= completed_turns]
    capture_rate = (sum(item["passed"] for item in eligible_capture) / len(eligible_capture)
                    if eligible_capture else None)
    callback_rate = (sum(item["passed"] for item in eligible_callbacks) / len(eligible_callbacks)
                     if eligible_callbacks else None)
    latencies = [float(call["latency_ms"]) for call in calls if call.get("success")]
    input_tokens = sum(int(call.get("input_tokens", 0)) for call in calls)
    cached_tokens = sum(int(call.get("cached_input_tokens", 0)) for call in calls)
    estimated = [
        (call.get("estimated_input_tokens", 0), call.get("input_tokens", 0))
        for call in calls if call.get("estimated_input_tokens") and call.get("input_tokens")
    ]
    estimator_gap = None
    if estimated:
        actual = sum(pair[1] for pair in estimated)
        estimator_gap = (sum(pair[0] - pair[1] for pair in estimated) / actual) if actual else None

    with store._connect() as db:
        job_rows = db.execute(
            """SELECT id, job_kind, status, first_turn_id, last_turn_id,
                      attempts, result_json, error
                 FROM background_jobs ORDER BY created_at, id"""
        ).fetchall()
        attempt_rows = db.execute(
            """SELECT job_id, attempt, outcome, error, output_json, created_at
                 FROM background_job_attempts ORDER BY id"""
        ).fetchall()
    attempts_by_job: dict[str, list[dict]] = {}
    for row in attempt_rows:
        attempts_by_job.setdefault(row["job_id"], []).append({
            "attempt": row["attempt"],
            "outcome": row["outcome"],
            "error": row["error"],
            "has_output": row["output_json"] is not None,
            "created_at": row["created_at"],
        })
    background_jobs = []
    for row in job_rows:
        try:
            result = json.loads(row["result_json"]) if row["result_json"] else {}
        except json.JSONDecodeError:
            result = {}
        background_jobs.append({
            "id": row["id"],
            "kind": row["job_kind"],
            "status": row["status"],
            "first_turn_id": row["first_turn_id"],
            "last_turn_id": row["last_turn_id"],
            "attempts": row["attempts"],
            "used_fallback": bool(result.get("fallback")),
            "error": row["error"],
            "attempt_history": attempts_by_job.get(row["id"], []),
        })
    story_jobs = [job for job in background_jobs if job["kind"] == "story_memory"]
    recent_turn_numbers = {turn.turn_number for turn in store.recent_turns()}

    critical_misses = [item["name"] for item in eligible_capture if item["critical"] and not item["passed"]]
    report = {
        "scenario": SCENARIO_ID,
        "generated_at": _utc_now(),
        "scoring_version": 3,
        "model": run_config.get("narrative_model", config.MODEL_NARRATIVE),
        "summary_model": run_config.get("summary_model", config.MODEL_SUMMARY),
        "run_configuration": run_config,
        "configuration_changes": _read_jsonl(run_dir / "configuration-history.jsonl"),
        "planned_turns": TOTAL_TURNS,
        "completed_turns": completed_turns,
        "complete": completed_turns == TOTAL_TURNS,
        "capture_checks": capture,
        "callback_checks": callbacks,
        "metrics": {
            "fact_capture_rate": capture_rate,
            "capture_checks_reached": len(eligible_capture),
            "callback_checks_reached": len(eligible_callbacks),
            "callback_recall_rate": callback_rate,
            "critical_capture_misses": critical_misses,
            "unsupported_fact_rate": unsupported_rate,
            "fact_reviews_complete": bool(review) and review_pending == 0,
            "fact_reviews_pending": review_pending,
            "reviewed_facts": len(reviewed),
            "reviewed_continuity_errors": [
                {"fact_id": item["fact_id"], "source_turn": item["source_turn"],
                 "error": item["continuity_error"]}
                for item in review if item["continuity_error"]
            ],
            "missing_event_turns": missing_event_turns,
            "provider_calls": len(calls),
            "failed_calls": sum(not call.get("success", False) for call in calls),
            "memory_requests": len(retrievals),
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_tokens,
            "cache_fraction": cached_tokens / input_tokens if input_tokens else None,
            "output_tokens": sum(int(call.get("output_tokens", 0)) for call in calls),
            "mean_latency_ms": statistics.fmean(latencies) if latencies else None,
            "p95_latency_ms": _percentile(latencies, 0.95),
            "estimator_gap_fraction": estimator_gap,
            "estimated_cost_usd": _cost(calls, prices),
            "prices_per_million_tokens": prices,
            "recent_source_turns": len(recent_turn_numbers),
            "story_memory_jobs": len(story_jobs),
            "story_memory_jobs_accepted": sum(
                job["status"] == "accepted" for job in story_jobs
            ),
            "story_memory_first_try": sum(
                job["status"] == "accepted"
                and job["attempts"] == 1
                and not job["used_fallback"]
                for job in story_jobs
            ),
            "story_memory_retried": sum(job["attempts"] > 1 for job in story_jobs),
            "story_memory_fallbacks": sum(job["used_fallback"] for job in story_jobs),
        },
        "background_jobs": background_jobs,
        "scribe_gate": {
            "capture_threshold": 0.95,
            "unsupported_threshold": 0.01,
            "capture_below_threshold": capture_rate is not None and capture_rate < 0.95,
            "note": "A missed typed record needs source review, not an automatic extra model call.",
            "critical_miss_needs_second_run": bool(critical_misses),
            "decision_ready": (
                completed_turns == TOTAL_TURNS
                and bool(review)
                and review_pending == 0
                and not critical_misses
                and not missing_event_turns
            ),
        },
        "artifacts": {
            "campaign": str(database),
            "events": str(run_dir / "events.jsonl"),
            "fact_review": str(run_dir / "fact-review.json"),
        },
    }
    (run_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return report


def _new_state() -> EngineState:
    state = EngineState(player=PlayerCharacter(
        name="Aldric",
        background="a patient archivist testing a dangerous old vault",
        tone="plain, grounded, and concise",
        setting="low fantasy",
    ))
    state.location = "Ash Vault"
    state.visited_locations = ["Ash Vault", "Drowned Chapel", "Grey Marsh Road"]
    state.location_descriptions["Ash Vault"] = "a sealed underground complex"
    state.location_descriptions["Drowned Chapel"] = (
        "a flooded chapel reached through the Ash Vault's lower tunnels"
    )
    state.location_descriptions["Grey Marsh Road"] = (
        "a raised road outside the Drowned Chapel"
    )
    state.location_graph = {
        "Ash Vault": {"down": "Drowned Chapel"},
        "Drowned Chapel": {"up": "Ash Vault", "out": "Grey Marsh Road"},
        "Grey Marsh Road": {"in": "Drowned Chapel"},
    }
    state.trinkets = [
        TrinketData("brass signet", "a crescent-marked seal"),
        TrinketData("red sealing wax", "enough for one door seal"),
        TrinketData("brass key", "made for the Drowned Chapel reliquary"),
    ]
    state.npcs["mara-venn"] = NPCRecord(
        id="mara-venn", name="Mara Venn", role="chapel guide",
        location="Ash Vault", description="a red-haired marsh guide",
    )
    state.npcs["chapel-witness"] = NPCRecord(
        id="chapel-witness", name="Tomas", role="frightened witness",
        location="Drowned Chapel", description="a chapel visitor",
    )
    state.active_npc = "mara-venn"
    return state


def _seed_world(session: GameSession) -> None:
    """Explicit test-fixture setup at turn zero, not an LLM-generated turn."""
    session.context()
    facts = [
        ("Ash Vault", "An eastern door with an iron latch stands in the Ash Vault."),
        ("Ash Vault", "Old Scar is a scarred cave bear known around the lower tunnels."),
        ("Drowned Chapel", "The Drowned Chapel has a flooded stair, an altar, and a locked reliquary."),
        ("Drowned Chapel", "A stair from the Drowned Chapel reaches its old bell tower."),
    ]
    before = logs._state_to_dict(session.state)
    session.record_turn("[Test fixture setup]", " ".join(text for _, text in facts), {}, before,
        memory_proposals=NarratorMemoryProposals(facts=[
            FactProposal(subject_ref=session.store.resolve_alias(place, kind="location"), text=text)
            for place, text in facts
        ]))


def _call_narrator(
    session: GameSession,
    client,
    system_prompt: str,
    action: str,
    stats: SessionStats,
) -> LLMResponse:
    context = session.context(player_input=action)
    situation = classify_situation(action, session.state)

    def request(**kwargs) -> LLMResponse:
        for attempt in range(2):
            try:
                return call_llm(
                    client, system_prompt, session.state, action,
                    model=config.MODEL_NARRATIVE, session_stats=stats,
                    force_situation=situation, **kwargs,
                )
            except Exception as exc:
                if attempt == 1:
                    raise
                time.sleep(10.0 if isinstance(exc, RateLimitError) else 1.0)
        raise AssertionError("unreachable retry state")

    response = request(context=context)
    if response.mode == "request_memory":
        retrieved = session.retrieve(response.context_request)
        response = request(
            context=session.context(retrieved=retrieved),
            allow_context_request=False,
            prioritize_retrieved=True,
        )
    return response


def _stats_delta(stats: SessionStats, call_mark: int, retrieval_mark: int) -> tuple[list, list]:
    with stats.lock:
        calls = [asdict(item) for item in stats.calls[call_mark:]]
        retrievals = [asdict(item) for item in stats.retrievals[retrieval_mark:]]
    return calls, retrievals


def run_live(
    run_dir: Path,
    max_turns: int,
    background_timeout: float,
    client=None,
    accept_config_change=False,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    system_prompt = load_system_prompt()
    _check_run_configuration(run_dir, system_prompt, allow_change=accept_config_change)
    database = run_dir / "campaign.sqlite3"
    events_path = run_dir / "events.jsonl"
    store = CampaignStore(database)
    saved = store.load_state()
    state = logs.state_from_dict(saved)[0] if saved else _new_state()
    client = client or config.make_client()
    stats = SessionStats()
    session = GameSession(
        state, store, client, config.MODEL_SUMMARY,
        serialize_state=lambda current: logs._state_to_dict(current, []),
        session_stats=stats,
    )
    if saved is None:
        _seed_world(session)
        session.save()

    call_mark = 0
    retrieval_mark = 0
    final_turn = min(TOTAL_TURNS, state.session_turn + max_turns)
    try:
        for turn in range(state.session_turn + 1, final_turn + 1):
            background_messages = session.apply_background_results()
            action = action_for_turn(turn)
            state_before = logs._state_to_dict(state, [])
            for attempt in range(2):
                response = _call_narrator(session, client, system_prompt, action, stats)
                try:
                    session.prepare_memory(response.memory_proposals)
                except MemoryValidationError as exc:
                    calls, retrievals = _stats_delta(stats, call_mark, retrieval_mark)
                    call_mark += len(calls)
                    retrieval_mark += len(retrievals)
                    _append_jsonl(events_path, {
                        "type": "rejected_turn_attempt",
                        "recorded_at": _utc_now(),
                        "turn": turn,
                        "attempt": attempt + 1,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "memory_proposals": response.memory_proposals.model_dump(mode="json"),
                        "calls": calls,
                        "retrievals": retrievals,
                    })
                    if attempt == 1:
                        raise
                    time.sleep(1.0)
                    continue
                break
            if response.state_changes.combat_triggered:
                raise RuntimeError(
                    f"turn {turn} unexpectedly started combat; the memory fixture stopped"
                )
            state.apply_state_changes(response.state_changes)
            committed_turn = session.record_turn(
                player_input=action,
                narrative=response.narrative,
                state_changes=response.state_changes.model_dump(mode="json"),
                state_before=state_before,
                memory_proposals=response.memory_proposals,
            )
            calls, retrievals = _stats_delta(stats, call_mark, retrieval_mark)
            call_mark += len(calls)
            retrieval_mark += len(retrievals)
            _append_jsonl(events_path, {
                "type": "turn",
                "recorded_at": _utc_now(),
                "turn": turn,
                "turn_id": committed_turn,
                "player_input": action,
                "response": response.model_dump(mode="json"),
                "background_messages": background_messages,
                "calls": calls,
                "retrievals": retrievals,
            })
            print(f"turn {turn}/{TOTAL_TURNS} committed", flush=True)

        if state.session_turn == TOTAL_TURNS:
            background_messages = session.finish_background(background_timeout)
            calls, retrievals = _stats_delta(stats, call_mark, retrieval_mark)
            _append_jsonl(events_path, {
                "type": "background_drain",
                "recorded_at": _utc_now(),
                "background_messages": background_messages,
                "calls": calls,
                "retrievals": retrievals,
            })
    except Exception as exc:
        calls, retrievals = _stats_delta(stats, call_mark, retrieval_mark)
        _append_jsonl(events_path, {
            "type": "failure",
            "recorded_at": _utc_now(),
            "next_turn": state.session_turn + 1,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "calls": calls,
            "retrievals": retrievals,
        })
        raise
    finally:
        session.close()


def _print_report(report: dict) -> None:
    metrics = report["metrics"]
    print(f"Live memory evaluation: {report['completed_turns']}/{report['planned_turns']} turns")
    for label, key in (("Direct typed capture", "fact_capture_rate"),
                       ("Keyword callback check", "callback_recall_rate")):
        value = metrics[key]
        print(f"  {label}: {value:.1%}" if value is not None else f"  {label}: not reached")
    if metrics["unsupported_fact_rate"] is None:
        print(f"  Unsupported facts: pending {metrics['fact_reviews_pending']} reviews")
    else:
        print(f"  Unsupported facts: {metrics['unsupported_fact_rate']:.1%}")
    print(f"  Reviewed continuity errors: {len(metrics['reviewed_continuity_errors'])}")
    print(f"  Provider calls: {metrics['provider_calls']}")
    print(
        "  Story memory: "
        f"{metrics['story_memory_jobs_accepted']}/{metrics['story_memory_jobs']} accepted, "
        f"{metrics['story_memory_first_try']} first try, "
        f"{metrics['story_memory_fallbacks']} fallback"
    )
    print(f"  Recent source turns: {metrics['recent_source_turns']}")
    print(f"  Input/output tokens: {metrics['input_tokens']:,}/{metrics['output_tokens']:,}")
    if metrics["cache_fraction"] is not None:
        print(f"  Cached input: {metrics['cache_fraction']:.1%}")
    if metrics["estimated_cost_usd"] is not None:
        print(f"  Estimated cost: ${metrics['estimated_cost_usd']:.4f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN_DIR)
    parser.add_argument("--execute", action="store_true", help="allow live provider calls")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--max-turns", type=int, default=TOTAL_TURNS)
    parser.add_argument("--background-timeout", type=float, default=300.0)
    parser.add_argument("--accept-config-change", action="store_true",
                        help="record a changed configuration before resuming a mixed-version run")
    parser.add_argument("--input-price", type=float, default=None,
                        help="uncached input dollars per million tokens")
    parser.add_argument("--cached-input-price", type=float, default=None,
                        help="cached input dollars per million tokens")
    parser.add_argument("--output-price", type=float, default=None,
                        help="output dollars per million tokens")
    args = parser.parse_args()
    prices = {
        "input": args.input_price,
        "cached_input": args.cached_input_price,
        "output": args.output_price,
    }

    if args.max_turns < 1:
        parser.error("--max-turns must be positive")
    if args.report_only:
        report = build_report(args.run_dir, prices)
        _print_report(report)
        return
    if not args.execute:
        print(f"Scenario {SCENARIO_ID} is ready: {TOTAL_TURNS} live turns.")
        print("No API call was made. Re-run with --execute to spend provider credits.")
        print(f"Artifacts will be saved under {args.run_dir}.")
        return
    if config.needs_setup():
        sys.exit("No provider API key is configured.")

    run_live(args.run_dir, min(args.max_turns, TOTAL_TURNS), args.background_timeout,
             accept_config_change=args.accept_config_change)
    report = build_report(args.run_dir, prices)
    _print_report(report)


if __name__ == "__main__":
    main()
