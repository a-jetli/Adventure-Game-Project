"""Continuity and provider recovery checks. No network or paid calls."""
from contextlib import nullcontext
from pathlib import Path
import json
import sqlite3
import tempfile
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import httpx
from openai import APIConnectionError, AuthenticationError, RateLimitError
from pydantic import ValidationError

from game import config, driver, logs
from game.api_errors import error_details, retryable, retry_delay
from game.engine import EngineState, PlayerCharacter
from game.game_logic import _named_npc_ids, _stream_completion, call_llm, handle_local_command
from game.memory import CampaignStore, MemoryValidationError, _parse_worker
from game.schema import AliasProposal, EntityProposal, FactProposal, FactRule, LLMResponse, RuleEffect, NarratorMemoryProposals, NPCUpdate, StateChanges
from game.session import GameSession
from game.stats import SessionStats
from game.uikit import CallControl, TurnCancelled

EXPIRES = FactRule(when="deadline", then=[RuleEffect(kind="end_fact", ref="self")])


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "campaign.sqlite3"
        self.store = CampaignStore(self.path)
        self.state = EngineState(PlayerCharacter("Ada", "", ""), location="Hall", coin=30, time_of_day=8)
        self.session = GameSession(self.state, self.store, None, "unused", logs._state_to_dict)
        self.addCleanup(self.session.close)

    def commit(self, changes=None, memory=None):
        before = logs._state_to_dict(self.state)
        self.state.apply_state_changes(changes or StateChanges())
        return self.session.record_turn("Test action", "The scene changes.", {}, before, memory_proposals=memory)

    def arrangement(self, **rule):
        self.commit(memory=NarratorMemoryProposals(
            new_entities=[EntityProposal(temporary_id="new:seller", kind="person", name="Sal"),
                          EntityProposal(temporary_id="new:book", kind="item", name="Notebook", aliases=["Green book"])],
            facts=[FactProposal(subject_ref="new:seller", text="Sal is holding the notebook.", **rule)]))
        with self.store._connect() as db:
            return db.execute("SELECT id FROM facts").fetchone()[0]

    def status(self, fact):
        with self.store._connect() as db:
            return db.execute("SELECT status FROM facts WHERE id=?", (fact,)).fetchone()[0]

    def test_temporary_hold_expires_and_keeps_source_and_audit(self):
        fact = self.arrangement(due_day=1, due_time="09:00", consequences=[EXPIRES])
        self.commit(StateChanges(set_time_of_day="08:45"))
        self.assertEqual(self.status(fact), "active")
        self.commit(StateChanges(set_time_of_day="09:00"))
        self.assertEqual(self.status(fact), "ended")
        self.assertEqual(len(self.store.turns_by_id([1, 2, 3])), 3)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT source_turn_id FROM fact_changes WHERE action='end'").fetchone()[0], 3)

    def test_overdue_promise_is_not_assumed_fulfilled(self):
        fact = self.arrangement(due_day=1, due_time="08:30")
        self.assertIn("due now", self.store.deadline_context(1, 8.5))
        self.assertNotIn("OVERDUE", self.store.deadline_context(1, 8.5))
        self.commit(StateChanges(set_time_of_day="09:00"))
        self.assertEqual(self.status(fact), "active")
        self.assertIn("OVERDUE", "\n".join(self.session.context().world))
        self.commit(memory=NarratorMemoryProposals(facts=[FactProposal(action="end", fact_ref=fact)]))
        self.assertNotIn(fact, self.store.deadline_context(1, 9))

    def test_deadline_survives_reload_and_midnight(self):
        fact = self.arrangement(due_day=2, due_time="00:15", consequences=[EXPIRES])
        self.commit(StateChanges(set_time_of_day="23:45"))
        reopened = CampaignStore(self.path)
        self.assertIn("00:15", reopened.deadline_context(1, 23.75))
        self.commit(StateChanges(set_time_of_day="00:15"))
        self.assertEqual(self.state.day, 2)
        self.assertEqual(self.status(fact), "ended")

    def test_acquisition_by_alias_ends_only_linked_hold(self):
        fact = self.arrangement(consequences=[FactRule(when="acquired", ref="new:book", then=[RuleEffect(kind="end_fact", ref="self")])])
        self.commit(StateChanges(inventory={"trinkets_add": [{"name": "Other book"}]}))
        self.assertEqual(self.status(fact), "active")
        self.commit(StateChanges(inventory={"trinkets_add": [{"name": "Green book"}]}))
        self.assertEqual(self.status(fact), "ended")

    def test_rule_and_end_roll_back_with_failed_save(self):
        fact = self.arrangement(due_day=1, due_time="09:00", consequences=[EXPIRES])
        with patch.object(self.store, "_upsert_state", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.commit(StateChanges(set_time_of_day="09:00"))
        self.assertEqual(self.status(fact), "active")
        self.assertEqual(self.store.load_state()["time_of_day"], 8)

    def test_invalid_deadlines_and_nonitem_rules_rejected(self):
        for rule in (dict(due_day=1), dict(due_time="09:00"), dict(due_day=1,due_time="24:00")):
            with self.assertRaises(ValidationError):
                FactProposal(subject_ref="new:seller", text="A promise.", **rule)
        prepared = self.session.prepare_memory(NarratorMemoryProposals(
            new_entities=[EntityProposal(temporary_id="new:seller",kind="person",name="Sal")],
            facts=[FactProposal(subject_ref="new:seller",text="A hold.",consequences=[FactRule(
                when="acquired", ref="new:seller", then=[RuleEffect(kind="end_fact", ref="self")])])]))
        self.assertIn("not an item", prepared.facts[0].consequences[0].refusal)

    def test_expiration_does_not_round_up_before_deadline(self):
        fact = self.arrangement(due_day=1, due_time="09:00", consequences=[EXPIRES])
        self.state.time_of_day = 8 + 59.9 / 60
        self.commit()
        self.assertEqual(self.status(fact), "active")

    def test_nickname_shared_with_an_item_keeps_the_turn_and_both_records(self):
        nickname = StateChanges(npcs=[NPCUpdate(id="repairer", name="Sal Neri", aliases=["Patch"])])
        for known_first in (False, True):
            with self.subTest(person_known_first=known_first):
                self.setUp()
                if known_first:
                    self.commit(StateChanges(npcs=[NPCUpdate(id="repairer", name="Sal Neri")]))
                self.commit(StateChanges(inventory={"trinkets_add": [{"name": "Patch"}]}))
                item = self.store.resolve_alias("Patch", kind="item")
                self.commit(nickname)
                self.commit()
                person = self.store.resolve_alias("Sal Neri", kind="person")
                self.assertIsNotNone(person)
                self.assertEqual(self.store.resolve_alias("Patch"), item)
                self.assertIn(person, [e.id for e in self.store.local_world(self.state.location).present])
                reloaded, _ = logs.state_from_dict(self.store.load_state())
                self.assertEqual(_named_npc_ids("Ask Patch", reloaded.npcs), ["repairer"])

    def test_item_named_like_an_existing_nickname_gets_its_own_record(self):
        for recorded_by in ("engine", "narrator"):
            with self.subTest(recorded_by=recorded_by):
                self.setUp()
                self.commit(StateChanges(npcs=[NPCUpdate(id="repairer", name="Sal Neri", aliases=["Patch"])]))
                if recorded_by == "engine":
                    self.commit(StateChanges(inventory={"trinkets_add": [{"name": "Patch"}]}))
                else:
                    self.commit(memory=NarratorMemoryProposals(new_entities=[
                        EntityProposal(temporary_id="new:item", kind="item", name="Patch")]))
                self.commit()
                item = self.store.resolve_alias("Patch", kind="item")
                person = self.store.resolve_alias("Patch", kind="person")
                self.assertIsNotNone(item)
                self.assertEqual(person, self.store.resolve_alias("Sal Neri"))
                self.assertEqual(self.store.resolve_mentions("Look at Patch"), [])

    def test_nickname_proposed_to_memory_does_not_cost_the_turn(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="repairer", name="Sal Neri")]),
                    NarratorMemoryProposals(new_entities=[
                        EntityProposal(temporary_id="new:item", kind="item", name="Patch")]))
        person = self.store.resolve_alias("Sal Neri", kind="person")
        item = self.store.resolve_alias("Patch")
        self.commit(memory=NarratorMemoryProposals(aliases=[
            AliasProposal(entity_ref=person, aliases=["Patch", "Old Sal"])]))
        self.assertEqual(self.store.resolve_alias("Patch"), item)
        self.assertEqual(self.store.resolve_alias("Old Sal"), person)

    def test_nickname_still_cannot_claim_another_person(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="repairer", name="Sal Neri")]),
                    NarratorMemoryProposals(new_entities=[
                        EntityProposal(temporary_id="new:other", kind="person", name="Patch")]))
        with self.assertRaises(MemoryValidationError):
            self.commit(StateChanges(npcs=[NPCUpdate(id="repairer", aliases=["Patch"])]))

    def test_nickname_commits_with_npc_and_recalls_after_reload(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="repairer", name="Sal Neri", aliases=["Patch"])]))
        reloaded, _ = logs.state_from_dict(self.store.load_state())
        entity = self.store.resolve_alias("Sal Neri", kind="person")
        self.assertEqual(self.store.resolve_alias("Patch", kind="person"), entity)
        self.assertEqual(reloaded.npcs["repairer"].aliases, ["Patch"])
        self.assertEqual(_named_npc_ids("Ask Patch", reloaded.npcs), ["repairer"])
        reloaded.apply_state_changes(StateChanges(npcs=[NPCUpdate(id="patch", name="Patch")]))
        self.assertEqual(list(reloaded.npcs), ["repairer"])
        self.assertEqual(reloaded.npcs["repairer"].name, "Sal Neri")

    def test_purchase_charges_and_receives_together(self):
        changes = StateChanges(purchases=[dict(cost=12, inventory={"trinkets_add": [dict(name="Notebook",text="Page one")]})])
        self.commit(changes)
        self.assertEqual(self.state.coin, 18)
        reloaded, _ = logs.state_from_dict(self.store.load_state())
        self.assertEqual(reloaded.trinkets[0].text, "Page one")
        self.assertEqual(reloaded.coin, 18)

    def test_empty_double_charged_and_unaffordable_purchases_rejected(self):
        with self.assertRaises(ValidationError):
            StateChanges(purchases=[dict(cost=12,inventory={})])
        purchase = dict(cost=12, inventory={"trinkets_add": [dict(name="Notebook")]})
        with self.assertRaises(ValidationError):
            StateChanges(purchases=[purchase],coin_delta=-12)
        with self.assertRaises(ValidationError):
            StateChanges(purchases=[purchase],inventory=purchase["inventory"])
        before = logs._state_to_dict(self.state)
        with self.assertRaisesRegex(ValueError, "insufficient"):
            self.state.apply_state_changes(StateChanges(location="Shop", purchases=[purchase | {"cost":31}]))
        self.assertEqual(logs._state_to_dict(self.state), before)

    def test_supported_old_save_gets_optional_rules_without_losing_turns(self):
        self.commit()
        with self.store._connect() as db:
            db.execute("DROP TABLE fact_rules")
        reopened = CampaignStore(self.path)
        self.assertEqual(reopened.load_state(), self.store.load_state())
        self.assertEqual(len(reopened.turns_by_id([1])), 1)

    def test_process_death_midcommit_keeps_previous_turn_and_state(self):
        self.commit()
        script = """
import os, sys
from game import logs
from game.memory import CampaignStore
from game.session import GameSession
store = CampaignStore(sys.argv[1])
state, _ = logs.state_from_dict(store.load_state())
session = GameSession(state, store, None, 'unused', logs._state_to_dict)
before = logs._state_to_dict(state)
state.session_turn += 1
state.coin = 999
store._upsert_state = lambda *args, **kwargs: os._exit(9)
session.record_turn('Interrupted action', 'Unsaved prose', {}, before)
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.path)], timeout=10, capture_output=True)
        self.assertEqual(result.returncode, 9, result.stderr.decode())
        reopened = CampaignStore(self.path)
        self.assertEqual(reopened.load_state()["coin"], 30)
        self.assertEqual(reopened.load_state()["session_turn"], 1)
        self.assertEqual(len(reopened.turns_by_id([1, 2])), 1)

    def fight_turn(self, combat, aftermath=lambda *a, **k: ("", NarratorMemoryProposals()),
                   fail_save=False):
        self.commit()
        ui = Mock(running=True, turn_cancelled=False)
        ui.get_input.side_effect = ["Fight", "/quit"]
        response = LLMResponse(mode="narrate", narrative="A fight starts.", state_changes={
            "combat_triggered": True,
            "encounters": [dict(enemy_type="guard", name="Guard", count=1, difficulty="easy")],
        })
        with patch.object(driver,"init_logs"), patch.object(driver.config,"needs_setup",return_value=False), \
             patch.object(driver,"opening_menu",return_value=("load","test")), \
             patch.object(driver,"load_game",return_value=(self.state,[])), \
             patch.object(logs,"_slot_path",return_value=str(self.path)), \
             patch.object(driver.config,"make_client",return_value=Mock()), \
             patch.object(driver,"_resume_session"), patch.object(driver,"_refresh_ui"), \
             patch.object(driver,"_call_turn",return_value=(response,[False])), \
             patch.object(driver,"run_combat_ui",side_effect=lambda _ui, state, *a: combat(ui, state)), \
             patch.object(driver,"_debug_log"), patch.object(driver,"trace",Mock()), \
             patch.object(driver,"_handle_combat_aftermath",side_effect=aftermath), \
             (patch.object(CampaignStore, "commit_completed_turn",
                           side_effect=sqlite3.OperationalError("disk full"))
              if fail_save else nullcontext()):
            driver.game_thread(ui)
        return ui, CampaignStore(self.path).load_state()

    def test_driver_closing_midfight_keeps_the_fight_pending_and_unrecorded(self):
        def closed_mid_round(ui, state):
            state.hp = 1
            ui.running = False
            raise driver.FightInterrupted
        _, saved = self.fight_turn(closed_mid_round)
        self.assertEqual(saved["session_turn"], 2)        # the trigger landed, awaiting the fight
        self.assertEqual(saved["fight"]["input"], "Fight")
        self.assertEqual(saved["hp"], self.state.max_hp)  # the unfinished round is not saved
        self.assertEqual(len(self.store.turns_by_id([1, 2])), 1)

    def test_cancel_or_failed_save_during_a_fight_keeps_the_previous_turn(self):
        won = lambda ui, state: {"result": "victory", "log": ["Guard defeated"], "stakes": "lethal"}
        def cancelled(ui, *_args, **_kwargs):
            ui.turn_cancelled = True
            return "", NarratorMemoryProposals()
        for case in ("cancel", "failed save"):
            with self.subTest(case=case):
                self.setUp()
                if case == "cancel":
                    ui, saved = self.fight_turn(won, lambda *a, **k: cancelled(a[0]))
                else:
                    ui, saved = self.fight_turn(won, fail_save=True)
                self.assertEqual(saved["session_turn"], 1)
                self.assertIsNone(saved["fight"])
                self.assertEqual(len(self.store.turns_by_id([1, 2])), 1)
                ui.end_turn.assert_called_with(False)

    def test_recaps_become_a_journal_and_old_saves_gain_one(self):
        with self.store._connect() as db:
            db.execute("ALTER TABLE turns DROP COLUMN recap")
        self.store = self.session.store = CampaignStore(self.path)
        self.assertIn("Nothing", handle_local_command("journal", self.state, self.store))
        self.commit()
        before = logs._state_to_dict(self.state)
        self.state.apply_state_changes(StateChanges())
        self.session.record_turn("Wait.", "Sal waves.", {}, before, recap="Sal waved\n from the door.")
        journal = handle_local_command("journal", self.state, CampaignStore(self.path))
        self.assertEqual(journal, "Journal\nTurn 2: Sal waved from the door.")

    def test_driver_sends_looks_once_across_saved_turns(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="sal", name="Sal", description="Ink-stained cuffs.")]))
        self.state.npcs["sal"].shown_description = ""  # as in a save from before looks were tracked
        self.session.save()
        ui = Mock(running=True, turn_cancelled=False)
        ui.get_input.side_effect = ["I greet Sal.", "I ask Sal the time.", "/quit"]
        reply = LLMResponse(mode="narrate", narrative="Sal nods.", recap="Sal nodded.")
        client = Mock()
        client.chat.completions.parse.return_value = SimpleNamespace(
            usage=None, choices=[SimpleNamespace(message=SimpleNamespace(parsed=reply, refusal=None))])
        with patch.object(driver, "init_logs"), patch.object(driver.config, "needs_setup", return_value=False), \
             patch.object(driver, "opening_menu", return_value=("load", "test")), \
             patch.object(driver, "load_game", return_value=(self.state, [])), \
             patch.object(logs, "_slot_path", return_value=str(self.path)), \
             patch.object(driver.config, "make_client", return_value=client), \
             patch.object(driver, "_streaming_sink", return_value=(None, [False])), \
             patch.object(driver, "call_llm", side_effect=lambda *a, **k: call_llm(*a, **{**k, "on_delta": None})), \
             patch.object(driver, "_debug_log"), patch.object(driver, "trace", Mock()):
            driver.game_thread(ui)
        prompts = [call.kwargs["messages"][-1]["content"]
                   for call in client.chat.completions.parse.call_args_list]
        self.assertEqual(["Ink-stained" in prompt for prompt in prompts], [True, False])
        self.assertEqual(CampaignStore(self.path).load_state()["npcs"]["sal"]["shown_description"],
                         "Ink-stained cuffs.")
        self.assertEqual([line for _, line in CampaignStore(self.path).recaps()], ["Sal nodded."] * 2)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.request = httpx.Request("POST", "https://example.invalid")
        self.ui = Mock(running=True)
        self.state = EngineState(PlayerCharacter("Ada", "", ""))

    def test_cancelled_request_never_retries_or_applies_a_late_response(self):
        def late(*args, **kwargs):
            kwargs["control"].cancel()
            return LLMResponse(mode="narrate",narrative="Late unwanted reply")
        with patch.object(driver,"call_llm",side_effect=late) as fake:
            response, _ = driver._call_turn(self.ui,None,"rules",self.state,"My action")
        self.assertIsNone(response)
        self.assertEqual(fake.call_count,1)
        self.ui.restore_input.assert_called_once_with("My action")
        self.assertIn("Cancelled",str(self.ui.add_system.call_args))

    def test_cancel_closes_only_bound_stream_and_prevents_reuse(self):
        import threading
        closed = threading.Event()
        control = CallControl()
        control.bind(SimpleNamespace(close=closed.set))
        control.cancel()
        self.assertTrue(closed.wait(1))
        with self.assertRaises(TurnCancelled):
            control.check()
        other = CallControl()
        other.check()

    def test_cancel_stalled_stream_rejects_next_delta_and_does_not_parse_final_reply(self):
        import threading
        started, closed = threading.Event(), threading.Event()
        class Stream:
            def __iter__(self):
                started.set()
                if not closed.wait(2):
                    raise TimeoutError("test stream did not close")
                yield SimpleNamespace(type="content.delta",parsed={"mode":"narrate","narrative":"Late prose"})
            close = lambda self: closed.set()
            get_final_completion = Mock()
        stream = Stream()
        client = Mock()
        client.chat.completions.stream.return_value = MagicMock()
        client.chat.completions.stream.return_value.__enter__.return_value = stream
        control, deltas, errors = CallControl(), [], []
        def consume():
            try:
                _stream_completion(client,{},deltas.append,control=control)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=consume)
        thread.start()
        self.assertTrue(started.wait(1))
        control.cancel()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(deltas,[])
        self.assertIsInstance(errors[0],TurnCancelled)
        stream.get_final_completion.assert_not_called()

    def test_invalid_aftermath_memory_discards_prose_instead_of_finalizing_it(self):
        session = Mock()
        session.prepare_memory.side_effect = MemoryValidationError("bad source")
        response = LLMResponse(mode="narrate",narrative="Invalid aftermath")
        with patch.object(driver,"_call_turn",return_value=(response,[True])):
            text, proposals = driver._handle_combat_aftermath(self.ui,None,"rules",self.state,"victory",None,session)
        self.assertEqual(text,"")
        self.ui.discard_narrative_stream.assert_called_once()
        self.ui.end_narrative_stream.assert_not_called()

    def test_invalid_aftermath_purchase_preserves_combat_state(self):
        self.state.coin = 1
        self.state.hp = 8
        response = LLMResponse(mode="narrate",narrative="Impossible purchase",state_changes={
            "purchases":[dict(cost=12,inventory={"trinkets_add":[dict(name="Book")]})]})
        with patch.object(driver,"_call_turn",return_value=(response,[True])),patch.object(driver,"_refresh_ui"):
            text, _ = driver._handle_combat_aftermath(self.ui,None,"rules",self.state,"victory",None,Mock())
        self.assertEqual(text,"")
        self.assertEqual(self.state.hp,8)
        self.assertEqual(self.state.coin,1)
        self.ui.discard_narrative_stream.assert_called_once()

    def test_temporary_failure_retries_once_and_discards_partial(self):
        def fail_once(*args, **kwargs):
            if fake.call_count == 1:
                kwargs["on_delta"]("unfinished prose")
                raise APIConnectionError(request=self.request)
            return LLMResponse(mode="narrate", narrative="Saved prose")
        with patch.object(driver, "call_llm", side_effect=fail_once) as fake, patch.object(driver.time,"sleep"):
            response, _ = driver._call_turn(self.ui,None,"rules",self.state,"Look around")
        self.assertEqual(fake.call_count,2)
        self.assertEqual(response.narrative,"Saved prose")
        self.ui.discard_narrative_stream.assert_called_once()
        self.ui.end_narrative_stream.assert_not_called()

    def test_bad_credentials_do_not_retry_and_restore_input(self):
        error = AuthenticationError("secret provider body",response=httpx.Response(401,request=self.request),body={})
        with patch.object(driver,"call_llm",side_effect=error) as fake:
            response, _ = driver._call_turn(self.ui,None,"rules",self.state,"My action")
        self.assertIsNone(response)
        self.assertEqual(fake.call_count,1)
        self.ui.restore_input.assert_called_once_with("My action")
        self.assertNotIn("secret provider body", str(self.ui.add_system.call_args))

    def test_long_server_delay_is_not_shortened_or_slept(self):
        error = RateLimitError("busy",response=httpx.Response(429,request=self.request,headers={"retry-after":"120"}),body={"code":"rate_limit_exceeded"})
        self.assertEqual(retry_delay(error),120)
        with patch.object(driver,"call_llm",side_effect=error) as fake, patch.object(driver.time,"sleep") as sleep:
            driver._call_turn(self.ui,None,"rules",self.state,"My action")
        self.assertEqual(fake.call_count,1)
        sleep.assert_not_called()

    def test_quota_and_invalid_responses_do_not_retry(self):
        quota = RateLimitError("no credits",response=httpx.Response(429,request=self.request),body={"code":"insufficient_quota"})
        self.assertFalse(retryable(quota))
        with patch.object(driver,"call_llm",side_effect=ValueError("bad response")) as fake:
            driver._call_turn(self.ui,None,"rules",self.state,"My action")
        self.assertEqual(fake.call_count,1)

    def test_expired_wait_limit_sends_no_request(self):
        with patch.object(driver,"call_llm") as fake:
            response, _ = driver._call_turn(self.ui,None,"rules",self.state,"My action",deadline=0)
        self.assertIsNone(response)
        fake.assert_not_called()

    def test_client_has_explicit_timeout_and_no_nested_retries(self):
        with patch.object(config,"OpenAI") as factory:
            config.make_client(api_key="test-placeholder")
        self.assertEqual(factory.call_args.kwargs["max_retries"],0)
        self.assertEqual(factory.call_args.kwargs["timeout"],60)

    def test_worker_failure_records_exposed_usage_without_secret_body(self):
        error = RuntimeError("secret response content")
        error.completion = SimpleNamespace(usage=dict(prompt_tokens=100,completion_tokens=40))
        client, stats = Mock(), SessionStats()
        client.chat.completions.parse.side_effect = error
        with self.assertRaises(RuntimeError):
            _parse_worker(client,stats,"[story-memory]",model="unused")
        self.assertEqual(stats.total_input_tokens,100)
        self.assertEqual(stats.total_output_tokens,40)
        self.assertEqual(stats.failed_calls,1)
        self.assertNotIn("secret response content",str(stats.calls[0]))

    def test_durable_failure_diagnostics_are_written_immediately(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(logs,"STATS_FILE",str(Path(directory)/"calls.json")):
            stats=SessionStats(durable=True)
            stats.record_error(APIConnectionError(request=self.request),model="unused",player_input="Look",latency_ms=3)
            data=json.loads(Path(logs.STATS_FILE).read_text())
            self.assertEqual(data["failed_calls"],1)
            self.assertFalse(data["calls"][0]["usage_available"])
            self.assertEqual(list(Path(directory).glob(".stats-*")),[])


if __name__ == "__main__":
    unittest.main()
