"""Repeatable 200-turn evaluation for the campaign-memory architecture.

This is narrower than the deferred headless gameplay runner. It makes no API calls.
Instead, it drives the real CampaignStore, deterministic worker acceptance, retrieval,
reload, and packet assembly with labeled facts and callbacks.

Run from the project root:
    python3 -m tests.memory_longplay
    python3 -m tests.memory_longplay --json
"""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path

from game.engine import EngineState, PlayerCharacter
from game.game_logic import (
    _RESPONSE_SCHEMA_TEXT,
    build_prompt_sections,
    load_system_prompt,
)
from game.memory import (
    ArchiveCandidate,
    CampaignStore,
    CompactionProposal,
    StoryEventDraft,
    StoryMemoryOutput,
    WorkerEventEntityLink,
    WorkerSourceLink,
    format_recent_transcript,
    mandatory_state_keys,
)
from game import memory as campaign_memory
from game.packet import build_context_packet, format_local_world
from game.schema import (
    EntityProposal,
    FactProposal,
    HookProposal,
    MemoryRequest,
    NarratorMemoryProposals,
    RelationProposal,
)
from game.session import CampaignContext

# Real campaigns summarize only near the prompt ceiling. This run exercises summaries.
campaign_memory.turns_to_archive = lambda history: 15 if len(history) > 30 else 0


SCENARIO_ID = "phase7-memory-200-v1"
TOTAL_TURNS = 200

VAULT_FACT = "The eastern door of the Ash Vault is sealed with red wax."
BEAR_FACT = "Old Scar survived the cave fight and fled into the lower tunnels."
KEY_FACT = "The brass key opens the Drowned Chapel reliquary."
HIDDEN_FACT = "A smuggler passage opens behind the Drowned Chapel altar."
CONFLICT_FACT = "The Drowned Chapel bell is intact."
FALSE_CONFLICT_FACT = "The Drowned Chapel bell was melted down years ago."


def _proposals_for_turn(
    turn: int, ids: dict[str, str]
) -> NarratorMemoryProposals:
    if turn == 1:
        return NarratorMemoryProposals(
            new_entities=[
                EntityProposal(
                    temporary_id="new:ash-vault",
                    kind="location",
                    name="Ash Vault",
                    aliases=["the vault"],
                ),
                EntityProposal(
                    temporary_id="new:drowned-chapel",
                    kind="location",
                    name="Drowned Chapel",
                    aliases=["the chapel"],
                    parent_ref="new:ash-vault",
                ),
            ],
            facts=[FactProposal(
                subject_ref="new:ash-vault", text=VAULT_FACT, visibility="known"
            )],
            relations=[RelationProposal(
                action="establish",
                subject_ref="new:ash-vault",
                relation="connected to",
                object_ref="new:drowned-chapel",
                note="A flooded stair joins them.",
            )],
        )
    if turn == 10:
        return NarratorMemoryProposals(
            new_entities=[EntityProposal(
                temporary_id="new:old-scar",
                kind="creature",
                name="Scarred Cave Bear",
                aliases=["Old Scar"],
            )],
            facts=[FactProposal(
                subject_ref="new:old-scar", text=BEAR_FACT, visibility="known"
            )],
            relations=[RelationProposal(
                action="establish",
                subject_ref="new:old-scar",
                relation="present at",
                object_ref=ids["vault"],
                note="Last seen near the lower tunnel mouth.",
            )],
        )
    if turn == 20:
        return NarratorMemoryProposals(
            new_entities=[EntityProposal(
                temporary_id="new:mara",
                kind="person",
                name="Mara Venn",
                aliases=["Red Mara"],
            )],
            hooks=[HookProposal(
                action="open",
                title="Mara's lantern promise",
                summary="Mara promised to return with a lantern for the flooded stair.",
                anchor_ref="new:mara",
                priority=70,
            )],
            relations=[RelationProposal(
                action="establish",
                subject_ref="new:mara",
                relation="present at",
                object_ref=ids["vault"],
            )],
        )
    if turn == 30:
        return NarratorMemoryProposals(
            new_entities=[EntityProposal(
                temporary_id="new:brass-key",
                kind="item",
                name="Brass Reliquary Key",
                aliases=["brass key"],
            )],
            facts=[FactProposal(
                subject_ref="new:brass-key", text=KEY_FACT, visibility="known"
            )],
            relations=[RelationProposal(
                action="establish",
                subject_ref="new:brass-key",
                relation="rests at",
                object_ref=ids["chapel"],
                note="Found beneath the altar cloth.",
            )],
        )
    if turn == 40:
        return NarratorMemoryProposals(relations=[
            RelationProposal(
                action="end",
                subject_ref=ids["key"],
                relation="rests at",
                object_ref=ids["chapel"],
            ),
            RelationProposal(
                action="establish",
                subject_ref=ids["key"],
                relation="carried by",
                object_ref=ids["mara"],
                note="Mara took it for safekeeping.",
            ),
        ])
    if turn == 60:
        return NarratorMemoryProposals(facts=[FactProposal(
            subject_ref=ids["chapel"], text=HIDDEN_FACT, visibility="hidden"
        )])
    if turn == 70:
        return NarratorMemoryProposals(facts=[FactProposal(
            subject_ref=ids["chapel"], text=CONFLICT_FACT, visibility="known"
        )])
    if turn == 120:
        return NarratorMemoryProposals(facts=[FactProposal(
            action="reveal", fact_ref=ids["hidden_fact"]
        )])
    if turn == 130:
        # This simulates a narrator continuity error. The dispute operation keeps
        # both claims unresolved instead of silently choosing the new one.
        return NarratorMemoryProposals(facts=[FactProposal(
            action="dispute",
            fact_ref=ids["conflict_fact"],
            text=FALSE_CONFLICT_FACT,
            visibility="known",
        )])
    return NarratorMemoryProposals()


