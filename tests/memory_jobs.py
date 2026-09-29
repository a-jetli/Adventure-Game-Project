"""Background job and turn-save failure checks. No provider calls."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from game import logs
from game.engine import EngineState, PlayerCharacter
from game.identity import new_stable_id
from game.memory import (
    ArcSummaryOutput, CampaignStore, CompactionProposal,
    _fallback_story_output, _utc_now,
)
from game.session import GameSession


class MemoryJobTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(Path(directory.name) / "campaign.sqlite3")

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


if __name__ == "__main__":
    unittest.main()
