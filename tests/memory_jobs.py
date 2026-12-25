"""Background job and turn-save failure checks. No provider calls."""

from concurrent.futures import Future
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from game import logs
from game.engine import EngineState, PlayerCharacter
from game.identity import new_stable_id
from game.memory import (
    ArcEventContext, ArcRefreshCandidate, ArcSummaryOutput, ArchiveCandidate,
    CampaignStore, CompactionProposal, CompactionWorker, _fallback_story_output,
    _parse_worker, _utc_now, compact_candidate, refresh_arc_candidate,
)
from game.session import GameSession
from game.stats import SessionStats


class MemoryJobTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(Path(directory.name) / "campaign.sqlite3")
        small = patch("game.memory.turns_to_archive", lambda history: 15 if len(history) > 30 else 0)
        small.start()
        self.addCleanup(small.stop)

    def test_killed_worker_job_requeues_without_hiding_or_deleting_sources(self):
        for number in range(1,32):
            self.store.append_turn(number,"Wait.","Nothing was collected.",{})
        job = self.store.queue_compaction_job()
        script = """
import os, sys
from game.memory import CampaignStore
store = CampaignStore(sys.argv[1])
candidate = store.claim_background_job()
assert candidate is not None
os._exit(9)
"""
        result = subprocess.run([sys.executable,"-c",script,str(self.store.path)],timeout=10,capture_output=True)
        self.assertEqual(result.returncode,9,result.stderr.decode())
        reopened = CampaignStore(self.store.path)
        self.assertEqual(reopened.background_job(job)["status"],"running")
        self.assertEqual(reopened.recover_interrupted_jobs(),1)
        self.assertEqual(reopened.background_job(job)["status"],"queued")
        self.assertEqual(len(reopened.recent_turns()),31)
        self.assertEqual(len(reopened.turns_by_id(list(range(1,32)))),31)
        candidate = reopened.claim_background_job()
        self.assertEqual(candidate.job_id,job)
        self.assertTrue(reopened.apply_job_compaction(CompactionProposal(candidate,_fallback_story_output(candidate))))
        self.assertEqual(len(reopened.turns_by_id(list(range(1,32)))),31)

    def queue_arc(self):
        turn = self.store.append_turn(
            len(self.store.recent_turns()) + 1, "Look.", "The door is sealed.", {}
        )
        arc, event = new_stable_id("arc"), new_stable_id("event")
        now = _utc_now()
        with self.store._connect() as db:
            db.execute(
                "INSERT INTO arcs (id,title,summary,status,created_at,updated_at) "
                "VALUES (?,?,?,'open',?,?)",
                (arc, "The passage", "Keep this summary.", now, now),
            )
            db.execute(
                "INSERT INTO events (id,title,summary,first_turn_id,last_turn_id,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (event, "Sealed door", "The door is sealed.", turn, turn, now),
            )
            db.execute(
                "INSERT INTO event_sources (event_id,turn_id,evidence) VALUES (?,?,?)",
                (event, turn, "The door is sealed."),
            )
            db.execute(
                "INSERT INTO arc_events (arc_id,event_id,position) VALUES (?,?,0)",
                (arc, event),
            )
            job = self.store._queue_arc_refresh_in_transaction(db, arc, now)
        return arc, job

    def make_stale(self, job):
        with self.store._connect() as db:
            db.execute(
                "UPDATE background_jobs SET source_revision = source_revision + 1 "
                "WHERE id = ?", (job,),
            )

    def test_stale_queued_arc_is_rejected_and_next_job_starts(self):
        arc, stale_job = self.queue_arc()
        self.make_stale(stale_job)
        _, next_job = self.queue_arc()
        candidate = self.store.claim_background_job()
        self.assertEqual(candidate.job_id, next_job)
        job = self.store.background_job(stale_job)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "stale source revision")
        self.assertEqual(job["attempts"], 0)
        self.assertEqual(self.store.requeue_retryable_jobs(), 0)
        rejection = self.store.background_job_attempts(stale_job)
        self.assertEqual(len(rejection), 1)
        self.assertEqual(rejection[0]["outcome"], "validation_rejected")
        self.assertIsNone(rejection[0]["output_json"])
        with self.store._connect() as db:
            summary = db.execute("SELECT summary FROM arcs WHERE id = ?", (arc,)).fetchone()[0]
        self.assertEqual(summary, "Keep this summary.")
        self.assertEqual(len(self.store.recent_turns()), 2)

    def test_arc_that_becomes_stale_during_call_keeps_previous_summary(self):
        arc, job = self.queue_arc()
        candidate = self.store.claim_background_job()
        self.make_stale(job)
        accepted = self.store.apply_arc_summary(CompactionProposal(
            candidate, ArcSummaryOutput(
                summary="This must not replace the old summary.",
                covered_event_ids=list(candidate.event_ids),
                covered_source_turn_ids=list(candidate.turn_ids),
            ),
        ))
        self.assertFalse(accepted)
        self.assertEqual(self.store.background_job(job)["status"], "failed")
        with self.store._connect() as db:
            summary = db.execute("SELECT summary FROM arcs WHERE id = ?", (arc,)).fetchone()[0]
        self.assertEqual(summary, "Keep this summary.")

    def test_scheduling_failures_do_not_fail_saved_turn_and_retry(self):
        for failure in ("queue", "submit"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                store = CampaignStore(Path(directory) / "save.sqlite3")
                state = EngineState(PlayerCharacter("Ada", "traveller", "plain"))
                session = GameSession(state, store, None, "unused", logs._state_to_dict)
                try:
                    for number in range(1, 31):
                        store.append_turn(number, "Wait.", "Time passes.", {})
                    state.session_turn = 30
                    session.save()
                    before = logs._state_to_dict(state)
                    state.session_turn = 31
                    target, method = (
                        (store, "queue_compaction_job") if failure == "queue"
                        else (session._worker, "submit")
                    )
                    with patch.object(target, method, side_effect=RuntimeError("dispatch unavailable")):
                        turn_id = session.record_turn("Look.", "The door is sealed.", {}, before)
                    self.assertEqual(turn_id, 31)
                    self.assertEqual(store.load_state()["session_turn"], 31)
                    self.assertEqual(state.session_turn, 31)
                    self.assertEqual(len(store.recent_turns()), 31)
                    with store._connect() as db:
                        running = db.execute(
                            "SELECT COUNT(*) FROM background_jobs WHERE status = 'running'"
                        ).fetchone()[0]
                    self.assertEqual(running, 0)
                    if failure == "submit":
                        with store._connect() as db:
                            self.assertEqual(db.execute(
                                "SELECT attempts FROM background_jobs"
                            ).fetchone()[0], 0)
                    with patch.object(session._worker, "_compact", side_effect=_fallback_story_output):
                        messages = session.apply_background_results()
                        self.assertTrue(any("scheduling failed" in text for text in messages))
                        session._worker._future.result(timeout=2)
                        messages = session.apply_background_results()
                    self.assertTrue(any("Stored story memory" in text for text in messages))
                    self.assertFalse(any("scheduling failed" in text for text in messages))
                    self.assertEqual(len(store.recent_turns()), 16)
                    with store._connect() as db:
                        self.assertEqual(db.execute(
                            "SELECT attempts FROM background_jobs"
                        ).fetchone()[0], 1)
                    session.save()
                    self.assertEqual(CampaignStore(store.path).load_state()["session_turn"], 31)
                    self.assertEqual(len(store.turns_by_id(list(range(1, 32)))), 31)
                finally:
                    session.close()

    def test_actual_commit_failure_still_raises_and_rolls_back(self):
        state = EngineState(PlayerCharacter("Ada", "traveller", "plain"))
        session = GameSession(state, self.store, None, "unused", logs._state_to_dict)
        self.addCleanup(session.close)
        session.save()
        before = logs._state_to_dict(state)
        state.session_turn = 1
        with patch.object(self.store, "_upsert_state", side_effect=sqlite3.OperationalError("disk full")), \
             patch.object(session, "start_compaction_if_needed") as schedule:
            with self.assertRaises(sqlite3.OperationalError):
                session.record_turn("Look.", "The door is sealed.", {}, before)
            schedule.assert_not_called()
        self.assertEqual(self.store.recent_turns(), [])
        self.assertEqual(self.store.load_state(), before)

    def test_parse_worker_logs_success_usage_and_returns_completion(self):
        self.store.append_turn(1, "Look.", "The door is sealed.", {})
        candidate = ArchiveCandidate(1, tuple(self.store.recent_turns()))
        usage = SimpleNamespace(
            prompt_tokens=120, completion_tokens=30,
            prompt_tokens_details=SimpleNamespace(cached_tokens=45),
        )
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(parsed=_fallback_story_output(candidate)))],
            usage=usage,
        )
        client, stats = Mock(), SessionStats()
        client.chat.completions.parse.return_value = completion

        returned = _parse_worker(client, stats, "[custom]", model="m-worker")
        self.assertIs(returned, completion)
        self.assertEqual(stats.total_calls, 1)
        self.assertEqual(stats.failed_calls, 0)
        rec = stats.calls[0]
        self.assertTrue(rec.success and rec.usage_available)
        self.assertEqual((rec.turn, rec.player_input, rec.model), (-1, "[custom]", "m-worker"))
        self.assertEqual((rec.input_tokens, rec.output_tokens, rec.cached_input_tokens), (120, 30, 45))
        self.assertGreaterEqual(rec.latency_ms, 0)

        # compact_candidate and refresh_arc_candidate log once each, with accurate usage_available.
        story_stats = SessionStats()
        compact_candidate(client, candidate, "m-story", session_stats=story_stats)
        self.assertEqual(story_stats.total_calls, 1)
        self.assertTrue(story_stats.calls[0].usage_available)
        self.assertEqual(story_stats.calls[0].player_input, "[story-memory]")

        arc_cand = ArcRefreshCandidate(
            revision=1, job_id=new_stable_id("job"), schema_version=6,
            arc_id=new_stable_id("arc"), title="Passage",
            events=(ArcEventContext(new_stable_id("event"), "Door", "Sealed.", 0, (1,)),),
            turns=candidate.turns,
        )
        arc_out = ArcSummaryOutput(summary="Door stays sealed.", covered_event_ids=list(arc_cand.event_ids),
                                   covered_source_turn_ids=[1])
        client.chat.completions.parse.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(parsed=arc_out))], usage=None,
        )
        arc_stats = SessionStats()
        self.assertEqual(refresh_arc_candidate(client, arc_cand, "m-arc", session_stats=arc_stats), arc_out)
        self.assertEqual(arc_stats.total_calls, 1)
        self.assertEqual(arc_stats.failed_calls, 0)
        self.assertFalse(arc_stats.calls[0].usage_available)
        self.assertEqual(arc_stats.calls[0].player_input, "[arc-summary]")

    def test_parse_worker_records_none_parsed_failure_once_with_usage_flag(self):
        for usage, expected_available in ((dict(prompt_tokens=50, completion_tokens=10), True), (None, False)):
            client, stats = Mock(), SessionStats()
            client.chat.completions.parse.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(parsed=None))], usage=usage,
            )
            with self.assertRaises(RuntimeError):
                _parse_worker(client, stats, "[story-memory]", model="m-fail")
            self.assertEqual((stats.total_calls, stats.failed_calls), (1, 1))
            self.assertEqual(stats.calls[0].usage_available, expected_available)

    def test_compaction_worker_single_future_drain_error_and_close(self):
        started, release = threading.Event(), threading.Event()
        outcomes = [ValueError("bad batch"), "ok"]

        def compact(_candidate):
            started.set()
            release.wait(2)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        worker = CompactionWorker(compact)
        self.addCleanup(worker.close)
        self.assertFalse(hasattr(worker, "_results"))
        candidate = ArchiveCandidate(revision=1, turns=())

        self.assertTrue(worker.submit(candidate))
        self.assertTrue(started.wait(2))
        self.assertTrue(worker.busy)
        self.assertEqual(worker.drain(), [])
        self.assertFalse(worker.submit(candidate))

        release.set()
        worker._future.result(timeout=2)
        self.assertTrue(worker.busy)
        self.assertFalse(worker.submit(candidate))

        drained = worker.drain()
        self.assertEqual(len(drained), 1)
        self.assertIsNone(drained[0].output)
        self.assertEqual(drained[0].error, "bad batch")
        self.assertEqual(worker.drain(), [])
        self.assertFalse(worker.busy)

        # Next submission works, drains once, and close preserves cancelled/shutdown semantics.
        self.assertTrue(worker.submit(candidate))
        worker._future.result(timeout=2)
        second = worker.drain()
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].output, "ok")
        self.assertEqual(worker.drain(), [])

        cancelled = Future()
        cancelled.cancel()
        worker._future = cancelled
        self.assertEqual(worker.drain(), [])
        self.assertFalse(worker.busy)

        worker.close()
        with self.assertRaises(RuntimeError):
            worker.submit(candidate)


if __name__ == "__main__":
    unittest.main()
