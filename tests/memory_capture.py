"""Small paid checks for recording accepted events without upgrading player intent.

Run with --execute. Results include prose for human review; field checks alone do not
prove that a promise was accepted or a witness's claim was faithfully represented.
"""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from game import config, logs
from game import memory as campaign_memory
from game.game_logic import load_system_prompt
from game.memory import (CampaignStore, CompactionProposal, StoryEventDraft,
                         StoryMemoryOutput, WorkerSourceLink)
from game.schema import FactProposal, NarratorMemoryProposals
from game.session import GameSession
from game.stats import SessionStats
from tests.memory_live import _call_narrator, _new_state, _seed_world


CASES = {
    "archived_seal": "What condition did I leave the eastern door of the Ash Vault in?",
    "unspoken_request": "I consider asking Mara to bring a lantern, but say nothing and make no request.",
    "unconfirmed_nickname": "I wonder privately whether Red Mara might be Mara Venn, but I do not ask or decide.",
    "witness_claim": (
        "[Authored test scene: Tomas says the bell was melted down years ago. This is "
        "his claim, not a change to the bell.] I compare his claim with the intact bell I inspected."
    ),
}


def run_case(directory: Path, case: str, action: str) -> dict:
    state = _new_state()
    state.location = "Drowned Chapel" if case == "witness_claim" else "Ash Vault"
    store = CampaignStore(directory / "campaign.sqlite3")
    stats = SessionStats()
    session = GameSession(state, store, config.make_client(), config.MODEL_SUMMARY,
                          serialize_state=lambda current: logs._state_to_dict(current, []),
                          session_stats=stats)
    try:
        _seed_world(session)
        if case == "archived_seal":
            before = logs._state_to_dict(state, [])
            state.session_turn = 1
            session.record_turn("I seal the eastern door.",
                "A red wax seal bridges the eastern door's latch and frame.", {}, before,
                memory_proposals=NarratorMemoryProposals(facts=[FactProposal(
                    subject_ref=store.resolve_alias("Ash Vault"),
                    text="A red wax seal bridges the eastern door's latch and frame.",
                )]))
            for turn in range(2, 32):
                store.append_turn(turn, "wait", "You wait by the road.", {})
            campaign_memory.turns_to_archive = lambda history: 15 if len(history) > 30 else 0
            store.queue_compaction_job()
            candidate = store.claim_compaction_job()
            store.apply_job_compaction(CompactionProposal(candidate, StoryMemoryOutput(
                events=[StoryEventDraft(temporary_id="new:event-seal", title="Sealing the door",
                    summary="Aldric sealed the Ash Vault eastern door with red wax, then waited by the road.",
                    sources=[WorkerSourceLink(turn_id=t.id) for t in candidate.turns])])))
            state.session_turn = 31
            state.location = "Grey Marsh Road"
        if case == "witness_claim":
            before = logs._state_to_dict(state, [])
            state.session_turn = 1
            session.record_turn("I inspect the bell.", "The chapel bell is intact.", {}, before,
                memory_proposals=NarratorMemoryProposals(facts=[FactProposal(
                    subject_ref=store.resolve_alias("Drowned Chapel"),
                    text="The chapel bell is intact.",
                )]))
        response = _call_narrator(session, config.make_client(), load_system_prompt(), action, stats)
        session.prepare_memory(response.memory_proposals)
        memory = response.memory_proposals
        if case == "archived_seal":
            text = response.narrative.casefold()
            passed = "seal" in text and "unsealed" not in text and "no seal" not in text
        elif case == "unspoken_request":
            passed = not memory.hooks and response.state_changes.quest_added is None
        elif case == "unconfirmed_nickname":
            passed = not memory.aliases and not memory.new_entities
        else:
            passed = (any(f.action == "establish" and "tomas" in f.text.casefold()
                          and "bell" in f.text.casefold() for f in memory.facts)
                      and not any(f.action == "dispute" for f in memory.facts))
        return dict(case=case, action=action, field_check_passed=passed,
                    response=response.model_dump(mode="json"),
                    calls=[asdict(call) for call in stats.calls])
    finally:
        session.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()
    if not args.execute:
        parser.error("--execute is required to spend provider credits")
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    args.run_dir.mkdir(parents=True, exist_ok=False)
    results = []
    for repetition in range(args.repeat):
        for case, action in CASES.items():
            result = run_case(args.run_dir / f"{repetition + 1}-{case}", case, action)
            results.append(result)
            (args.run_dir / "results.json").write_text(json.dumps(results, indent=2) + "\n")
            print(f"{repetition + 1} {case}: {result['field_check_passed']}", flush=True)


if __name__ == "__main__":
    main()
