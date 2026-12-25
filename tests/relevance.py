"""Points decide the order of facts and threads. No provider calls."""

from pathlib import Path
import tempfile
import time
import unittest

from game import logs
from game.engine import EngineState, NPCRecord, PlayerCharacter
from game.memory import CampaignStore
from game.relevance import Scene, points
from game.schema import EntityProposal, FactProposal, HookProposal, NarratorMemoryProposals, RelationProposal
from game.session import GameSession


class CrowdedMarketTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(Path(directory.name) / "campaign.sqlite3")
        self.state = EngineState(PlayerCharacter("Ada", "", ""), location="Market")
        self.session = GameSession(self.state, self.store, None, "unused", logs._state_to_dict)
        self.addCleanup(self.session.close)
        for name in ("Dorota", *(f"Stallholder{n}" for n in range(60))):
            self.state.npcs[name.lower()] = NPCRecord(name.lower(), name, location="Market")
        self.commit(new_entities=[EntityProposal(temporary_id="new:ilka", kind="person", name="Ilka"),
                                  EntityProposal(temporary_id="new:far", kind="person", name="Faraway")])
        self.dorota, self.ilka = self.store.resolve_alias("Dorota"), self.store.resolve_alias("Ilka")
        self.commit(
            facts=[FactProposal(subject_ref=self.dorota, text="Dorota holds the sea-glass lamp for Ada.",
                                due_day=90, due_time="18:00"),
                   FactProposal(subject_ref=self.ilka, text="Ilka keeps the toll ledger."),
                   FactProposal(subject_ref=self.store.resolve_alias("Faraway"), text="Faraway owns a mill.")],
            relations=[RelationProposal(action="establish", subject_ref=self.ilka, relation="sister of",
                                        object_ref=self.dorota)],
            hooks=[HookProposal(action="open", title="Missing ledger pages", anchor_ref=self.dorota)])
        for batch in range(13):
            self.commit(facts=[FactProposal(
                subject_ref=self.store.resolve_alias(f"Stallholder{n}"),
                text=f"Rumour {batch}-{n} about crate {batch * n}.") for n in range(batch, batch + 24)])
        self.state.active_npc = "dorota"

    def commit(self, **proposals):
        before = logs._state_to_dict(self.state)
        self.state.session_turn += 1
        self.session.record_turn("Wait.", "Time passes.", {}, before,
                                 memory_proposals=NarratorMemoryProposals(**proposals))

    def facts(self, player_input):
        started = time.perf_counter()
        context = self.session.context(player_input)
        self.elapsed = time.perf_counter() - started
        block = next(b for b in context.world if b.startswith("RECORDED FACTS"))
        return [line for line in block.splitlines()[1:]], context

    def test_old_promise_and_a_sister_outrank_three_hundred_rumours(self):
        self.state.session_turn += 200
        lines, _ = self.facts("Is it still being kept for me?")
        self.assertGreater(len(lines), 250)
        self.assertIn("sea-glass lamp", lines[0])
        self.assertTrue(any("Ilka: Ilka keeps the toll ledger" in line for line in lines))
        self.assertFalse(any("Faraway" in line for line in lines))
        self.assertLess(self.elapsed, 0.25)

    def test_what_the_player_mentions_moves_up(self):
        lines, _ = self.facts("I ask who is moving crate 144.")
        self.assertIn("crate 144", "\n".join(lines[:3]))

    def test_each_record_is_sent_once(self):
        _, context = self.facts("I ask Dorota about the lamp.")
        everything = "\n".join([*context.index, *(b for b in context.world if not b.startswith("DEADLINES")),
                                context.retrieved])
        self.assertEqual(everything.count("holds the sea-glass lamp"), 1)
        self.assertEqual(everything.count("Missing ledger pages"), 2)  # the index, and Dorota's own record

    def test_a_score_can_be_explained(self):
        scene = Scene(turn=300, words=frozenset({"lamp"}), focus=frozenset({"npc:d"}))
        self.assertEqual(points(scene, "npc:d", {"lamp", "glass"}, turn=2, commitment=3),
                         {"named": 0, "here": 3, "tied": 0, "words": 1, "commitment": 3, "recent": 2})


if __name__ == "__main__":
    unittest.main()