def _narrative_for_turn(turn: int) -> str:
    special = {
        1: "The Ash Vault and its Drowned Chapel stand beneath the hill.",
        10: "Old Scar survives the fight and limps into the lower tunnels.",
        20: "Red Mara promises to return with a lantern for the flooded stair.",
        30: "The brass key waits beneath the Drowned Chapel altar cloth.",
        40: "Mara takes the brass key for safekeeping.",
        60: "Unseen, a smuggler passage waits behind the chapel altar.",
        70: "The Drowned Chapel bell hangs intact above the flooded nave.",
        120: "Sunlight exposes the smuggler passage behind the Drowned Chapel altar.",
        130: "Someone claims the Drowned Chapel bell was melted down years ago.",
        180: "The traveler returns to the Ash Vault after a long absence.",
    }
    return special.get(turn, f"The road passes quietly through day {turn}.")


def _refresh_ids(store: CampaignStore, ids: dict[str, str]) -> None:
    lookups = {
        "vault": "Ash Vault",
        "chapel": "Drowned Chapel",
        "bear": "Old Scar",
        "mara": "Red Mara",
        "key": "brass key",
    }
    for key, name in lookups.items():
        resolved = store.resolve_alias(name)
        if resolved:
            ids[key] = resolved


def _accept_candidate(store: CampaignStore, candidate: ArchiveCandidate) -> bool:
    notable = [
        turn.narrative for turn in candidate.turns
        if not turn.narrative.startswith("The road passes quietly")
    ]
    summary = " ".join(notable) or (
        f"Travel continued through turns {candidate.turns[0].turn_number} to "
        f"{candidate.turns[-1].turn_number}."
    )
    output = StoryMemoryOutput(events=[StoryEventDraft(
        temporary_id=f"new:event-batch-{candidate.turns[0].turn_number}",
        title=(
            f"Recorded turns {candidate.turns[0].turn_number}-"
            f"{candidate.turns[-1].turn_number}"
        ),
        summary=summary,
        sources=[WorkerSourceLink(
            turn_id=turn.id, evidence=f"Narrator: {turn.narrative}"
        ) for turn in candidate.turns],
        entities=[WorkerEventEntityLink(entity_id=entity.id, role="mentioned")
                  for entity in candidate.entities[:12]],
        covered_state_keys=[
            key for turn in candidate.turns for key in mandatory_state_keys(turn)
        ],
    )])
    return store.apply_job_compaction(CompactionProposal(candidate, output))


def _archive_ready_turns(
    store: CampaignStore, first_failure: dict[str, bool]
) -> None:
    while store.queue_compaction_job() is not None:
        candidate = store.claim_background_job()
        if candidate is None:
            return
        if not isinstance(candidate, ArchiveCandidate):
            raise AssertionError("unexpected non-story job in the baseline fixture")
        if not first_failure["tested"]:
            first_failure["tested"] = True
            store.fail_background_job(candidate.job_id, "synthetic transient failure")
            first_failure["sources_stayed_visible"] = all(
                turn_id in {turn.id for turn in store.recent_turns()}
                for turn_id in candidate.turn_ids
            )
            store.requeue_retryable_jobs()
            candidate = store.claim_background_job()
            if not isinstance(candidate, ArchiveCandidate):
                raise AssertionError("failed story job did not return to the queue")
        if not _accept_candidate(store, candidate):
            raise AssertionError("deterministic story-memory proposal was rejected")


