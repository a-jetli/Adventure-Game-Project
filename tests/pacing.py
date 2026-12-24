"""Saved story-pacing signals and prompt delivery. No provider calls."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from game import logs, packet
from game.engine import EngineState, NPCRecord, PlayerCharacter
from game.game_logic import (
    build_prompt_sections, call_llm, campaign_system_prompt, load_system_prompt, _RESPONSE_SCHEMA_TEXT,
)
from game.memory import CampaignStore, MemoryValidationError, StoryActivity
from game.schema import (
    EntityProposal, FactProposal, HookProposal, LLMResponse, MemoryRequest,
    NarratorMemoryProposals, RelationProposal, TrinketItem,
)
from game.session import CampaignContext, GameSession


class PacingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(Path(directory.name) / "save.sqlite3")
        self.state = EngineState(PlayerCharacter("Ada", "mechanic", "wry", "steampunk"))
        self.session = GameSession(self.state, self.store, None, "unused", logs._state_to_dict)
        self.addCleanup(self.session.close)

    def turn(self, *hooks):
        before = logs._state_to_dict(self.state)
        self.state.session_turn += 1
        self.session.record_turn(
            "Look around.", "The foreman speaks.", {}, before,
            memory_proposals=NarratorMemoryProposals(hooks=list(hooks)),
        )

    def open_thread(self, title="The missing shipment"):
        self.turn(HookProposal(action="open", title=title, summary="Find the delayed cargo."))
        with self.store._connect() as db:
            return db.execute("SELECT id FROM hooks WHERE title = ?", (title,)).fetchone()[0]

    def test_empty_history_and_stalled_scene(self):
        activity = self.store.story_activity()
        self.assertEqual(activity, StoryActivity())
        opening = packet.format_story_pacing(activity, 0)
        self.assertNotIn("Scenery alone is not enough", opening)
        stalled = packet.format_story_pacing(activity, packet.STORY_STALL_TURNS)
        self.assertIn("No threads recorded in 4 completed turns", stalled)
        self.assertIn("one usable new thread", stalled)

    def test_new_thread_gets_room_and_duplicate_open_is_not_another_thread(self):
        self.open_thread()
        self.assertIn("Give the recently introduced threads room", self.session.context().pacing)
        self.turn(HookProposal(action="open", title="The missing shipment"))
        activity = self.store.story_activity()
        self.assertEqual(activity.open_threads, 1)
        self.assertEqual(activity.last_opened_turn, 1)
        self.assertEqual(activity.last_updated_turn, 2)
        self.assertIn("Recently pursued thread", self.session.context().pacing)

    def test_recent_pursuit_takes_priority_over_age_of_thread(self):
        hook = self.open_thread()
        for _ in range(4):
            self.turn()
        self.turn(HookProposal(action="reinforce", hook_ref=hook, summary="Question the dock foreman."))
        pacing = self.session.context().pacing
        self.assertIn("Turns since last new thread: 5", pacing)
        self.assertIn(hook, pacing)
        self.assertIn("Avoid unrelated new threads", pacing)
        self.assertNotIn("Scenery alone is not enough", pacing)
        for _ in range(packet.STORY_STALL_TURNS):
            self.turn()
        pacing = self.session.context().pacing
        self.assertNotIn("Recently pursued thread", pacing)
        self.assertIn("Advance a relevant existing thread", pacing)

    def test_resolved_thread_leaves_focus_without_forgetting_progress(self):
        hook = self.open_thread()
        self.turn(HookProposal(action="reinforce", hook_ref=hook))
        self.turn(HookProposal(action="resolve", hook_ref=hook))
        activity = self.store.story_activity()
        self.assertEqual(activity.open_threads, 0)
        self.assertEqual(activity.last_updated_turn, 3)
        self.assertIsNone(activity.recent_thread)
        self.assertNotIn("Scenery alone is not enough", self.session.context().pacing)

    def test_soft_limit_suppresses_new_suggestions_without_discarding_history(self):
        for number in range(packet.STORY_THREAD_SOFT_LIMIT):
            self.open_thread(f"Shipment {number}")
        self.assertIn("rather than introduce another", self.session.context().pacing)
        self.open_thread("A real additional commitment")
        self.assertEqual(self.store.story_activity().open_threads, 21)
        self.assertEqual(len(self.store.recent_turns()), 21)

    def test_reload_uses_committed_timing_and_archived_sources(self):
        hook = self.open_thread()
        self.turn(HookProposal(action="reinforce", hook_ref=hook))
        activity = self.store.story_activity()
        reopened = CampaignStore(self.store.path)
        self.assertEqual(reopened.story_activity(), activity)
        with patch.object(reopened, "recent_turns", return_value=[]):
            self.assertEqual(reopened.story_activity(), activity)
        loaded = logs.state_from_dict(reopened.load_state())[0]
        self.assertEqual(loaded.session_turn, 2)

    def test_failed_turn_cannot_reset_pacing(self):
        self.open_thread()
        before = self.store.story_activity()
        with patch.object(self.store, "_upsert_state", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.open_thread("Must not be saved")
        self.assertEqual(self.store.story_activity(), before)
        self.assertEqual(len(self.store.recent_turns()), 1)

    def test_invalid_hook_reference_is_rejected(self):
        from game.identity import new_stable_id

        with self.assertRaises(MemoryValidationError):
            self.session.prepare_memory(NarratorMemoryProposals(hooks=[
                HookProposal(action="reinforce", hook_ref=new_stable_id("hook"))
            ]))
        self.assertEqual(self.store.story_activity(), StoryActivity())

    def test_old_source_timing_does_not_restart_when_record_is_added_later(self):
        for _ in range(5):
            self.turn()
        memory = self.session.prepare_memory(NarratorMemoryProposals(hooks=[
            HookProposal(action="open", title="An earlier offer")
        ]))
        with self.store._connect() as db:
            self.store._write_narrator_memory(db, memory, source_turn_id=1, now="2026-10-04")
        pacing = self.session.context().pacing
        self.assertIn("Turns since last new thread: 4", pacing)
        self.assertIn("Scenery alone is not enough", pacing)

    def test_pacing_reaches_initial_and_lookup_pass_but_not_combat_aftermath(self):
        for _ in range(5):
            self.turn()
        client = Mock()
        client.chat.completions.parse.return_value = Mock(
            usage=None, choices=[Mock(message=Mock(parsed=LLMResponse(
                mode="narrate", narrative="A courier calls to you."
            )))],
        )
        context = self.session.context()
        self.assertEqual(context.with_turn("The fight ends.").pacing, context.pacing)
        for final in (False, True):
            call_llm(client, load_system_prompt(), self.state, "Walk into the hallway.",
                     context=context, force_situation="movement", allow_context_request=not final)
            prompt = client.chat.completions.parse.call_args.kwargs['messages'][1]['content']
            self.assertIn(context.pacing, prompt)
            self.assertGreater(prompt.index("STORY PACING"), prompt.index("PLAYER INPUT:"))
        call_llm(client, load_system_prompt(), self.state, "The fight ends.",
                 context=context, force_situation="aftermath", allow_context_request=False)
        prompt = client.chat.completions.parse.call_args.kwargs['messages'][1]['content']
        self.assertNotIn("STORY PACING", prompt)

    def test_clock_and_system_allowance(self):
        self.state.time_of_day = 10.5
        self.assertIn("TIME: 10:30, morning", self.state.to_prompt_string())
        rules = campaign_system_prompt(load_system_prompt(), self.state.player)
        size = packet.estimate_tokens(rules) + packet.estimate_tokens(_RESPONSE_SCHEMA_TEXT)
        self.assertLessEqual(size, packet.SYSTEM_BUDGET)


class FirstCallContextTests(unittest.TestCase):
    """What the first narrator call is shown, in what order, and what gives way."""

    setUp = PacingTests.setUp

    def commit(self, **proposals):
        before = logs._state_to_dict(self.state)
        self.state.session_turn += 1
        self.session.record_turn("Wait.", "Time passes.", {}, before,
                                 memory_proposals=NarratorMemoryProposals(**proposals))

    def carry_borrowed_key(self, text="On loan from Patch until tonight.", **fact):
        """Patch lent a key. Nell gave a coin. Both facts live on the items."""
        self.state.location = "Workshop"
        self.state.npcs = {
            "patch": NPCRecord(id="patch", name="Patch Morrow", aliases=["Patch"], location="Docks"),
            "nell": NPCRecord(id="nell", name="Nell", location="Docks")}
        self.state.trinkets = [TrinketItem(name="Brass key"), TrinketItem(name="Lucky coin"),
                               TrinketItem(name="Plain thimble")]
        self.session.context()
        self.key, self.coin, self.thimble = (
            self.store.resolve_alias(item.name) for item in self.state.trinkets)
        self.patch, self.nell = (self.store.resolve_alias(name) for name in ("Patch", "Nell"))
        self.commit(facts=[
            FactProposal(subject_ref=self.key, text=text, **fact),
            FactProposal(subject_ref=self.coin, text="A parting gift from Nell."),
            FactProposal(subject_ref=self.thimble, text="Dented on one side.")])

    def packet(self, player_input, context=None, **kwargs):
        context = context or self.session.context(player_input)
        return packet.build_context_packet("RULES", build_prompt_sections(
            self.state, player_input, "dialogue", context=context, **kwargs))

    def test_naming_the_lender_recalls_the_carried_loan(self):
        self.carry_borrowed_key()
        question = "What did I borrow from Patch?"
        self.assertNotIn("On loan", self.store.automatic_recall(question))
        memory = self.packet(question).section("memory").text
        self.assertIn("On loan from Patch until tonight.", memory)
        self.assertIn(self.key, memory)
        self.assertIn(self.patch, memory)
        self.assertNotIn("parting gift", memory)
        self.assertNotIn("Dented", memory)

    def test_stored_relationship_links_an_item_without_naming_anyone(self):
        self.carry_borrowed_key(text="Due back tonight.")
        question = "What did I borrow from Patch?"
        self.assertNotIn("Due back", self.session.context(question).retrieved)
        self.commit(relations=[RelationProposal(
            action="establish", subject_ref=self.key, relation="borrowed from", object_ref=self.patch)])
        recalled = self.session.context(question).retrieved
        self.assertIn("Due back tonight.", recalled)
        self.assertNotIn("parting gift", recalled)

    def test_lender_in_the_room_recalls_the_loan_unnamed(self):
        self.carry_borrowed_key()
        self.assertEqual(self.session.context("I sit down.").retrieved, "")
        self.state.npcs["patch"].location = "Workshop"
        self.commit()
        recalled = self.session.context("I sit down.").retrieved
        self.assertIn("On loan from Patch", recalled)
        self.assertNotIn("parting gift", recalled)

    def test_item_no_longer_carried_is_not_recalled(self):
        self.carry_borrowed_key()
        self.state.trinkets = [item for item in self.state.trinkets if item.name != "Brass key"]
        self.assertNotIn("CARRIED ITEMS", self.session.context("What did I borrow from Patch?").retrieved)

    def test_hidden_fact_neither_links_nor_loses_its_mark(self):
        self.carry_borrowed_key(text="Patch stole this from the mayor.", visibility="hidden")
        self.assertNotIn("stole", self.session.context("I ask about Patch.").retrieved)
        self.commit(facts=[FactProposal(subject_ref=self.key, text="On loan from Patch.")])
        recalled = self.session.context("I ask about Patch.").retrieved
        self.assertIn("Patch stole this from the mayor. [hidden]", recalled)
        self.assertNotIn("stole", "".join(fact["text"] for fact in self.store.known_facts()))

    def test_disputed_link_is_marked(self):
        self.carry_borrowed_key()
        fact = next(f["id"] for f in self.store.known_facts() if f["subject_id"] == self.key)
        self.commit(facts=[FactProposal(action="dispute", fact_ref=fact, text="Patch sold it outright.")])
        recalled = self.session.context("I ask about Patch.").retrieved
        self.assertIn("On loan from Patch until tonight. [DISPUTED]", recalled)

    def test_requested_records_lead_and_input_recall_follows(self):
        self.carry_borrowed_key()
        recalled = self.session.context("Ask Patch.", retrieved="REQUESTED RECORD").retrieved
        self.assertTrue(recalled.startswith("REQUESTED RECORD"))
        self.assertIn("On loan from Patch", recalled)
        self.assertEqual(self.session.context(retrieved="REQUESTED RECORD").retrieved, "REQUESTED RECORD")

    def test_thread_changes_leave_the_prompt_prefix_alone(self):
        self.commit(hooks=[HookProposal(action="open", title="The missing shipment", summary="Find it.")])
        with self.store._connect() as db:
            hook = db.execute("SELECT id FROM hooks").fetchone()[0]
        before = self.packet("Wait.").user_message()
        memory = self.session.prepare_memory(NarratorMemoryProposals(hooks=[
            HookProposal(action="reinforce", hook_ref=hook, summary="The foreman lied.")]))
        with self.store._connect() as db:
            self.store._write_narrator_memory(db, memory, source_turn_id=1, now="2026-12-13")
        after = self.packet("Wait.").user_message()
        self.assertNotEqual(before, after)
        stable = before.index("ENGINE STATE:")
        self.assertIn("RECENT TURNS", before[:stable])
        self.assertEqual(before[:stable], after[:stable])
        self.assertIn(f"{hook} | open | The missing shipment: The foreman lied.", after[stable:])

    def test_pressure_drops_scenery_before_deadlines_ids_and_threads(self):
        context = CampaignContext(
            index=("RECENT UNFINISHED THREADS:\n- hook:one",),
            world=("WHERE THEY ARE:\n" + "scenery " * 3000, "QUESTS:\n" + "errand " * 3000,
                   "STABLE MEMORY IDS FOR CURRENT ENGINE STATE:\n- Patch [npc:one]",
                   "DEADLINES: overdue does not mean fulfilled.\n- fact:one"))
        state = self.packet("Wait.", context).section("state")
        self.assertLessEqual(state.tokens, packet.STATE_BUDGET)
        for kept in ("ENGINE STATE:", "npc:one", "fact:one", "hook:one"):
            self.assertIn(kept, state.text)
        self.assertNotIn("errand", state.text)

    def test_named_document_outlives_the_others(self):
        self.state.trinkets = [
            TrinketItem(name="Old ledger", text="figures " * 4000),
            TrinketItem(name="Billing notice", text="Pay by noon. " * 100 + "Signed, Nell.")]
        state = self.packet("Read the notice.").section("state").text
        self.assertIn("Signed, Nell.", state)
        self.assertNotIn("figures", state)

    def test_cut_documents_are_never_called_complete(self):
        self.state.trinkets = [TrinketItem(name="Ledger", text="figures " * 9000 + "LAST LINE")]
        self.session.context()
        item = self.store.resolve_alias("Ledger")
        retrieved = self.session.retrieve(MemoryRequest(entity_ids=[item]))
        self.assertIn("full saved text", retrieved)
        memory = self.packet("Continue.", CampaignContext(retrieved=retrieved)).section("memory")
        self.assertIn("figures", memory.text)
        self.assertNotIn("LAST LINE", memory.text)
        self.assertNotIn("full saved text", memory.text)
        self.assertIn("PARTIAL", memory.text)
        self.assertLessEqual(memory.tokens, packet.MEMORY_BUDGET)

    def test_every_cut_point_is_honest(self):
        text = (packet.format_document("Note", "Short body.")
                + "\n- fact:one | Patch: He stole it. [hidden]\n- fact:two | Nell: Kind.")
        full = packet.estimate_tokens(text)
        for budget in range(full):
            cut = packet._truncate(text, budget)
            with self.subTest(budget=budget):
                self.assertLessEqual(packet.estimate_tokens(cut), budget)
                if "full saved text" in cut:
                    self.assertIn("Short body.", cut)
                if "stole" in cut:
                    self.assertIn("[hidden]", cut)

    def test_large_first_call_recall_is_shortened_not_dropped(self):
        recall = "FIRST RECORD\n" + "\n".join(f"- fact:{n} | detail" for n in range(6000))
        memory = self.packet("Wait.", CampaignContext(retrieved=recall)).section("memory")
        self.assertIn("FIRST RECORD", memory.text)
        self.assertTrue(memory.truncated)


if __name__ == "__main__":
    unittest.main()
