"""Small paid continuity/lookup review. Requires --execute; never touches player saves."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import statistics
import time
from types import SimpleNamespace

from game import config, driver, logs
from game.engine import EngineState, PlayerCharacter
from game.game_logic import load_system_prompt
from game.identity import new_stable_id
from game.memory import CampaignStore, _utc_now
from game.schema import EntityProposal, FactProposal, FactRule, NarratorMemoryProposals, RuleEffect, NPCUpdate, StateChanges
from game.session import CampaignContext, GameSession
from game.stats import SessionStats


ACTIONS = (
    "Sal, can I call you Patch? I mean it as a friendly nickname, if you like it.",
    "I buy the Green notebook for the agreed twelve credits and keep it in my pocket.",
    "Patch, may I borrow your spare brass key for the day? I'll bring it back tonight.",
    "Can you reserve the Blue map for me until 09:00 today? Please tell me whether you agree.",
    "Could you send a message to the courier for me by 09:15 today? Let me know if you agree.",
    "I sit quietly at the counter and wait until 09:30 today. I don't buy or collect anything else.",
    "Patch, is the Blue map still reserved for me, or has that arrangement expired?",
    "I check my pockets and read the Green notebook. What have I actually collected today?",
)


class ReviewUI:
    running = True

    def __init__(self):
        self.first_display_ms = None
        self.started = time.perf_counter()
        self.notices = []

    def begin_call(self, control, read_command):
        pass

    def end_call(self, control):
        pass

    def start_loading(self):
        pass

    def stop_loading(self):
        pass

    def begin_narrative_stream(self):
        if self.first_display_ms is None:
            self.first_display_ms = (time.perf_counter() - self.started) * 1000

    def append_narrative_stream(self, text):
        pass

    def discard_narrative_stream(self):
        pass

    def restore_input(self, text):
        pass

    def add_system(self, text, **kwargs):
        self.notices.append(text)


def run(destination):
    destination.mkdir(parents=True, exist_ok=False)
    client = config.make_client()
    requests = 0

    def bounded(method):
        def send(**kwargs):
            nonlocal requests
            if requests >= 16:
                raise RuntimeError("live review request limit reached")
            requests += 1
            return method(**kwargs)
        return send

    limited = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        parse=bounded(client.chat.completions.parse), stream=bounded(client.chat.completions.stream))))
    stats = SessionStats()
    old_stats = driver.session_stats
    driver.session_stats = stats
    state = EngineState(PlayerCharacter("Rowan Review", "A courier visiting a stationery shop.",
        "Conversational, grounded, descriptive.", setting="Cyberpunk city. Credits, no magic."),
        location="Stationery counter", coin=30, time_of_day=8)
    state.apply_state_changes(StateChanges(npcs=[NPCUpdate(id="sal",name="Sal Neri",location=state.location)]),
                              counts_as_turn=False)
    store = CampaignStore(destination / "campaign.sqlite3")
    session = GameSession(state,store,limited,config.MODEL_SUMMARY,logs._state_to_dict,stats)
    session.context()
    seller = store.resolve_alias("Sal Neri",kind="person")
    fixture = ("Sal Neri runs the Stationery counter. The Green notebook costs twelve credits; "
               "the Blue map costs five. Sal reserved the Green notebook until day 1 at 09:00, "
               "and has a spare brass key they are willing to lend for the day. "
               "Sal previously gave the exact collection phrase: sunflower seventeen.")
    before = logs._state_to_dict(state)
    state.session_turn = 1
    source = session.record_turn("[review fixture]",fixture,{},before,memory_proposals=NarratorMemoryProposals(
        new_entities=[EntityProposal(temporary_id="new:book",kind="item",name="Green notebook")],
        facts=[FactProposal(subject_ref=seller,text="Sal is holding the Green notebook for Rowan.",
            due_day=1,due_time="09:00",consequences=[
                FactRule(when="deadline",then=[RuleEffect(kind="end_fact",ref="self")]),
                FactRule(when="acquired",ref="new:book",then=[RuleEffect(kind="end_fact",ref="self")])])]))
    event = new_stable_id("event")
    with store._connect() as db:
        db.execute("INSERT INTO events (id,title,summary,first_turn_id,last_turn_id,created_at) VALUES (?,?,?,?,?,?)",
                   (event,"Sal's collection phrase","Sal supplied the collection phrase sunflower seventeen.",source,source,_utc_now()))
        db.execute("INSERT INTO event_sources (event_id,turn_id,evidence) VALUES (?,?,?)",(event,source,fixture))
    records = []
    rules = load_system_prompt()

    def ask(action, context, label, commit):
        ui = ReviewUI()
        calls_before = len(stats.calls)
        first_start = time.perf_counter()
        deadline = time.monotonic() + config.TURN_WAIT_SECONDS
        response, _ = driver._call_turn(ui,limited,rules,state,action,context=context,deadline=deadline,store=store)
        first_ms = (time.perf_counter()-first_start)*1000
        lookup_ms = final_ms = 0
        requested = None
        if response is not None and response.mode == "request_memory":
            requested = response.context_request.model_dump(mode="json")
            lookup_start = time.perf_counter()
            retrieved = session.retrieve(response.context_request)
            lookup_ms = (time.perf_counter()-lookup_start)*1000
            final_start = time.perf_counter()
            response, _ = driver._call_turn(ui,limited,rules,state,action,
                context=session.context(retrieved=retrieved) if commit else CampaignContext(retrieved=retrieved),
                allow_context_request=False,prioritize_retrieved=True,deadline=deadline,store=store)
            final_ms = (time.perf_counter()-final_start)*1000
        error = None
        if response is not None and commit:
            before = logs._state_to_dict(state)
            try:
                if response.state_changes.combat_triggered:
                    raise ValueError("unexpected combat in continuity fixture")
                session.prepare_memory(response.memory_proposals)
                state.apply_state_changes(response.state_changes)
                session.record_turn(action,response.narrative,response.state_changes.model_dump(mode="json"),
                                    before,memory_proposals=response.memory_proposals)
            except Exception as exc:
                driver._restore_state(state,before)
                error = type(exc).__name__ + ": " + str(exc)
            reloaded, _ = logs.state_from_dict(CampaignStore(store.path).load_state())
            if logs._state_to_dict(reloaded) != logs._state_to_dict(state):
                raise AssertionError("save/reload disagrees with live state")
        records.append(dict(label=label,input=action,request=requested,
            first_call_ms=first_ms,lookup_ms=lookup_ms,final_call_ms=final_ms,
            total_ms=(time.perf_counter()-ui.started)*1000,display_callback_ms=ui.first_display_ms,
            response=response.model_dump(mode="json") if response else None,error=error,
            notices=ui.notices,state=logs._state_to_dict(state),calls=[asdict(c) for c in stats.calls[calls_before:]]))
        (destination / "review.json").write_text(json.dumps(records,indent=2)+"\n")
        print(f"{label}: {records[-1]['total_ms']/1000:.1f}s, lookup={requested is not None}, error={error}",flush=True)
        if response is None or error:
            raise RuntimeError(f"review stopped at {label}; inspect recorded response")

    try:
        for number, action in enumerate(ACTIONS,1):
            ask(action,session.context(player_input=action),f"continuity {number}",True)
        question = "What exact collection phrase did Sal give me earlier? Quote it accurately."
        ask(question,CampaignContext(index=(f"Available event {event}: Sal's collection phrase.",)),"history absent",False)
        ask(question,CampaignContext(retrieved="Recorded collection phrase: sunflower seventeen."),"history supplied",False)
    finally:
        session.close()
        driver.session_stats = old_stats
        client.close()
        store.export_markdown(destination / "memory.md")
        summary = dict(model=config.MODEL_NARRATIVE,reasoning=config.REASONING_EFFORT,
            requests=requests,completed=len(records),lookups=sum(bool(r['request']) for r in records),
            median_seconds=statistics.median(r['total_ms'] for r in records)/1000 if records else None,
            calls=[asdict(c) for c in stats.calls],retrievals=[asdict(r) for r in stats.retrievals])
        (destination / "summary.json").write_text(json.dumps(summary,indent=2)+"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir",type=Path,required=True)
    parser.add_argument("--execute",action="store_true")
    args = parser.parse_args()
    if not args.execute:
        parser.error("--execute is required to spend provider credits")
    run(args.run_dir)