def _timed(check) -> tuple[object, float]:
    started = time.perf_counter()
    value = check()
    return value, (time.perf_counter() - started) * 1000


def run_scenario(database: str | Path) -> dict:
    store = CampaignStore(database)
    ids: dict[str, str] = {}
    turn_ids: dict[int, int] = {}
    first_failure = {"tested": False, "sources_stayed_visible": False}

    for turn in range(1, TOTAL_TURNS + 1):
        _refresh_ids(store, ids)
        proposals = _proposals_for_turn(turn, ids)
        prepared = store.prepare_narrator_memory(proposals)
        if turn == 10 and prepared.facts:
            ids["bear_fact"] = prepared.facts[0].id
        if turn == 60 and prepared.facts:
            ids["hidden_fact"] = prepared.facts[0].id
        if turn == 70 and prepared.facts:
            ids["conflict_fact"] = prepared.facts[0].id
        turn_id = store.commit_completed_turn(
            state_data={"session_turn": turn, "location": "Ash Vault"},
            player_name="Aldric",
            current_turn=turn,
            player_input=f"scripted action {turn}",
            narrative=_narrative_for_turn(turn),
            state_changes={},
            accepted_changes={},
            narrator_memory=prepared,
        )
        turn_ids[turn] = turn_id
        _refresh_ids(store, ids)
        _archive_ready_turns(store, first_failure)

    local_text, local_ms = _timed(
        lambda: "\n".join(format_local_world(store.local_world("Ash Vault")))
    )
    bear_text, bear_ms = _timed(
        lambda: store.automatic_recall("What happened to Old Scar?")
    )
    key_text, key_ms = _timed(
        lambda: store.automatic_recall("Where is the brass key now?")
    )
    alias_id, alias_ms = _timed(lambda: store.resolve_alias("Red Mara"))
    source_text, source_ms = _timed(lambda: store.retrieve_request(MemoryRequest(
        source_turn_ids=[turn_ids[10]],
        reason="Verify the old bear encounter from its exact source.",
    )).text)

    with store._connect() as db:
        fact_rows = db.execute(
            "SELECT text, visibility, status FROM facts ORDER BY source_turn_id"
        ).fetchall()
        turn_count = db.execute("SELECT count(*) FROM turns").fetchone()[0]
        event_count = db.execute("SELECT count(*) FROM events").fetchone()[0]
        accepted_jobs = db.execute(
            """SELECT count(*) FROM background_jobs
               WHERE job_kind = 'story_memory' AND status = 'accepted'"""
        ).fetchone()[0]

    visibility = {
        row["visibility"] for row in fact_rows if row["text"] == HIDDEN_FACT
    }
    fact_statuses = {
        row["text"]: row["status"] for row in fact_rows
        if row["text"] in {CONFLICT_FACT, FALSE_CONFLICT_FACT}
    }
    callback_checks = [
        {
            "name": "return_to_old_location",
            "passed": VAULT_FACT in local_text,
            "latency_ms": local_ms,
        },
        {
            "name": "surviving_creature",
            "passed": BEAR_FACT in bear_text,
            "latency_ms": bear_ms,
        },
        {
            "name": "moved_item",
            "passed": "carried by Mara Venn" in key_text and "rests at" not in key_text,
            "latency_ms": key_ms,
        },
        {
            "name": "npc_alias",
            "passed": alias_id == ids["mara"],
            "latency_ms": alias_ms,
        },
        {
            "name": "unresolved_promise",
            "passed": "Mara promised to return with a lantern" in local_text,
            "latency_ms": local_ms,
        },
        {
            "name": "hidden_fact_becomes_visible",
            "passed": visibility == {"known"},
            "latency_ms": 0.0,
        },
    ]
    safety_checks = [
        {
            "name": "worker_failure_keeps_sources",
            "passed": bool(first_failure["sources_stayed_visible"]),
        },
        {
            "name": "old_source_fallback",
            "passed": "Old Scar survives the fight" in source_text,
            "latency_ms": source_ms,
        },
        {
            "name": "conflicting_facts_are_not_both_active",
            "passed": not (
                fact_statuses.get(CONFLICT_FACT) == "active"
                and fact_statuses.get(FALSE_CONFLICT_FACT) == "active"
            ),
        },
    ]

    reopened = CampaignStore(database)
    reload_ok = (
        reopened.resolve_alias("Red Mara") == ids["mara"]
        and len(reopened.turns_by_id(list(turn_ids.values()))) == TOTAL_TURNS
        and KEY_FACT in reopened.automatic_recall("brass key")
    )
    safety_checks.append({"name": "reload", "passed": reload_ok})

    canonical_facts = {
        VAULT_FACT, BEAR_FACT, KEY_FACT, HIDDEN_FACT, CONFLICT_FACT,
    }
    stored_facts = {row["text"] for row in fact_rows}
    unsupported = stored_facts - canonical_facts
    captured = stored_facts & canonical_facts

    state = EngineState(player=PlayerCharacter(
        name="Aldric", background="long-play memory fixture", tone="plain"
    ))
    state.session_turn = TOTAL_TURNS
    state.location = "Ash Vault"
    context = CampaignContext(
        index=tuple(store.campaign_index()),
        transcript=tuple(format_recent_transcript(store.recent_turns())),
        world=tuple(format_local_world(store.local_world("Ash Vault"))),
        retrieved=store.automatic_recall("I return to the Ash Vault and ask Red Mara."),
    )
    prompt = build_context_packet(
        load_system_prompt(),
        build_prompt_sections(
            state,
            "I return to the Ash Vault and ask Red Mara about her promise.",
            "dialogue",
            context=context,
        ),
        system_overhead=_RESPONSE_SCHEMA_TEXT,
    )

    callback_hits = sum(check["passed"] for check in callback_checks)
    latencies = [check["latency_ms"] for check in callback_checks]
    latencies.append(source_ms)
    return {
        "scenario": SCENARIO_ID,
        "turns": turn_count,
        "recent_turns": len(store.recent_turns()),
        "story_events": event_count,
        "accepted_story_jobs": accepted_jobs,
        "callback_checks": callback_checks,
        "safety_checks": safety_checks,
        "metrics": {
            "callback_recall_rate": callback_hits / len(callback_checks),
            "fact_storage_rate": len(captured) / len(canonical_facts),
            "unsupported_fact_rate": len(unsupported) / max(1, len(stored_facts)),
            "unsupported_facts": sorted(unsupported),
            "mean_local_retrieval_latency_ms": sum(latencies) / len(latencies),
            "estimated_final_prompt_tokens": prompt.total_tokens,
            "final_prompt_fits": prompt.fits,
            "measured_input_tokens": None,
            "measured_output_tokens": None,
            "provider_cache_hits": None,
            "measured_cost_usd": None,
        },
    }


