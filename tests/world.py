"""World review queueing, grounding, and acceptance. No provider calls."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openai.lib._parsing import type_to_response_format_param

from game import config, logs
from game.session import GameSession
from game.engine import EngineState, NPCRecord, PlayerCharacter, TrinketData
from game.memory import (
    MAX_BACKGROUND_ATTEMPTS, CampaignStore, CompactionProposal, CompactionWorker,
)
from game.packet import format_local_world
from game.schema import (
    EntityProposal, FactProposal, HookProposal, MemoryRequest, NarratorMemoryProposals,
)
from game.stats import SessionStats
from game.world import (
    JOB_KIND, WorldReviewOutput, apply_world_review, claim_world_review, propose_world_review, queue_world_review,
)

TEXT = "Rourke hires two dock hands to watch the old ferry."


class FakeClient:
    def __init__(self, make):
        self.make, self.calls = make, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self.parse))

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        # The same conversion the SDK performs before it sends a strict schema.
        type_to_response_format_param(kwargs["response_format"])
        parsed = kwargs["response_format"].model_validate(self.make())
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=20,
                                prompt_tokens_details=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))], usage=usage)


class WorldReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(Path(directory.name) / "save.sqlite3")
        self.state = EngineState(PlayerCharacter("Will Voss", "courier", "dry"))
        self.state.location = "Harbor"
        self.state.trinkets = [TrinketData("Brass Seal", "")]
        self.state.npcs = {
            "rourke": NPCRecord("rourke", "Rourke", location="Mill"),
            "mara": NPCRecord("mara", "Mara", location="Harbor"),
        }

    def turn(self, narrative="Rain falls.", changes=None, **proposals):
        self.state.session_turn += 1
        return self.store.commit_completed_turn(
            state_data=logs._state_to_dict(self.state), player_name=self.state.player.name,
            current_turn=self.state.session_turn, player_input="Wait.",
            narrative=narrative, state_changes={}, accepted_changes=changes or {},
            narrator_memory=self.store.prepare_narrator_memory(
                NarratorMemoryProposals(**proposals)),
        )

    def play_to(self, number):
        while self.state.session_turn < number:
            self.turn()

    def open_debt(self):
        """Rourke is offscreen; Mara and the seal are with the player."""
        self.turn()
        rourke = self.store.resolve_alias("Rourke")
        self.turn("Rourke swears he will find who cut the ferry loose. Mara listens.",
                  hooks=[HookProposal(action="open", title="The cut ferry",
                                      summary="Rourke wants the culprit.",
                                      anchor_ref=rourke)])
        return rourke

    def claimed(self):
        self.open_debt()
        self.play_to(10)
        self.assertIsNotNone(queue_world_review(self.store))
        return claim_world_review(self.store)

    def output(self, candidate, text=TEXT, kind="development", index=0):
        return WorldReviewOutput(outcome="developments", developments=[{
            "basis_id": candidate.bases[index].id, "kind": kind, "text": text}])

    def apply(self, candidate, output):
        return apply_world_review(self.store, CompactionProposal(candidate, output))

    def rows(self, sql, *params):
        with self.store._connect() as db:
            return [tuple(row) for row in db.execute(sql, params)]

    def hidden(self):
        return self.rows("SELECT subject_id, text FROM facts WHERE visibility = 'hidden'")

    def error(self, candidate):
        return self.store.background_job(candidate.job_id)["error"]

    def test_queues_once_only_on_a_tenth_turn(self):
        self.open_debt()
        while self.state.session_turn < 9:
            self.assertIsNone(queue_world_review(self.store))
            self.turn()
        self.assertIsNone(queue_world_review(self.store))
        self.turn()
        job = queue_world_review(self.store)
        self.assertEqual(queue_world_review(self.store), job)
        self.assertEqual(self.rows("SELECT job_kind FROM background_jobs"), [(JOB_KIND,)])

    def test_session_drains_one_review_on_close_and_respects_opt_out(self):
        self.open_debt()
        self.play_to(9)
        self.state.player.setting = "Industrial harbor. No magic."
        client = FakeClient(lambda: {"outcome": "developments", "developments": [
            {"basis_id": "basis-1", "kind": "development", "text": TEXT}
        ]})
        stats = SessionStats()
        with patch.object(config, "WORLD_REVIEWS", True):
            session = GameSession(self.state, self.store, client, "fake", logs._state_to_dict, stats)
            before = logs._state_to_dict(self.state)
            self.state.session_turn += 1
            session.record_turn("Wait.", "The tide rises.", {}, before)
            session._worker._future.result(timeout=5)
            session.close()
        self.assertEqual(stats.total_calls, 1)
        self.assertIn(self.state.player.setting, client.calls[0]["messages"][1]["content"])
        self.assertIn(TEXT, self.store.automatic_recall("Rourke"))
        self.play_to(19)
        with patch.object(config, "WORLD_REVIEWS", False):
            session = GameSession(self.state, self.store, client, "fake", logs._state_to_dict, stats)
            before = logs._state_to_dict(self.state)
            self.state.day += 1
            self.state.session_turn += 1
            session.record_turn("Rest.", "A new day.", {}, before)
            session.finish_background(timeout_seconds=5)
            session.close()
        self.assertEqual(len(client.calls), 1)

    def test_quiet_interval_or_no_open_situation_queues_nothing(self):
        self.play_to(10)
        self.assertIsNone(queue_world_review(self.store))  # people moved, nothing is open
        self.open_debt()
        self.play_to(20)
        self.assertIsNotNone(queue_world_review(self.store))
        self.play_to(30)
        self.assertIsNone(queue_world_review(self.store))  # still open, nothing changed
        self.turn(changes={"day": {"before": 1, "after": 2}, "time_of_day": {}})
        self.play_to(40)
        self.assertIsNotNone(queue_world_review(self.store))

    def test_old_save_reviews_only_its_latest_interval(self):
        self.open_debt()
        self.play_to(39)
        self.assertIsNone(queue_world_review(self.store))
        self.turn(changes={"day": {}})
        queue_world_review(self.store)
        self.assertEqual(len(self.rows("SELECT id FROM background_jobs")), 1)
        candidate = claim_world_review(self.store)
        self.assertEqual([turn.turn_number for turn in candidate.turns], list(range(31, 41)))
        self.assertIsNone(claim_world_review(self.store))

    def test_superseded_job_is_stopped_without_a_call(self):
        self.open_debt()
        self.play_to(10)
        job = queue_world_review(self.store)
        self.play_to(20)
        self.assertIsNone(claim_world_review(self.store))
        self.assertEqual(self.store.background_job(job)["status"], "failed")
        self.assertEqual(self.store.background_job(job)["attempts"], 0)
        self.assertEqual(self.store.requeue_retryable_jobs(), 0)

    def test_bases_exclude_the_player_their_items_and_company(self):
        self.turn()
        self.store.ensure_entities([("person", "Will Voss", ()), ("item", "Brass Seal", ())])
        self.turn("Rourke, Mara, and Will Voss argue over the Brass Seal at the Harbor.",
                  hooks=[HookProposal(action="open", title="The seal")])
        self.play_to(10)
        queue_world_review(self.store)
        candidate = claim_world_review(self.store)
        self.assertEqual([basis.subject for basis in candidate.bases], ["Rourke"])

    def test_accepted_through_worker_and_returns_as_hidden_context(self):
        candidate = self.claimed()
        output = self.output(candidate)
        client, stats = FakeClient(lambda: output.model_dump()), SessionStats()
        worker = CompactionWorker(
            lambda item: propose_world_review(client, item, "fake", stats))
        self.addCleanup(worker.close)
        before = self.store.load_state()
        self.assertTrue(worker.submit(candidate))
        worker._future.result(timeout=5)
        [proposal] = worker.drain()
        self.assertIsNone(proposal.error)
        self.assertTrue(apply_world_review(self.store, proposal))
        self.assertTrue(apply_world_review(self.store, proposal))  # rerun writes nothing

        rourke = self.store.resolve_alias("Rourke")
        self.assertEqual(self.hidden(), [(rourke, TEXT)])
        self.assertEqual(self.store.load_state(), before)
        self.assertEqual(self.rows("SELECT status FROM hooks"), [("open",)])
        self.assertEqual((stats.total_calls, stats.calls[0].player_input),
                         (1, "[world-review]"))
        prompt = client.calls[0]["messages"][1]["content"]
        self.assertIn("The cut ferry", prompt)
        self.assertIn("SOURCE ID 10", prompt)

        result = json.loads(self.store.background_job(candidate.job_id)["result_json"])
        [source] = result["provenance"]
        self.assertEqual(source["source_turn_id"], 2)
        self.assertIn(source["evidence"], self.store.turns_by_id([2])[0].narrative)
        self.assertEqual(source["situation_id"], candidate.bases[0].situation_id)
        self.assertEqual(self.rows("SELECT origin, source_turn_id, evidence FROM facts "
                                   "WHERE id = ?", source["fact_id"]),
                         [("worker", 2, source["evidence"])])

        self.assertIn(f"{TEXT} [hidden]", self.store.automatic_recall("Find Rourke."))
        search = self.store.retrieve_request(MemoryRequest(queries=["dock hands"]))
        self.assertIn(f"{TEXT} [hidden]", search.text)
        local = "\n".join(format_local_world(self.store.local_world("Mill")))
        self.assertIn(f"{TEXT} (HIDDEN", local)
        self.assertNotIn(TEXT, str(self.store.known_facts()))

    def test_no_change_is_accepted_without_records(self):
        candidate = self.claimed()
        self.assertTrue(self.apply(candidate, WorldReviewOutput(outcome="no_change")))
        self.assertEqual(self.hidden(), [])
        job = self.store.background_job(candidate.job_id)
        self.assertEqual(job["status"], "accepted")
        self.assertEqual(json.loads(job["result_json"])["output"]["outcome"], "no_change")

    def test_invalid_text_is_rejected_then_retried_with_feedback_up_to_the_cap(self):
        candidate = self.claimed()
        bad = ("Rourke hears that Will agreed to help.", "Rourke waits for you.",
               "Rourke follows the player.")
        self.assertEqual(len(bad), MAX_BACKGROUND_ATTEMPTS)
        for number, text in enumerate(bad, 1):
            self.assertFalse(self.apply(candidate, self.output(candidate, text)))
            self.assertIn("mentions the player", self.error(candidate))
            requeued = self.store.requeue_retryable_jobs()
            self.assertEqual(requeued, int(number < MAX_BACKGROUND_ATTEMPTS))
            if requeued:
                candidate = claim_world_review(self.store)
                self.assertIn("mentions the player", candidate.previous_error)
        self.assertIsNone(claim_world_review(self.store))
        self.assertEqual(len(self.store.background_job_attempts(candidate.job_id)), 3)
        self.assertEqual(self.hidden(), [])

    def test_player_name_does_not_ban_an_ordinary_word(self):
        candidate = self.claimed()
        self.assertTrue(self.apply(candidate, self.output(
            candidate, "Rourke will search the mill records.", "plan")))
        self.assertEqual(self.hidden()[0][1],
                         "Plan, not carried out: Rourke will search the mill records.")

    def test_mismatched_outcome_and_unknown_basis_are_rejected(self):
        for output in (
            WorldReviewOutput(outcome="developments"),
            WorldReviewOutput(outcome="no_change", developments=[
                {"basis_id": "basis-1", "kind": "plan", "text": TEXT}]),
            WorldReviewOutput(outcome="developments", developments=[
                {"basis_id": "basis-99", "kind": "plan", "text": TEXT}]),
        ):
            with self.subTest(output=output):
                candidate = (claim_world_review(self.store)
                             if self.store.requeue_retryable_jobs() else self.claimed())
                self.assertFalse(self.apply(candidate, output))
                self.assertIn("invalid world review proposal", self.error(candidate))

    def test_arrangement_allows_a_plan_but_not_a_completion(self):
        self.turn()
        rourke = self.store.resolve_alias("Rourke")
        self.turn("Rourke promises to bring the ledger tomorrow.", facts=[FactProposal(
            subject_ref=rourke, text="Rourke promised to bring the ledger.",
            due_day=2, due_time="09:00")])
        self.play_to(10)
        queue_world_review(self.store)
        candidate = claim_world_review(self.store)
        self.assertFalse(self.apply(candidate, self.output(
            candidate, "Rourke brought the ledger.")))
        self.assertIn("only a plan", self.error(candidate))
        self.store.requeue_retryable_jobs()
        candidate = claim_world_review(self.store)
        self.assertTrue(self.apply(candidate, self.output(
            candidate, "Rourke intends to copy two pages first.", "plan")))
        self.assertEqual(self.rows(
            "SELECT status FROM facts WHERE text = 'Rourke promised to bring the ledger.'"),
            [("active",)])

    def test_changes_during_the_call_reject_the_whole_result_without_retry(self):
        def close_hook():
            hook = self.rows("SELECT id FROM hooks")[0][0]
            self.turn(hooks=[HookProposal(action="resolve", hook_ref=hook)])

        def new_fact():
            self.turn(facts=[FactProposal(subject_ref=self.store.resolve_alias("Rourke"),
                                          text="Rourke is in jail.")])

        def subject_moves():
            self.state.npcs["rourke"].location = "Jail"
            self.turn()

        def player_arrives():
            self.state.location = "Mill"
            self.turn()

        for change in (close_hook, new_fact, subject_moves, player_arrives):
            with self.subTest(change=change.__name__):
                self.setUp()
                candidate = self.claimed()
                change()
                self.assertFalse(self.apply(candidate, self.output(candidate)))
                self.assertTrue(self.error(candidate).startswith("stale source revision"))
                self.assertEqual(self.hidden(), [])
                self.assertEqual(self.store.requeue_retryable_jobs(), 0)

    def test_unrelated_turn_does_not_reject_and_duplicates_are_skipped(self):
        candidate = self.claimed()
        self.turn("A gull lands.")
        self.assertTrue(self.apply(candidate, self.output(candidate)))
        self.turn(changes={"day": {}})
        self.play_to(20)
        queue_world_review(self.store)
        candidate = claim_world_review(self.store)
        self.assertIn(TEXT, "\n".join(candidate.records))
        self.assertTrue(self.apply(candidate, self.output(candidate)))
        self.assertEqual(len(self.hidden()), 1)

    def test_one_bad_development_writes_nothing(self):
        candidate = self.claimed()
        output = self.output(candidate)
        output.developments += self.output(candidate, "You see Rourke.").developments
        self.assertFalse(self.apply(candidate, output))
        self.assertEqual(self.hidden(), [])

    def test_worker_error_is_recorded_and_retryable(self):
        candidate = self.claimed()
        self.assertFalse(apply_world_review(
            self.store, CompactionProposal(candidate, None, "timeout")))
        [attempt] = self.store.background_job_attempts(candidate.job_id)
        self.assertEqual((attempt["outcome"], attempt["error"]), ("worker_error", "timeout"))
        self.assertEqual(self.store.requeue_retryable_jobs(), 1)

    def test_bad_payload_fails_instead_of_blocking_the_queue(self):
        self.open_debt()
        self.play_to(10)
        job = queue_world_review(self.store)
        with self.store._connect() as db:
            db.execute("UPDATE background_jobs SET payload_json = '{}'")
        self.assertIsNone(claim_world_review(self.store))
        self.assertEqual(self.store.background_job(job)["error"], "invalid job payload")


if __name__ == "__main__":
    unittest.main()
