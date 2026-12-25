"""Fact consequences: rules made once by the narrator, enforced by Python. No network."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from game import consequences, logs
from game.engine import EngineState, PlayerCharacter
from game.memory import CampaignStore
from game.schema import (
    EntityProposal, FactProposal, FactRule, HookProposal, NarratorMemoryProposals,
    RelationProposal, RuleEffect, StateChanges,
)
from game.session import GameSession
from tests import world as world_tests

HOLD = "Dorota holds the brass lamp for the player."
SHELF = "The lamp is back on the shelf, for sale."


def rule(when, *effects, **trigger):
    return FactRule(when=when, then=[RuleEffect(kind=kind, **fields) for kind, fields in effects], **trigger)


END_SELF = ("end_fact", {"ref": "self"})


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "campaign.sqlite3"
        self.open(CampaignStore(self.path),
                  EngineState(PlayerCharacter("Ada", "", ""), location="Hall", coin=30, time_of_day=8))
        self.state.day = 10
        self.commit(memory=NarratorMemoryProposals(new_entities=[
            EntityProposal(temporary_id="new:dorota", kind="person", name="Dorota"),
            EntityProposal(temporary_id="new:lamp", kind="item", name="Brass lamp"),
            EntityProposal(temporary_id="new:cellar", kind="location", name="Cellar"),
            EntityProposal(temporary_id="new:hall", kind="location", name="Hall")]))
        self.ids = {name: self.store.resolve_alias(name) for name in ("Dorota", "Brass lamp", "Cellar")}

    def open(self, store, state):
        self.store, self.state = store, state
        self.session = GameSession(state, store, None, "unused", logs._state_to_dict)
        self.addCleanup(self.session.close)

    def commit(self, changes=None, memory=None):
        before = logs._state_to_dict(self.state)
        self.state.apply_state_changes(changes or StateChanges())
        return self.session.record_turn("Act.", "Scene.", {}, before, memory_proposals=memory)

    def fact(self, *rules, text=HOLD, subject="Dorota", **fields):
        turn = self.commit(memory=NarratorMemoryProposals(facts=[FactProposal(
            subject_ref=self.ids[subject], text=text, consequences=list(rules), **fields)]))
        return self.rows("SELECT id FROM facts WHERE text=?", text)[0][0], turn

    def rows(self, sql, *params):
        with self.store._connect() as db:
            return [tuple(row) for row in db.execute(sql, params)]

    def status(self, fact_id):
        return self.rows("SELECT status FROM facts WHERE id=?", fact_id)[0][0]

    def refusals(self):
        return [row[0] for row in self.rows("SELECT refusal FROM fact_consequences WHERE refusal IS NOT NULL")]

    def snapshot(self):
        return [self.rows(sql) for sql in (
            "SELECT id, status, visibility, ended_turn_id FROM facts ORDER BY id",
            "SELECT * FROM fact_changes ORDER BY id",
            "SELECT id, status FROM hooks ORDER BY id",
            "SELECT id, status FROM entity_relations ORDER BY id",
            "SELECT id, fired_turn_id FROM fact_consequences ORDER BY id")]


class LampTests(Base):
    def lamp(self):
        return self.fact(
            rule("deadline", END_SELF, ("establish_fact", {"ref": self.ids["Brass lamp"], "text": SHELF})),
            rule("acquired", END_SELF, ref=self.ids["Brass lamp"]),
            due_day=10, due_time="18:00")

    def test_deadline_ends_the_hold_and_puts_the_lamp_on_sale_after_reload(self):
        hold, _ = self.lamp()
        self.assertIn("Due day 10 at 18:00", self.store.deadline_context(10, 8))
        self.commit(StateChanges(set_time_of_day="17:59"))
        self.assertEqual(self.status(hold), "active")
        turn = self.commit(StateChanges(set_time_of_day="18:00"))
        self.assertEqual(self.status(hold), "ended")
        self.assertEqual(self.rows("SELECT status, origin, source_turn_id FROM facts WHERE text=?", SHELF),
                         [("active", "engine", turn)])
        self.assertEqual(self.rows("SELECT action, source_turn_id FROM fact_changes WHERE fact_id=? ORDER BY id",
                                   hold)[-1], ("end", turn))
        before = self.snapshot()
        state, _ = logs.state_from_dict(CampaignStore(self.path).load_state())
        self.open(CampaignStore(self.path), state)
        self.assertEqual(self.snapshot(), before)
        self.commit(StateChanges(set_time_of_day="20:00"))
        self.assertEqual(len(self.rows("SELECT 1 FROM facts WHERE text=?", SHELF)), 1)

    def test_buying_the_lamp_first_means_it_never_goes_back_on_sale(self):
        hold, _ = self.lamp()
        turn = self.commit(StateChanges(inventory={"trinkets_add": [{"name": "Brass lamp"}]}))
        self.assertEqual(self.rows("SELECT status, ended_turn_id FROM facts WHERE id=?", hold), [("ended", turn)])
        self.commit(StateChanges(set_time_of_day="19:00"))
        self.assertEqual(self.rows("SELECT 1 FROM facts WHERE text=?", SHELF), [])

    def test_buying_the_lamp_in_the_turn_the_hold_expires_keeps_it_sold(self):
        hold, _ = self.lamp()
        self.commit(StateChanges(set_time_of_day="19:00", inventory={"trinkets_add": [{"name": "Brass lamp"}]}))
        self.assertEqual(self.status(hold), "ended")
        self.assertEqual(self.rows("SELECT 1 FROM facts WHERE text=?", SHELF), [])

    def test_failed_save_rolls_back_rules_and_their_effects(self):
        hold, _ = self.lamp()
        before = self.snapshot()
        with patch.object(self.store, "_upsert_state", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.commit(StateChanges(set_time_of_day="18:00"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.load_state()["time_of_day"], 8)

    def test_firing_again_and_reopening_change_nothing(self):
        self.lamp()
        turn = self.commit(StateChanges(set_time_of_day="18:00"))
        before = self.snapshot()
        with self.store._connect() as db:
            consequences.fire(db, consequences.world(db, logs._state_to_dict(self.state)), turn, "now")
            consequences.initialize(db)
        CampaignStore(self.path)
        self.assertEqual(self.snapshot(), before)


class TriggerEffectTests(Base):
    def thread(self):
        self.commit(memory=NarratorMemoryProposals(hooks=[HookProposal(
            action="open", title="Dorota's debt", anchor_ref=self.ids["Dorota"])]))
        return self.rows("SELECT id FROM hooks")[0][0]

    def test_triggers_and_effects_fire_in_a_chain(self):
        hook = self.thread()
        self.commit(memory=NarratorMemoryProposals(relations=[RelationProposal(
            action="establish", subject_ref=self.ids["Dorota"], relation="guards",
            object_ref=self.ids["Brass lamp"])]))
        secret, _ = self.fact(text="Dorota hid a key in the lamp.", visibility="hidden")
        anchor, _ = self.fact(text="Dorota is waiting in the hall.")
        self.fact(rule("player_at", ("reveal_fact", {"ref": secret}), ("end_fact", {"ref": anchor}),
                       ref=self.ids["Cellar"]), text="A draft in the cellar shows the hiding place.")
        self.fact(rule("fact_ended", ("lapse_thread", {"ref": hook}), ref=anchor),
                  text="Dorota will wait only while she is in the hall.")
        self.fact(rule("thread_closed", ("end_relation", {"ref": self.ids["Dorota"], "text": "guards",
                                                         "object_ref": self.ids["Brass lamp"]}), ref=hook),
                  text="Dorota guards the lamp until the debt is settled.")
        self.assertEqual(self.refusals(), [])
        turn = self.commit(StateChanges(location="Cellar"))
        self.assertEqual(self.rows("SELECT visibility FROM facts WHERE id=?", secret), [("known",)])
        self.assertEqual(self.status(anchor), "ended")
        self.assertEqual(self.rows("SELECT status, closed_turn_id FROM hooks"), [("abandoned", turn)])
        self.assertEqual(self.rows("SELECT status FROM entity_relations WHERE relation='guards'"), [("ended",)])
        self.assertEqual(self.rows("SELECT count(*) FROM fact_consequences WHERE fired_turn_id=?", turn), [(3,)])
        self.assertEqual(sorted(self.rows("SELECT action FROM fact_changes WHERE source_turn_id=?", turn)),
                         [("end",), ("reveal",)])

    def test_round_cap_stops_a_long_chain(self):
        for number in range(4):
            self.commit(memory=NarratorMemoryProposals(hooks=[HookProposal(action="open", title=f"Thread {number}")]))
        hooks = [row[0] for row in self.rows("SELECT id FROM hooks ORDER BY rowid")]
        start, _ = self.fact(text="Start.")
        # Each rule is older than the one that triggers it, so each link needs a new round.
        for number in (2, 1, 0):
            self.fact(rule("thread_closed", ("lapse_thread", {"ref": hooks[number + 1]}), ref=hooks[number]),
                      text=f"Link {number}.")
        self.fact(rule("fact_ended", ("lapse_thread", {"ref": hooks[0]}), ref=start), text="First link.")
        self.commit(memory=NarratorMemoryProposals(facts=[FactProposal(action="end", fact_ref=start)]))
        status = lambda: [self.rows("SELECT status FROM hooks WHERE id=?", hook)[0][0] for hook in hooks]
        self.assertEqual(status(), ["abandoned"] * 3 + ["open"])
        self.commit()
        self.assertEqual(status(), ["abandoned"] * 4)


class RefusalTests(Base):
    def refused(self, *rules, held=False, **fields):
        if held:
            self.commit(StateChanges(inventory={"trinkets_add": [{"name": "Brass lamp"}]}))
        turns = len(self.rows("SELECT id FROM turns"))
        fact, _ = self.fact(*rules, **fields)
        self.assertEqual(len(self.rows("SELECT id FROM turns")), turns + 1)
        self.assertEqual(self.status(fact), "active")
        self.assertEqual(len(self.refusals()), len(rules))
        return self.refusals()

    def cases(self):
        hook_closed = "hook:" + "0" * 32
        return [
            ("unknown trigger", rule("someday", END_SELF)),
            ("coin, hp, inventory", rule("deadline", ("give_coin", {}), day=11, time="09:00")),
            ("coin, hp, inventory", rule("hp_drop", END_SELF)),
            ("never resolve", rule("deadline", ("resolve_thread", {"ref": hook_closed}), day=11, time="09:00")),
            ("not an item", rule("acquired", END_SELF, ref=self.ids["Dorota"])),
            ("not a location", rule("player_at", END_SELF, ref=self.ids["Brass lamp"])),
            ("unknown rule entity", rule("acquired", END_SELF, ref="new:missing")),
            ("not a fact ID", rule("deadline", ("end_fact", {"ref": self.ids["Dorota"]}), day=11, time="09:00")),
            ("unknown or already ended", rule("deadline", ("end_fact", {"ref": "fact:" + "0" * 32}),
                                              day=11, time="09:00")),
            ("unknown or already closed", rule("thread_closed", END_SELF, ref=hook_closed)),
            ("already passed", rule("deadline", END_SELF, day=10, time="08:00")),
            ("own end", rule("fact_ended", ("lapse_thread", {"ref": hook_closed}), ref="self")),
            ("one to three", FactRule(when="deadline", day=11, time="09:00", then=[])),
            ("HH:MM", rule("deadline", END_SELF, day=11, time="25:00")),
            ("fact with due_day", rule("deadline", END_SELF)),
            ("takes no text", rule("deadline", ("end_fact", {"ref": "self", "text": "x"}), day=11, time="09:00")),
        ]

    def test_each_bad_rule_is_dropped_and_the_turn_kept(self):
        for index, (reason, _) in enumerate(self.cases()):
            with self.subTest(reason=reason):
                self.setUp()
                self.assertIn(reason, self.refused(self.cases()[index][1])[0])

    def test_trigger_already_true_or_duplicate_fact_is_refused(self):
        self.assertIn("already holds", self.refused(rule("acquired", END_SELF, ref=self.ids["Brass lamp"]),
                                                     held=True)[0])
        self.setUp()
        self.commit(StateChanges(location="Cellar"))
        self.assertIn("already there", self.refused(rule("player_at", END_SELF, ref=self.ids["Cellar"]))[0])
        self.setUp()
        self.fact(text=SHELF, subject="Brass lamp")
        self.assertIn("already active", self.refused(rule(
            "deadline", ("establish_fact", {"ref": self.ids["Brass lamp"], "text": SHELF}),
            day=11, time="09:00"))[0])

    def test_good_rule_beside_a_bad_one_is_kept(self):
        fact, _ = self.fact(rule("someday", END_SELF), rule("deadline", END_SELF, day=10, time="09:00"))
        self.assertEqual(len(self.refusals()), 1)
        self.commit(StateChanges(set_time_of_day="09:00"))
        self.assertEqual(self.status(fact), "ended")

    def test_rules_on_an_existing_fact_are_dropped_not_the_turn(self):
        fact, _ = self.fact()
        self.commit(memory=NarratorMemoryProposals(facts=[FactProposal(
            action="reveal", fact_ref=fact, consequences=[rule("deadline", END_SELF, day=11, time="09:00")])]))
        self.assertIn("newly established", self.refusals()[0])


class OldSaveTests(Base):
    def test_legacy_fact_rules_migrate_once_and_still_fire(self):
        timed, _ = self.fact(due_day=10, due_time="09:00")
        held, _ = self.fact(text="Dorota keeps the lamp behind the counter.")
        with self.store._connect() as db:
            db.execute("DROP TABLE fact_consequences")
            db.execute("UPDATE fact_rules SET expires_at_deadline=1 WHERE fact_id=?", (timed,))
            db.execute("INSERT INTO fact_rules (fact_id, end_on_acquisition_id) VALUES (?, ?)",
                       (held, self.ids["Brass lamp"]))
        self.store = CampaignStore(self.path)
        CampaignStore(self.path)
        self.session.store = self.store
        self.assertEqual(sorted(self.rows("SELECT trigger_kind FROM fact_consequences")),
                         [("acquired",), ("deadline",)])
        self.commit(StateChanges(set_time_of_day="09:00", inventory={"trinkets_add": [{"name": "Brass lamp"}]}))
        self.assertEqual((self.status(timed), self.status(held)), ("ended", "ended"))


class PlanExpiryTests(unittest.TestCase):
    _review = world_tests.WorldReviewTests
    setUp, turn, play_to, open_debt = _review.setUp, _review.turn, _review.play_to, _review.open_debt
    claimed, output, apply, rows = _review.claimed, _review.output, _review.apply, _review.rows

    def plan(self):
        candidate = self.claimed()
        self.assertTrue(self.apply(candidate, self.output(candidate, "Rourke will search the mill.", "plan")))
        return self.rows("SELECT id FROM facts WHERE visibility='hidden'")[0][0]

    def status(self, fact):
        return self.rows("SELECT status, ended_turn_id FROM facts WHERE id=?", fact)[0]

    def close_thread(self):
        hook = self.rows("SELECT id FROM hooks")[0][0]
        return self.turn(hooks=[HookProposal(action="resolve", hook_ref=hook)])

    def test_plan_ends_when_its_thread_closes(self):
        plan = self.plan()
        self.turn()
        self.assertEqual(self.status(plan)[0], "active")
        turn = self.close_thread()
        self.assertEqual(self.status(plan), ("ended", turn))
        self.assertEqual(self.rows("SELECT action, source_turn_id FROM fact_changes WHERE fact_id=? ORDER BY id",
                                   plan)[-1], ("end", turn))

    def test_plan_ends_after_fourteen_game_days(self):
        plan = self.plan()
        self.state.day += 13
        self.turn()
        self.assertEqual(self.status(plan)[0], "active")
        self.state.day += 1
        turn = self.turn()
        self.assertEqual(self.status(plan), ("ended", turn))

    def test_an_event_that_already_happened_never_expires(self):
        candidate = self.claimed()
        self.assertTrue(self.apply(candidate, self.output(candidate, "Rourke burned the mill.", "development")))
        event = self.rows("SELECT id FROM facts WHERE visibility='hidden'")[0][0]
        CampaignStore(self.store.path)
        self.state.day += 20
        self.close_thread()
        self.assertEqual(self.status(event)[0], "active")

    def test_old_plan_with_a_closed_thread_ends_on_open(self):
        plan = self.plan()
        with self.store._connect() as db:
            db.execute("DELETE FROM fact_consequences")
        turn = self.close_thread()
        self.assertEqual(self.status(plan)[0], "active")
        CampaignStore(self.store.path)
        CampaignStore(self.store.path)
        self.assertEqual(self.status(plan), ("ended", turn))
        self.assertEqual(len(self.rows("SELECT 1 FROM fact_changes WHERE fact_id=? AND action='end'", plan)), 1)

    def test_old_plan_with_an_open_thread_gets_both_rules(self):
        plan = self.plan()
        with self.store._connect() as db:
            db.execute("DELETE FROM fact_consequences")
        CampaignStore(self.store.path)
        CampaignStore(self.store.path)
        self.assertEqual(sorted(self.rows("SELECT trigger_kind FROM fact_consequences WHERE fact_id=?", plan)),
                         [("deadline",), ("thread_closed",)])


if __name__ == "__main__":
    unittest.main()