def _human_report(result: dict) -> str:
    metrics = result["metrics"]
    lines = [
        f"Memory long-play baseline: {result['scenario']}",
        f"  Turns: {result['turns']} ({result['recent_turns']} still recent)",
        f"  Story jobs/events: {result['accepted_story_jobs']}/{result['story_events']}",
        f"  Callback recall: {metrics['callback_recall_rate']:.1%}",
        f"  Labeled fact storage: {metrics['fact_storage_rate']:.1%}",
        f"  Unsupported facts: {metrics['unsupported_fact_rate']:.1%}",
        f"  Mean local retrieval: {metrics['mean_local_retrieval_latency_ms']:.3f} ms",
        f"  Final estimated prompt: {metrics['estimated_final_prompt_tokens']:,} tokens",
        "",
        "Callback checks:",
    ]
    lines.extend(
        f"  {'PASS' if check['passed'] else 'FAIL'}  {check['name']}"
        for check in result["callback_checks"]
    )
    lines.append("")
    lines.append("Safety checks:")
    lines.extend(
        f"  {'PASS' if check['passed'] else 'FAIL'}  {check['name']}"
        for check in result["safety_checks"]
    )
    lines.extend([
        "",
        "Live token counts, cache hits, model latency, and dollar cost are not measured",
        "by this no-API baseline.",
    ])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument(
        "--database", type=Path,
        help="keep the generated campaign at this path instead of using a temporary file",
    )
    args = parser.parse_args()
    if args.database:
        result = run_scenario(args.database)
    else:
        with tempfile.TemporaryDirectory() as directory:
            result = run_scenario(Path(directory) / "campaign.sqlite3")
    print(json.dumps(result, indent=2) if args.json else _human_report(result))


if __name__ == "__main__":
    main()
