"""Small response-safety and NPC placement checks. No provider calls."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from pydantic import ValidationError

from game import logs, packet
from game.engine import EngineState, NPCRecord, PlayerCharacter
from game.game_logic import build_prompt_sections, campaign_system_prompt, load_system_prompt, _RESPONSE_SCHEMA_TEXT
from game.memory import (
    ArchiveCandidate, CampaignStore, WorkerArcContext, WorkerEntityContext, WorkerHookContext,
    _fallback_story_output, _worker_response_format, compact_candidate,
)
from game.schema import (
    ArmorItem, EnemyDescriptor, EntityProposal, FactProposal,
    MAX_COMBAT_STAT, NarratorMemoryProposals,
    HookProposal, MemoryRequest, NPCUpdate, RelationProposal, StateChanges, TrinketItem, WeaponItem,
)
from game.session import GameSession


class NumericSafetyTests(unittest.TestCase):
    def test_exact_sleep_time_and_midnight_wrap(self):
        state = EngineState(PlayerCharacter("Ada", "", "", "cyberpunk"), time_of_day=10)
        state.apply_state_changes(StateChanges(set_time_of_day="12:30", action_type="long"))
        self.assertEqual(state.time_of_day, 12.5)
        self.assertEqual(state.day, 1)
        state.apply_state_changes(StateChanges(set_time_of_day="06:15"))
        self.assertEqual(state.time_of_day, 6.25)
        self.assertEqual(state.day, 2)
        state.apply_state_changes(StateChanges(set_time_of_day="12:37"))
        self.assertIn("TIME: 12:37", state.to_prompt_string())
        state.apply_state_changes(StateChanges(advance_days=2, set_time_of_day="13:45"))
        self.assertEqual(state.time_of_day, 13.75)
        self.assertEqual(state.day, 4)
        for value in ("24:00", "12:60", "9:00", "13:00 tomorrow"):
            with self.subTest(time=value), self.assertRaises(ValidationError):
                StateChanges(set_time_of_day=value)

    def test_invalid_numbers_are_rejected(self):
        enemy = dict(enemy_type="guard", difficulty="easy", count=1,
                     hp=20, armor=0, damage_range=6)
        for value in (-1, 0, MAX_COMBAT_STAT + 1, float("inf"), float("nan")):
            with self.subTest(weapon_damage=value), self.assertRaises(ValidationError):
                WeaponItem(name="gun", damage_range=value)
        for value in (-1, MAX_COMBAT_STAT + 1, float("inf"), float("nan")):
            with self.subTest(armor=value), self.assertRaises(ValidationError):
                ArmorItem(name="vest", armor_value=value)
        for field in ("hp", "damage_range", "armor", "count"):
            bad = [-1, float("inf"), float("nan")]
            if field != "count":
                bad.append(MAX_COMBAT_STAT + 1)
            if field != "armor":
                bad.append(0)
            for value in bad:
                with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                    EnemyDescriptor(**(enemy | {field: value}))
        with self.assertRaises(ValidationError):
            StateChanges(advance_days=-1)

    def test_valid_boundaries_and_negative_deltas_still_work(self):
        WeaponItem(name="gun", damage_range=MAX_COMBAT_STAT)
        ArmorItem(name="unarmored", armor_value=0)
        EnemyDescriptor(enemy_type="guard", difficulty="easy",
                        count=50, hp=1, armor=0, damage_range=1)
        state = EngineState(PlayerCharacter("Ada", "", ""), hp=50, coin=100)
        state.apply_state_changes(StateChanges(hp_delta=-10, coin_delta=-25))
        self.assertEqual((state.hp, state.coin), (40, 75))

    def test_real_campaign_notes_fit_with_larger_schema(self):
        player = PlayerCharacter("Cedar Rosewood", "mid level corpo dude.",
            "a little grim but hopefull", "Cyberpunk dystopia a-la night city",
            "Start me in a giant mega skyscraper. Be extremely vivid with descriptions "
            "of environments and make conversations long and with back and forth "
            "from both the player and the npcs.")
        size = packet.estimate_tokens(campaign_system_prompt(load_system_prompt(), player))
        size += packet.estimate_tokens(_RESPONSE_SCHEMA_TEXT)
        self.assertLessEqual(size, packet.SYSTEM_BUDGET)


class NPCPlacementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(Path(directory.name) / "campaign.sqlite3")
        self.state = EngineState(PlayerCharacter("Ada", "", "", "cyberpunk"), location="Hall")
        self.session = GameSession(self.state, self.store, None, "unused", logs._state_to_dict)
        self.addCleanup(self.session.close)

    def commit(self, changes, proposals=None):
        before = logs._state_to_dict(self.state)
        self.state.apply_state_changes(changes)
        return self.session.record_turn("Talk.", "The analyst answers.",
            changes.model_dump(mode="json"), before, memory_proposals=proposals)

    def test_omitted_world_presence_keeps_attached_facts_visible(self):
        proposals = NarratorMemoryProposals(
            new_entities=[EntityProposal(temporary_id="new:yara", kind="person", name="Yara")],
            facts=[FactProposal(action="establish", subject_ref="new:yara",
                                text="Yara knows which badges were disabled.", visibility="known")])
        turn = self.commit(StateChanges(npcs=[NPCUpdate(id="yara", name="Yara", present=True)]), proposals)
        world = self.store.local_world("Hall")
        self.assertEqual([e.name for e in world.present], ["Yara"])
        self.assertTrue(any("badges" in f.text for f in world.facts))
        person = self.store.resolve_alias("Yara", kind="person")
        self.assertEqual(self.store.resolve_alias("yara", kind="person"), person)
        with self.store._connect() as db:
            row = db.execute("SELECT source_turn_id FROM entity_relations").fetchone()
        self.assertEqual(row[0], turn)
        self.assertEqual(self.store.load_state(), logs._state_to_dict(self.state))

    def test_engine_only_npc_gets_sourced_identity_and_move_ends_old_presence(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="yara", name="Yara", present=True)]))
        self.commit(StateChanges(npcs=[NPCUpdate(id="yara", present=True)]))
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM entity_relations").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT created_turn_id FROM entities WHERE kind='person'").fetchone()[0], 1)
        self.commit(StateChanges(npcs=[NPCUpdate(id="yara", location="Pump gallery", present=False)]))
        self.assertEqual(self.store.local_world("Hall").present, ())
        self.assertEqual([e.name for e in self.store.local_world("Pump gallery").present], ["Yara"])
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT ended_turn_id FROM entity_relations WHERE status='ended'").fetchone()[0], 3)

    def test_remote_call_does_not_place_person_in_the_room(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="lead", name="Davi", present=False)]))
        self.assertIsNone(self.state.npcs["lead"].location)
        self.assertEqual(self.store.local_world("Hall").present, ())

    def test_lost_location_ends_old_presence_without_a_new_place(self):
        for number, lost in enumerate(("unknown", " Unknown ", "", "  ")):
            with self.subTest(location=lost):
                npc, name = f"guest-{number}", f"Guest {number}"
                self.commit(StateChanges(npcs=[NPCUpdate(id=npc, name=name, present=True)]))
                self.assertEqual([e.name for e in self.store.local_world("Hall").present], [name])
                turn = self.commit(StateChanges(npcs=[NPCUpdate(id=npc, location=lost, present=False)]))
                self.commit(StateChanges())
                self.assertEqual(self.store.local_world("Hall").present, ())
                person = self.store.resolve_alias(name, kind="person")
                with self.store._connect() as db:
                    links = db.execute("SELECT status, ended_turn_id FROM entity_relations WHERE subject_id=?",
                                       (person,)).fetchall()
                self.assertEqual([tuple(row) for row in links], [("ended", turn)])

    def test_omitted_location_keeps_recorded_presence(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="lead", name="Davi", present=False)]),
            NarratorMemoryProposals(
                new_entities=[EntityProposal(temporary_id="new:lead", kind="person", name="Davi"),
                              EntityProposal(temporary_id="new:dock", kind="location", name="Dock")],
                relations=[RelationProposal(action="establish", subject_ref="new:lead",
                                           relation="present at", object_ref="new:dock")]))
        self.commit(StateChanges(npcs=[NPCUpdate(id="lead", present=False)]))
        self.assertEqual([e.name for e in self.store.local_world("Dock").present], ["Davi"])

    def test_lost_location_does_not_guess_between_people_with_one_name(self):
        for other in (None, "Hall"):
            with self.subTest(other=other):
                self.state.npcs = {
                    "alex-one": NPCRecord(id="alex-one", name="Alex", location="Hall"),
                    "alex-two": NPCRecord(id="alex-two", name="Alex", location=other)}
                self.commit(StateChanges())
                self.commit(StateChanges(npcs=[NPCUpdate(id="alex-one", location="unknown", present=False)]))
                self.assertEqual([e.name for e in self.store.local_world("Hall").present], ["Alex"])
                with self.store._connect() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM entity_relations").fetchone()[0], 1)

    def test_conflicting_proposal_yields_to_accepted_location(self):
        proposals = NarratorMemoryProposals(new_entities=[
            EntityProposal(temporary_id="new:yara", kind="person", name="Yara"),
            EntityProposal(temporary_id="new:elsewhere", kind="location", name="Elsewhere")],
            relations=[RelationProposal(action="establish", subject_ref="new:yara",
                                       relation="present at", object_ref="new:elsewhere")])
        self.commit(StateChanges(npcs=[NPCUpdate(id="yara", name="Yara", present=True)]), proposals)
        self.assertEqual(self.store.local_world("Elsewhere").present, ())
        self.assertEqual([e.name for e in self.store.local_world("Hall").present], ["Yara"])

    def test_placement_writes_roll_back_with_a_failed_save(self):
        with patch.object(self.store, "_upsert_state", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                self.commit(StateChanges(npcs=[NPCUpdate(id="yara", name="Yara", present=True)]))
        with self.store._connect() as db:
            for table in ("turns", "entities", "entity_aliases", "entity_relations"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_thread_ids_available_before_moving_to_its_anchor(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="tessa", name="Tessa", location="Office")]))
        person = self.store.resolve_alias("Tessa", kind="person")
        self.commit(StateChanges(), NarratorMemoryProposals(hooks=[
            HookProposal(action="open", title="Review the renewals", anchor_ref=person)]))
        self.assertEqual(self.store.local_world("Hall").hooks, ())
        with self.store._connect() as db:
            hook = db.execute("SELECT id FROM hooks").fetchone()[0]
        self.assertIn(hook, "\n".join(self.session.context().index))
        self.assertIn(hook, self.store.linked_memory([person]))

    def test_local_facts_include_ids_for_end_or_reveal(self):
        self.commit(StateChanges(), NarratorMemoryProposals(
            new_entities=[EntityProposal(temporary_id="new:hall", kind="location", name="Hall")],
            facts=[FactProposal(subject_ref="new:hall", text="A door is sealed.")]))
        with self.store._connect() as db:
            fact = db.execute("SELECT id FROM facts").fetchone()[0]
        self.assertIn(fact, "\n".join(self.session.context().world))

    def test_saved_document_body_reaches_prompt_and_lookup(self):
        body = "Charges begin next cycle. No posting date is given."
        self.commit(StateChanges(inventory={"trinkets_add": [
            TrinketItem(name="Billing notice", text=body)]}))
        context = self.session.context(player_input="Read the notice exactly.")
        sections = build_prompt_sections(self.state, "Read the notice exactly.", "search", context=context)
        state_section = next(section for section in sections if section.name == "state")
        self.assertIn(body, "\n".join(state_section.blocks))
        item = self.store.resolve_alias("Billing notice", kind="item")
        self.assertIn(body, self.session.retrieve(MemoryRequest(entity_ids=[item])))
        self.assertIn(body, self.session.retrieve(MemoryRequest(
            source_turn_ids=[1], include_source_excerpts=True)))

    def test_compactor_has_room_for_thinking_and_its_result(self):
        self.commit(StateChanges())
        candidate = ArchiveCandidate(1, tuple(self.store.recent_turns()))
        client = Mock()
        client.chat.completions.parse.return_value = Mock(
            choices=[Mock(message=Mock(parsed=_fallback_story_output(candidate)))], usage=None)
        compact_candidate(client, candidate, "unused")
        self.assertEqual(client.chat.completions.parse.call_args.kwargs["max_completion_tokens"], 6000)

    def test_notebook_replacement_survives_commit_and_reload(self):
        self.commit(StateChanges(inventory={"trinkets_add": [
            TrinketItem(name="Notebook", text="First line")]}))
        self.commit(StateChanges(inventory={
            "trinkets_remove": ["Notebook"],
            "trinkets_add": [TrinketItem(name="Notebook", text="First line\nSecond line")]}))
        reloaded, _ = logs.state_from_dict(self.store.load_state())
        self.assertEqual([(t.name, t.text) for t in reloaded.trinkets],
                         [("Notebook", "First line\nSecond line")])
        # An addition by the same name also updates rather than duplicating it.
        self.commit(StateChanges(inventory={"trinkets_add": [
            TrinketItem(name="Notebook", text="Edited line")]}))
        self.assertEqual(len(self.state.trinkets), 1)
        self.commit(StateChanges(inventory={"trinkets_remove": ["Notebook"]}))
        self.assertEqual(self.state.trinkets, [])

    def test_changed_npc_slug_reuses_unambiguous_existing_person(self):
        self.commit(StateChanges(npcs=[NPCUpdate(id="repairer", name="Sal Neri", present=True)]))
        entity = self.store.resolve_alias("Sal Neri", kind="person")
        self.commit(StateChanges(npcs=[NPCUpdate(id="sal-neri", name="Sal Neri", disposition_delta=1)]))
        self.assertEqual(list(self.state.npcs), ["repairer"])
        self.assertEqual(self.state.npcs["repairer"].disposition, 1)
        self.assertEqual(self.store.resolve_alias("Sal Neri", kind="person"), entity)
        self.assertEqual(len(self.store.local_world("Hall").present), 1)

    def test_ambiguous_name_requires_existing_id(self):
        self.state.npcs = {key: NPCRecord(id=key, name="Alex") for key in ("alex-one", "alex-two")}
        self.state.apply_state_changes(StateChanges(npcs=[NPCUpdate(id="alex-one", name="Alex")]))
        self.assertEqual(len(self.state.npcs), 2)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.state.apply_state_changes(StateChanges(npcs=[NPCUpdate(id="alex-new", name="Alex")]))

    def test_first_visit_does_not_depend_on_model_new_flag(self):
        self.commit(StateChanges(location="Previously mentioned shop", location_is_new=False))
        self.commit(StateChanges(location="Hall", location_is_new=False))
        self.commit(StateChanges(location="Previously mentioned shop", location_is_new=True))
        self.assertEqual(self.state.visited_locations.count("Previously mentioned shop"), 1)

    def test_exact_read_reminder_is_near_player_input(self):
        self.commit(StateChanges(inventory={"trinkets_add": [
            TrinketItem(name="Notice", text="No date is printed.")]}))
        sections = build_prompt_sections(self.state, "Read the notice exactly.", "search",
                                         context=self.session.context())
        closing = next(s for s in sections if s.name == "input").blocks[-1]
        self.assertIn("complete saved text", closing)
        self.assertIn("correct that claim", closing)


class EndedFactLookupTests(unittest.TestCase):
    HOLD = "Sal reserved the Blue map for Ada until 09:00."

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(Path(directory.name) / "campaign.sqlite3")
        self.turn = 0

    def commit(self, proposals=None, time_of_day=8):
        self.turn += 1
        return self.store.commit_completed_turn(
            state_data={"day": 1, "time_of_day": time_of_day}, player_name="Ada",
            current_turn=self.turn, player_input=f"Action {self.turn}.",
            narrative=f"Scene {self.turn}.", state_changes={}, accepted_changes={},
            narrator_memory=self.store.prepare_narrator_memory(proposals or NarratorMemoryProposals()))

    def facts(self, subject, *texts):
        return NarratorMemoryProposals(facts=[FactProposal(subject_ref=subject, text=text) for text in texts])

    def expired_hold(self, subject="new:map", visibility="known", older_facts=False):
        """A hold made on turn 5 that expires on turn 7."""
        self.commit(NarratorMemoryProposals(new_entities=[
            EntityProposal(temporary_id="new:hall", kind="location", name="Hall"),
            EntityProposal(temporary_id="new:sal", kind="person", name="Sal"),
            EntityProposal(temporary_id="new:map", kind="item", name="Blue map")]))
        ids = {"new:map": self.store.resolve_alias("Blue map"), "new:sal": self.store.resolve_alias("Sal")}
        while self.turn < 4:
            self.commit(self.facts(ids["new:map"], f"Margin note {self.turn}.") if older_facts else None)
        self.commit(NarratorMemoryProposals(facts=[FactProposal(
            subject_ref=ids[subject], text=self.HOLD, visibility=visibility, due_day=1,
            due_time="09:00", expires_at_deadline=True,
            end_on_acquisition_ref=ids["new:map"] if subject == "new:sal" else None)]))
        self.commit()
        self.assertEqual(self.commit(time_of_day=9), 7)
        return ids["new:map"]

    def sources(self, **request):
        text = self.store.retrieve_request(MemoryRequest(include_source_excerpts=True, **request)).text
        return text, [turn for turn in range(1, self.turn + 1) if f"Scene {turn}." in text]

    def assert_historical(self, text):
        current, _, ended = text.partition("Ended facts")
        self.assertNotIn(self.HOLD, current)
        line = next(line for line in ended.splitlines() if self.HOLD in line)
        self.assertIn("ENDED", line)
        self.assertIn("5", line)
        self.assertIn("7", line)
        return line

    def test_expired_hold_lookup_returns_origin_and_end(self):
        item = self.expired_hold()
        text, turns = self.sources(entity_ids=[item])
        self.assertEqual(turns, [5, 7])
        self.assert_historical(text)
        self.assertNotIn("MISSING", text)
        self.assertNotRegex(text.casefold(), r"\b(sold|sale|bought)\b")
        self.assert_historical(self.store.automatic_recall("Is the Blue map still reserved?"))

    def test_hold_recorded_on_its_holder_is_found_by_item_name(self):
        item = self.expired_hold(subject="new:sal")
        text, turns = self.sources(entity_ids=[item])
        self.assertEqual(turns, [5, 7])
        self.assertIn("Sal:", self.assert_historical(text))

    def test_expired_hold_survives_fact_and_source_caps(self):
        item = self.expired_hold(older_facts=True)
        for number in range(16):
            self.commit(self.facts(item, f"Crease {number} crosses region {number}."), time_of_day=9)
        with self.store._connect() as db:
            extra = [row[0] for row in db.execute(
                "SELECT id FROM facts WHERE status='active' ORDER BY source_turn_id LIMIT 8")]
        for fact in extra:
            self.commit(NarratorMemoryProposals(facts=[FactProposal(action="end", fact_ref=fact)]), time_of_day=9)
        text, turns = self.sources(entity_ids=[item])
        self.assert_historical(text)
        self.assertEqual(len(turns), 12)
        self.assertLessEqual({5, 7}, set(turns))
        self.assertEqual(text.count("[ENDED"), 4)
        # The prompt builder trims long lookups from the end.
        self.assertLess(text.index("Scene 7."), text.index("Scene 2."))

        # Turns left out by the cap exist, so they are not missing.
        text, turns = self.sources(entity_ids=[item], source_turn_ids=list(range(10, 20)))
        self.assertLessEqual({5, 7}, set(turns))
        self.assertNotIn("MISSING", text)

    def test_ended_fact_keeps_its_visibility(self):
        for visibility in ("hidden", "hinted"):
            with self.subTest(visibility=visibility):
                self.setUp()
                item = self.expired_hold(visibility=visibility)
                self.assertIn(f"[{visibility}]", self.assert_historical(self.store.linked_memory([item])))
                self.assertEqual(self.store.known_facts(), [])

    def test_ended_facts_stay_out_of_local_facts_and_other_lookups(self):
        self.expired_hold()
        hall = self.store.resolve_alias("Hall")
        self.commit(self.facts(hall, "The north door is sealed."), time_of_day=9)
        fact = self.store.local_world("Hall").facts[0].id
        self.commit(NarratorMemoryProposals(facts=[FactProposal(action="end", fact_ref=fact)]), time_of_day=9)
        self.assertEqual(self.store.local_world("Hall").facts, ())
        self.assertNotIn("Blue map", self.store.linked_memory([hall]))
        self.assertNotIn("north door", self.store.automatic_recall("Ask about the Blue map."))


class WorkerReferenceTests(unittest.TestCase):
    def test_worker_choices_reject_truncated_and_unknown_valid_ids(self):
        entity = "npc:" + "a" * 32
        hook = "hook:" + "b" * 32
        candidate = ArchiveCandidate(1, (), entities=(WorkerEntityContext(entity, "person", "Sal"),),
            hooks=(WorkerHookContext(hook, "Repair", "Awaiting test", "open", entity, 1, 1),))
        schema = _worker_response_format(candidate)
        data = dict(events=[dict(temporary_id="new:event-1", title="Repair", summary="Sal tests it.",
                                sources=[dict(turn_id=1)], entities=[dict(entity_id=entity)])],
                    facts=[dict(subject_id=entity, text="Sal tests it.", visibility="known", source=dict(turn_id=1))],
                    hooks=[dict(action="reinforce", hook_id=hook, anchor_entity_id=entity, source=dict(turn_id=1))])
        self.assertEqual(schema.model_validate(data).model_dump(mode="json")["facts"][0]["subject_id"], entity)
        definitions = schema.model_json_schema()["$defs"]
        self.assertEqual(definitions["WorkerEntityID"]["enum"], [entity])
        self.assertEqual(definitions["WorkerHookID"]["enum"], [hook])
        for replacement in (entity[:-2], "npc:" + "c" * 32):
            for section, field in (("facts", "subject_id"), ("hooks", "anchor_entity_id")):
                modified = data | {section: [data[section][0] | {field: replacement}]}
                with self.subTest(section=section, value=replacement), self.assertRaises(ValidationError):
                    schema.model_validate(modified)
            modified = data | {"events": [data["events"][0] | {"entities": [dict(entity_id=replacement)]}]}
            with self.assertRaises(ValidationError):
                schema.model_validate(modified)
        with self.assertRaises(ValidationError):
            schema.model_validate(data | {"hooks": [data["hooks"][0] | {"hook_id": "hook:" + "c" * 32}]})
        with self.assertRaises(ValidationError):
            schema.model_validate(data | {"hooks": [data["hooks"][0] | {"hook_id": None}]})
        with self.assertRaises(ValidationError):
            schema.model_validate(data | {"events": [data["events"][0] | {"arc_ref": "arc:renewal-review"}]})

    def test_existing_arcs_are_choices_and_new_arcs_use_temporary_format(self):
        arc = "arc:" + "a" * 32
        schema = _worker_response_format(ArchiveCandidate(1, (),
            arcs=(WorkerArcContext(arc, "Repair", "Work continues.", ()),)))
        event = dict(temporary_id="new:event-1", title="Repair", summary="Work continues.",
                     sources=[dict(turn_id=1)])
        for ref in (arc, "new:arc-repair", None):
            schema.model_validate(dict(events=[event | {"arc_ref": ref}]))
        for ref in ("arc:repair", "arc:" + "b" * 32):
            with self.assertRaises(ValidationError):
                schema.model_validate(dict(events=[event | {"arc_ref": ref}]))

    def test_large_catalogue_keeps_closed_choices_without_enum_overflow(self):
        entities = tuple(WorkerEntityContext(f"npc:{i:032x}", "person", f"Person {i}") for i in range(1001))
        schema = _worker_response_format(ArchiveCandidate(1, (), entities=entities))
        event = dict(temporary_id="new:event-1", title="Wait", summary="Time passes.",
                     sources=[dict(turn_id=1)])
        schema.model_validate(dict(events=[event | {"entities": [dict(entity_id=entities[-1].id)]}]))
        with self.assertRaises(ValidationError):
            schema.model_validate(dict(events=[event | {"entities": [dict(entity_id="npc:" + "f" * 32)]}]))

    def test_empty_catalogues_allow_unlinked_events_but_no_facts(self):
        schema = _worker_response_format(ArchiveCandidate(1, ()))
        data = dict(events=[dict(temporary_id="new:event-1", title="Wait", summary="Time passes.",
                                sources=[dict(turn_id=1)])])
        schema.model_validate(data)
        with self.assertRaises(ValidationError):
            schema.model_validate(data | {"facts": [dict(subject_id="npc:" + "a" * 32,
                text="Invented", visibility="known", source=dict(turn_id=1))]})
