"""Two-call promise follow-up on a copy of the isolated review save."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path

from game import config, driver, logs
from game.game_logic import load_system_prompt
from game.memory import CampaignStore
from game.schema import FactProposal, NarratorMemoryProposals, StateChanges
from game.session import GameSession
from game.stats import SessionStats
from tests.reliability_live import ReviewUI


def run(source, destination, pending_fixture=False):
    destination.mkdir(parents=True, exist_ok=False)
    CampaignStore(source).copy_to(destination / "campaign.sqlite3")
    store = CampaignStore(destination / "campaign.sqlite3")
    state, _ = logs.state_from_dict(store.load_state())
    client = config.make_client()
    stats = SessionStats()
    previous = driver.session_stats
    driver.session_stats = stats
    session = GameSession(state,store,client,config.MODEL_SUMMARY,logs._state_to_dict,stats)
    records = []
    try:
        actions = (
            "Patch, please wait until 10:00 today, then send Juno the message 'Rowan can take the sealed run'. Do not send it now. Can you agree to that scheduled message?",
            "It is now 10:15. Remind me what Sal agreed to do and whether we have a recorded completion. If not, is the promise overdue?",
        )
        if pending_fixture:
            before = logs._state_to_dict(state)
            state.session_turn += 1
            session.record_turn("[pending promise fixture]",
                "Sal agreed to send Juno a confirmation by day 1 at 09:45. No sending has occurred or been observed.",{},before,
                memory_proposals=NarratorMemoryProposals(facts=[FactProposal(
                    subject_ref=store.resolve_alias("Sal Neri",kind="person"),
                    text="Sal promised to send Juno a confirmation by day 1 at 09:45; delivery is not yet established.",
                    due_day=1,due_time="09:45")]))
            before = logs._state_to_dict(state)
            state.apply_state_changes(StateChanges(set_time_of_day="10:15"))
            session.record_turn("[review clock advance]","It is now 10:15. No message completion has been established.",{},before)
            actions = ("What did Sal promise, is it late, and do we actually know whether it was completed?",)
        for number, action in enumerate(actions):
            if number:
                before = logs._state_to_dict(state)
                state.apply_state_changes(StateChanges(set_time_of_day="10:15"))
                session.record_turn("[review clock advance]","It is 10:15. Rowan has not observed delivery of the message.",{},before)
            context = session.context(player_input=action)
            response, _ = driver._call_turn(ReviewUI(),client,load_system_prompt(),state,action,
                context=context,allow_context_request=False,attempts=1,store=store)
            if response is None:
                raise RuntimeError("promise follow-up failed; no additional requests allowed")
            before = logs._state_to_dict(state)
            session.prepare_memory(response.memory_proposals)
            state.apply_state_changes(response.state_changes)
            session.record_turn(action,response.narrative,response.state_changes.model_dump(mode="json"),before,
                                memory_proposals=response.memory_proposals)
            records.append(dict(input=action,world=context.world,response=response.model_dump(mode="json")))
            print(response.narrative,flush=True)
    finally:
        session.close()
        client.close()
        driver.session_stats = previous
        (destination / "review.json").write_text(json.dumps(dict(records=records,calls=[asdict(c) for c in stats.calls]),indent=2)+"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign",type=Path,required=True)
    parser.add_argument("--run-dir",type=Path,required=True)
    parser.add_argument("--execute",action="store_true")
    parser.add_argument("--pending-fixture",action="store_true")
    args = parser.parse_args()
    if not args.execute:
        parser.error("--execute is required to spend provider credits")
    run(args.campaign,args.run_dir,args.pending_fixture)
