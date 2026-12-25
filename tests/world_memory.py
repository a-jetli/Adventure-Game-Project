import re
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

from pydantic import ValidationError

from game import config, narrator, recall, session as session_mod, view, world
from game.engine import NPCRecord, TrinketData
from game.identity import new_stable_id
from game.memory import CampaignStore, SCHEMA_VERSION
from game.schema import FactRule, LLMResponse, MemoryRequest
from game.world import WorldReviewOutput
from tests.helpers import GameTest, NEW, OPENING, Player, Provider, reply

HOLD = "Dorota holds the brass lamp for the player."
SHELF = "The lamp is back on the shelf, for sale."
END_SELF = ("end_fact", {"ref": "self"})
REVIEW_TEXT = "Rourke hires two dock hands to watch the old ferry."


def rule(when, *effects, **trigger):
    return {"when": when, "then": [{"kind": kind, **fields} for kind, fields in effects], **trigger}


def entity(temp_id, kind, name, *aliases, parent=None):
    return {"temporary_id": temp_id, "kind": kind, "name": name, "aliases": list(aliases), "parent_ref": parent}


def relation(action, subject, name, target, note=""):
    return {"action": action, "subject_ref": subject, "relation": name, "object_ref": target, "note": note}


def review_out(*items):
    return WorldReviewOutput(developments=[
        {"basis_id": basis, "kind": kind, "text": text} for basis, kind, text in items])


class MemoryTest(GameTest):
    def status(self, session, table, record_id):
        return self.rows(session, f"SELECT status FROM {table} WHERE id = ?", record_id)[0]["status"]

    def play_to(self, session, target):
        while session.state.session_turn < target:
            self.turn(session)


class FactAndDeadlineTests(MemoryTest):
    def lamp_session(self, name="Maren"):
        session = self.new_session(self.new_state(location="Hall", coin=30, time_of_day=8.0, day=10), name=name)
        self.turn(session, memory={"new_entities": [
            entity("new:dorota", "person", "Dorota"), entity("new:lamp", "item", "Brass lamp"),
            entity("new:cellar", "location", "Cellar"), entity("new:hall", "location", "Hall")]})
        return session

    def add_fact(self, session, *rules, text=HOLD, subject="Dorota", **fields):
        self.turn(session, memory={"facts": [
            {"subject_ref": self.id_of(session, subject), "text": text, "consequences": list(rules), **fields}]})
        return self.rows(session, "SELECT id FROM facts WHERE text = ?", text)[0]["id"]

    def add_hold(self, session):
        lamp = self.id_of(session, "Brass lamp")
        return self.add_fact(session, rule("deadline", END_SELF, ("establish_fact", {"ref": lamp, "text": SHELF})),
                             rule("acquired", END_SELF, ref=lamp), due_day=10, due_time="18:00")

    def test_a_secret_stays_hidden_until_revealed_and_disputes_keep_both_claims(self):
        session = self.new_session(self.new_state(location="Tessel Quay"))
        self.turn(session, npcs=[{"id": "orla", "name": "Orla Venn", "present": True}])
        orla = self.id_of(session, "Orla Venn")
        self.turn(session, memory={"facts": [
            {"subject_ref": orla, "text": "Orla keeps the harbor ledger."},
            {"subject_ref": orla, "text": "Orla hides a forged pass.", "visibility": "hidden"}]})
        shown = str(view.snapshot(session.state, session.store))
        self.assertTrue("harbor ledger" in shown and "forged pass" not in shown)
        self.assertIn("HIDDEN", self.prompt(session, "I look around."))
        self.assertIn("[hidden]", self.prompt(session, "I speak with Orla."))
        secret = self.rows(session, "SELECT id FROM facts WHERE visibility = 'hidden'")[0]["id"]
        self.turn(session, memory={"facts": [{"action": "reveal", "fact_ref": secret}]})
        self.assertIn("forged pass", str(view.snapshot(session.state, session.store)))
        rival_text = "The pass belongs to the customs clerk."
        self.turn(session, memory={"facts": [{"action": "dispute", "fact_ref": secret, "text": rival_text}]})
        shown = str(view.snapshot(session.state, session.store))
        self.assertTrue("forged pass. (disputed)" in shown and "customs clerk. (disputed)" in shown)
        self.assertIn("DISPUTED", self.prompt(session, "I speak with Orla."))
        rival = self.rows(session, "SELECT id FROM facts WHERE text = ?", rival_text)[0]["id"]
        self.turn(session, memory={"facts": [
            {"action": "confirm", "fact_ref": secret}, {"action": "end", "fact_ref": rival}]})
        shown = str(view.snapshot(session.state, session.store))
        self.assertTrue("Orla hides a forged pass." in shown and "(disputed)" not in shown and "customs clerk" not in shown)
        before = session.state.session_turn
        self.turn(session, memory={"facts": [{"action": "end", "fact_ref": rival}]})
        self.assertEqual(session.state.session_turn, before + 1)

    def test_a_reserved_item_returns_to_the_shelf_at_its_deadline_and_survives_reload(self):
        session = self.lamp_session()
        hold = self.add_hold(session)
        self.assertIn("Due day 10 at 18:00", self.prompt(session))
        self.turn(session, set_time_of_day="17:59")
        self.assertEqual(self.status(session, "facts", hold), "active")
        self.turn(session, set_time_of_day="18:00")
        self.assertEqual(self.status(session, "facts", hold), "ended")
        self.assertEqual(self.rows(session, "SELECT status, origin FROM facts WHERE text = ?", SHELF),
                         [{"status": "active", "origin": "engine"}])
        reloaded = self.new_session(self.saved())
        self.turn(reloaded, set_time_of_day="20:00")
        self.assertEqual(len(self.rows(reloaded, "SELECT id FROM facts WHERE text = ?", SHELF)), 1)

    def test_buying_a_reserved_item_before_or_at_the_deadline_prevents_resale(self):
        for same_turn in (False, True):
            with self.subTest(same_turn=same_turn):
                session = self.lamp_session(name=f"lamp-{same_turn}")
                hold = self.add_hold(session)
                if same_turn:
                    self.turn(session, set_time_of_day="19:00", inventory={"trinkets_add": [{"name": "Brass lamp"}]})
                else:
                    self.turn(session, inventory={"trinkets_add": [{"name": "Brass lamp"}]})
                    self.turn(session, set_time_of_day="19:00")
                self.assertEqual(self.status(session, "facts", hold), "ended")
                self.assertEqual(self.rows(session, "SELECT id FROM facts WHERE text = ?", SHELF), [])

    def test_an_expired_hold_leaves_current_facts_and_stays_in_item_history(self):
        session = self.new_session(self.new_state(location="Hall", time_of_day=8.0, day=1))
        self.turn(session, text="Scene 1.", memory={"new_entities": [
            entity("new:hall", "location", "Hall"), entity("new:sal", "person", "Sal"),
            entity("new:map", "item", "Blue map")]})
        sal, item = self.id_of(session, "Sal"), self.id_of(session, "Blue map")
        for n in range(2, 5):
            self.turn(session, text=f"Scene {n}.", memory={"facts": [{"subject_ref": item, "text": f"Margin note {n}."}]})
        hold_text = "Sal reserved the Blue map until 09:00."
        self.turn(session, text="Scene 5.", memory={"facts": [{
            "subject_ref": sal, "text": hold_text, "due_day": 1, "due_time": "09:00",
            "consequences": [rule("deadline", END_SELF), rule("acquired", END_SELF, ref=item)]}]})
        self.turn(session, text="Scene 6.")
        self.turn(session, text="Scene 7.", set_time_of_day="09:00")
        for n in range(16):
            self.turn(session, text=f"Scene {8 + n}.", memory={"facts": [
                {"subject_ref": item, "text": f"Crease {n} crosses region {n}."}]})
        for row in self.rows(session, "SELECT id FROM facts WHERE subject_id = ? AND status = 'active' "
                             "ORDER BY source_turn_id LIMIT 8", item):
            self.turn(session, memory={"facts": [{"action": "end", "fact_ref": row["id"]}]})
        looked = session.look_up(MemoryRequest(entity_ids=[item], include_source_excerpts=True))
        current, _, ended = looked.partition("Ended facts")
        self.assertTrue(hold_text not in current and hold_text in ended and "Sal:" in ended)
        self.assertTrue("Scene 5." in looked and "Scene 7." in looked and "MISSING" not in looked)
        self.assertEqual(looked.count("[ENDED"), 4)
        self.assertLess(looked.index("Scene 7."), looked.index("Scene 2."))
        self.turn(session, memory={"facts": [
            {"subject_ref": item, "text": "A hidden ink mark fades.", "visibility": "hidden"}]})
        hidden = self.rows(session, "SELECT id FROM facts WHERE visibility = 'hidden'")[0]["id"]
        self.turn(session, memory={"facts": [{"action": "end", "fact_ref": hidden}]})
        self.assertIn("[hidden]", session.look_up(MemoryRequest(entity_ids=[item])))
        self.assertNotIn("hidden ink mark", str(session.store.known_facts()))

    def test_fact_rules_chain_across_events_and_pause_at_the_per_turn_limit(self):
        session = self.lamp_session()
        dorota, lamp, cellar = (self.id_of(session, name) for name in ("Dorota", "Brass lamp", "Cellar"))
        self.turn(session, memory={"hooks": [{"action": "open", "title": "Dorota's debt", "anchor_ref": dorota}],
                                   "relations": [relation("establish", dorota, "guards", lamp)]})
        hook = self.rows(session, "SELECT id FROM hooks")[0]["id"]
        secret = self.add_fact(session, text="Dorota hid a key in the lamp.", visibility="hidden")
        anchor = self.add_fact(session, text="Dorota waits in the hall.")
        self.add_fact(session, rule("player_at", ("reveal_fact", {"ref": secret}), ("end_fact", {"ref": anchor}),
                                    ref=cellar), text="A draft in the cellar shows the hiding place.")
        self.add_fact(session, rule("fact_ended", ("lapse_thread", {"ref": hook}), ref=anchor), text="Only in hall.")
        self.add_fact(session, rule("thread_closed", ("end_relation", {
            "ref": dorota, "text": "guards", "object_ref": lamp}), ref=hook), text="Guards until settled.")
        self.turn(session, location="Cellar")
        self.assertEqual(self.rows(session, "SELECT visibility FROM facts WHERE id = ?", secret)[0]["visibility"], "known")
        self.assertEqual((self.status(session, "facts", anchor), self.status(session, "hooks", hook)), ("ended", "abandoned"))
        self.assertEqual(self.rows(session, "SELECT status FROM entity_relations WHERE relation = 'guards'")[0]["status"], "ended")
        for n in range(4):
            self.turn(session, memory={"hooks": [{"action": "open", "title": f"Thread {n}"}]})
        hooks = [r["id"] for r in self.rows(session, "SELECT id FROM hooks WHERE title LIKE 'Thread %' ORDER BY rowid")]
        start = self.add_fact(session, text="Start.")
        for n in (2, 1, 0):
            self.add_fact(session, rule("thread_closed", ("lapse_thread", {"ref": hooks[n + 1]}), ref=hooks[n]), text=f"Link {n}.")
        self.add_fact(session, rule("fact_ended", ("lapse_thread", {"ref": hooks[0]}), ref=start), text="First link.")
        self.turn(session, memory={"facts": [{"action": "end", "fact_ref": start}]})
        self.assertEqual([self.status(session, "hooks", h) for h in hooks], ["abandoned", "abandoned", "abandoned", "open"])
        self.turn(session)
        self.assertEqual([self.status(session, "hooks", h) for h in hooks], ["abandoned"] * 4)

    def test_broken_fact_rules_are_ignored_while_good_rules_and_turns_stay(self):
        session = self.lamp_session()
        dorota, lamp, cellar = (self.id_of(session, name) for name in ("Dorota", "Brass lamp", "Cellar"))
        self.turn(session, inventory={"trinkets_add": [{"name": "Brass lamp"}]})
        self.turn(session, location="Cellar")
        for i, bad in enumerate((
            rule("someday", END_SELF), rule("deadline", ("give_coin", {}), day=11, time="09:00"),
            rule("deadline", ("resolve_thread", {"ref": new_stable_id("hook")}), day=11, time="09:00"),
            rule("acquired", END_SELF, ref=dorota), rule("acquired", END_SELF, ref=lamp),
            rule("player_at", END_SELF, ref=lamp), rule("player_at", END_SELF, ref=cellar),
            rule("deadline", END_SELF, day=10, time="08:00"), rule("deadline", END_SELF, day=11, time="25:00"),
            rule("deadline", END_SELF), rule("fact_ended", ("lapse_thread", {"ref": new_stable_id("hook")}), ref="self"),
            FactRule(when="deadline", day=11, time="09:00", then=[]).model_dump(),
        )):
            self.add_fact(session, bad, text=f"Bad fact {i}.")
        self.assertEqual(self.rows(session, "SELECT id FROM fact_consequences"), [])
        kept = self.add_fact(session, rule("someday", END_SELF),
                             rule("deadline", END_SELF, day=10, time="09:00"), text="Still valid.")
        self.turn(session, memory={"facts": [
            {"action": "reveal", "fact_ref": kept, "consequences": [rule("deadline", END_SELF, day=11, time="09:00")]}]})
        self.turn(session, set_time_of_day="09:00")
        self.assertEqual(self.status(session, "facts", kept), "ended")

    def test_a_failed_save_undoes_new_facts_rules_and_presence_together(self):
        session = self.lamp_session()
        hold = self.add_hold(session)
        before_turns = len(self.rows(session, "SELECT id FROM turns"))
        with mock.patch.object(session.store, "_save_state", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.turn(session, set_time_of_day="18:00", npcs=[{"id": "yara", "name": "Yara", "present": True}])
        self.assertEqual(len(self.rows(session, "SELECT id FROM turns")), before_turns)
        self.assertEqual(self.status(session, "facts", hold), "active")
        self.assertEqual((self.rows(session, "SELECT id FROM facts WHERE text = ?", SHELF), self.id_of(session, "Yara")), ([], None))


class ThreadRelationshipAndIdentityTests(MemoryTest):
    def test_threads_merge_duplicates_and_guide_story_pacing(self):
        session = self.new_session(self.new_state(location="Quay"))
        self.assertEqual(session.context().pacing, "")
        self.play_to(session, 4)
        self.assertIn("nothing has developed", session.context().pacing)
        self.turn(session, memory={"hooks": [{"action": "open", "title": "Mara's lantern", "summary": "Find it."}]})
        self.assertIn("give the newest threads room", session.context().pacing)
        self.turn(session, memory={"hooks": [{"action": "open", "title": "Mara’s lantern", "summary": "Check pier."}]})
        hooks = self.rows(session, "SELECT id, summary FROM hooks")
        self.assertEqual((len(hooks), hooks[0]["summary"]), (1, "Check pier."))
        self.assertIn("pursuing", session.context().pacing)
        self.play_to(session, session.state.session_turn + 4)
        self.assertIn("nothing has developed", session.context().pacing)
        self.turn(session, memory={"hooks": [{"action": "resolve", "hook_ref": hooks[0]["id"]}]})
        self.assertEqual(session.context().pacing, "")
        self.turn(session, memory={"hooks": [{"action": "reinforce", "hook_ref": hooks[0]["id"], "summary": "Late."}]})
        self.assertEqual(self.rows(session, "SELECT status, summary FROM hooks WHERE id = ?", hooks[0]["id"]),
                         [{"status": "resolved", "summary": "Check pier."}])
        for n in range(21):
            self.turn(session, memory={"hooks": [{"action": "open", "title": f"Lead {n}"}]})
        self.assertEqual(len(self.rows(session, "SELECT id FROM hooks WHERE status = 'open'")), 21)
        self.assertIn("many threads are open", session.context().pacing)
        aftermath = narrator.build_messages("RULES", session.state, "After.", "after a fight", session.context(), False)[-1]["content"]
        self.assertNotIn("STORY PACING", aftermath)

    def test_relationships_can_be_disputed_restored_and_ended(self):
        session = self.new_session(self.new_state(location="Quay"))
        self.turn(session, memory={
            "new_entities": [entity("new:mara", "person", "Mara Voss"), entity("new:ivo", "person", "Ivo Renn")],
            "relations": [relation("establish", "new:mara", "owes", "new:ivo", "Covered her toll."),
                          relation("establish", "new:mara", "knows", "new:mara")]})
        mara, ivo = self.id_of(session, "Mara Voss"), self.id_of(session, "Ivo Renn")
        self.turn(session, memory={"relations": [relation("dispute", mara, "owes", ivo, "Disputes the amount.")]})
        self.turn(session, memory={"relations": [relation("establish", mara, "owes", ivo)]})
        self.assertEqual(self.rows(session, "SELECT status, note FROM entity_relations WHERE relation = 'owes'"),
                         [{"status": "active", "note": "Disputes the amount."}])
        self.turn(session, memory={"relations": [relation("end", mara, "owes", ivo, "Repaid.")]})
        self.turn(session, memory={"relations": [relation("end", mara, "owes", ivo)]})
        self.assertEqual(self.rows(session, "SELECT relation, status, note FROM entity_relations"),
                         [{"relation": "owes", "status": "ended", "note": "Repaid."}])

    def test_people_stay_where_placed_until_they_move_or_their_whereabouts_are_lost(self):
        session = self.new_session(self.new_state(location="Hall"))
        self.turn(session, npcs=[{"id": "yara", "name": "Yara", "present": True}], memory={
            "new_entities": [entity("new:yara", "person", "Yara"), entity("new:elsewhere", "location", "Elsewhere")],
            "facts": [{"subject_ref": "new:yara", "text": "Yara disabled the gate badges."}],
            "relations": [relation("establish", "new:yara", "present at", "new:elsewhere")]})
        self.assertIn("gate badges", self.prompt(session))
        self.turn(session, npcs=[{"id": "yara", "location": "Pump gallery", "present": False}])
        self.assertNotIn("gate badges", self.prompt(session))
        self.turn(session, npcs=[{"id": "yara", "location": "unknown", "present": False}])
        self.assertEqual(self.rows(session, "SELECT id FROM entity_relations WHERE relation = 'present at' AND status = 'active'"), [])
        self.turn(session, npcs=[{"id": "lead", "name": "Davi", "present": False}], memory={
            "new_entities": [entity("new:lead", "person", "Davi"), entity("new:dock", "location", "Dock")],
            "relations": [relation("establish", "new:lead", "present at", "new:dock")]})
        self.turn(session, npcs=[{"id": "lead", "present": False}])
        self.assertIsNone(session.state.npcs["lead"].location)
        self.assertIn("present at Dock", session.look_up(MemoryRequest(entity_ids=[self.id_of(session, "Davi")])))
        session.state.npcs["alex-one"] = NPCRecord("alex-one", "Alex", location="Hall", last_seen_turn=1)
        session.state.npcs["alex-two"] = NPCRecord("alex-two", "Alex", location="Hall", last_seen_turn=2)
        self.turn(session)
        self.turn(session, npcs=[{"id": "alex-one", "location": "unknown", "present": False}])
        with session.store.connect() as db:
            self.assertEqual([p.name for p in recall.local_world(db, self.id_of(session, "Hall")).present], ["Alex"])

    def test_nicknames_and_identities_reuse_known_people_and_ignore_taken_names(self):
        session = self.new_session(self.new_state(location="Blackstone Cave"))
        self.turn(session, npcs=[{"id": "repairer", "name": "Sal Neri", "present": True}], memory={
            "new_entities": [entity("new:headland", "location", "The Headland"),
                             entity("new:cave", "location", "Blackstone Cave", "the cave", parent="new:headland"),
                             entity("new:mara", "person", "Mara Voss", "Captain Voss"), entity("new:tomas", "person", "Tomas")],
            "relations": [relation("establish", "new:cave", "opens onto", "new:headland")]})
        mara, tomas = self.id_of(session, "Mara Voss"), self.id_of(session, "Tomas")
        self.turn(session, npcs=[{"id": "sal-neri", "name": "Sal Neri", "disposition_delta": 1}], memory={
            "new_entities": [entity("new:cap", "person", "Captain Voss", "Red Mara")],
            "aliases": [{"entity_ref": tomas, "aliases": ["Red Mara", "Old Tom"]}]})
        self.assertEqual((list(session.state.npcs), session.state.npcs["repairer"].disposition), (["repairer"], 1))
        self.assertEqual((self.id_of(session, "Red Mara"), self.id_of(session, "Old Tom")), (mara, tomas))
        self.assertIsNone(session.store.alias_resolver()("Mara Voss", "location"))
        self.assertIn("within The Headland", self.prompt(session))
        session.state.npcs["alex-old"] = NPCRecord("alex-old", "Alex", aliases=["Red"], last_seen_turn=1)
        session.state.npcs["alex-new"] = NPCRecord("alex-new", "Alex", last_seen_turn=5)
        self.turn(session, npcs=[{"id": "alex-any", "name": "Alex", "disposition_delta": 2},
                                 {"id": "repairer", "aliases": ["Red", "Wrench"]}])
        self.assertEqual((session.state.npcs["alex-new"].disposition, session.state.npcs["alex-old"].disposition), (2, 0))
        self.assertEqual(session.state.npcs["repairer"].aliases, ["Wrench"])

    def test_a_new_place_cannot_steal_a_persons_nickname(self):
        session = self.new_session(self.new_state(location="Quay"))
        self.turn(session, memory={"new_entities": [entity("new:mara", "person", "Mara Voss", "Red Mara")]})
        mara = self.id_of(session, "Mara Voss")
        self.turn(session, memory={"new_entities": [entity("new:tavern", "location", "The Crown", "Red Mara")]})
        self.assertEqual(self.id_of(session, "Red Mara"), mara)


class RecallSearchAndHistoryTests(MemoryTest):
    def test_naming_or_standing_with_someone_recalls_what_was_borrowed_from_them(self):
        state = self.new_state(location="Workshop")
        state.npcs = {"patch": NPCRecord("patch", "Patch Morrow", aliases=["Patch"], location="Docks"),
                      "nell": NPCRecord("nell", "Nell", location="Docks")}
        state.trinkets = [TrinketData("Brass key"), TrinketData("Lucky coin"), TrinketData("Plain thimble")]
        session = self.new_session(state)
        session.context()
        key, coin, thimble = (self.id_of(session, name) for name in ("Brass key", "Lucky coin", "Plain thimble"))
        patch = self.id_of(session, "Patch")
        self.turn(session, memory={"facts": [
            {"subject_ref": key, "text": "Patch stole this from the mayor.", "visibility": "hidden"},
            {"subject_ref": coin, "text": "A parting gift from Nell."}, {"subject_ref": thimble, "text": "Dented."}]})
        self.assertEqual(session.context("I ask Pat about the key.").recalled, "")
        self.assertNotIn("stole", session.context("What did I borrow from Patch?").recalled)
        self.turn(session, memory={"relations": [relation("establish", key, "borrowed from", patch)]})
        recalled = session.context("What did I borrow from Patch?").recalled
        self.assertTrue("Patch stole this from the mayor. [hidden]" in recalled and "parting gift" not in recalled)
        self.turn(session, npcs=[{"id": "patch", "location": "Workshop", "present": True}])
        self.assertIn("stole this from the mayor", session.context("I sit down.").recalled)
        session.state.trinkets = [item for item in session.state.trinkets if item.name != "Brass key"]
        self.assertNotIn("stole this from the mayor", session.context("I ask Patch.").recalled)

    def test_promises_and_linked_people_outrank_hundreds_of_rumours(self):
        state = self.new_state(location="Market")
        for name in ("Dorota", *(f"Stallholder{n}" for n in range(60))):
            state.npcs[name.lower()] = NPCRecord(name.lower(), name, location="Market")
        session = self.new_session(state)
        self.turn(session, memory={"new_entities": [entity("new:ilka", "person", "Ilka"), entity("new:far", "person", "Faraway")]})
        dorota, ilka = self.id_of(session, "Dorota"), self.id_of(session, "Ilka")
        self.turn(session, memory={
            "facts": [{"subject_ref": dorota, "text": "Dorota holds the sea-glass lamp.", "due_day": 90, "due_time": "18:00"},
                      {"subject_ref": ilka, "text": "Ilka keeps the toll ledger."},
                      {"subject_ref": self.id_of(session, "Faraway"), "text": "Faraway owns a mill."}],
            "relations": [relation("establish", ilka, "sister of", dorota)]})
        for batch in range(13):
            self.turn(session, memory={"facts": [
                {"subject_ref": self.id_of(session, f"Stallholder{n}"), "text": f"Rumour {batch}-{n} about crate {batch * n}."}
                for n in range(batch, batch + 24)]})
        session.state.active_npc = "dorota"
        session.state.session_turn += 200
        facts = lambda text: next(p for p in session.context(text).place if p.startswith("RECORDED FACTS")).splitlines()[1:]
        lines = facts("Is it still being kept for me?")
        self.assertIn("sea-glass lamp", lines[0])
        self.assertFalse(any("Faraway" in line for line in lines))
        self.assertIn("crate 144", "\n".join(facts("Who is moving crate 144?")[:3]))
        prompt = self.prompt(session, "I ask Dorota about the lamp.")
        self.assertEqual("\n".join(l for l in prompt.splitlines() if "Due day 90" not in l).count("sea-glass lamp"), 1)
        self.assertTrue(any("Ilka: Ilka keeps the toll ledger." in line for line in lines))

    def test_word_search_and_lookups_find_saved_records_and_report_gaps(self):
        session = self.new_session(self.new_state(location="Hall"))
        body = "Charges begin next cycle. No posting date is given."
        self.turn(session, text="A cold hollow opens beneath Blackstone.",
                  inventory={"trinkets_add": [{"name": "Billing notice", "text": body}]},
                  memory={"new_entities": [entity("new:bear", "creature", "Old Bear")],
                          "facts": [{"subject_ref": "new:bear", "text": "The bear has been denning here all winter.",
                                     "visibility": "hidden"}]})
        reopened = self.new_session(self.saved())
        found = reopened.look_up(MemoryRequest(queries=["winter denning", "cold hollow"]))
        self.assertEqual((found.count("denning here all winter"), found.count("cold hollow")), (1, 1))
        missing = new_stable_id("person")
        partial = reopened.look_up(MemoryRequest(entity_ids=[self.id_of(reopened, "Old Bear"), missing]))
        self.assertTrue("denning here all winter" in partial and f"entity:{missing}" in partial)
        self.assertIn("No stored memory matched", reopened.look_up(MemoryRequest(entity_ids=[missing])))
        self.assertIn(body, self.prompt(reopened, "Read the notice exactly."))

    def test_looking_up_a_carried_document_returns_its_saved_text(self):
        session = self.new_session(self.new_state(location="Hall"))
        body = "Charges begin next cycle. No posting date is given."
        self.turn(session, inventory={"trinkets_add": [{"name": "Billing notice", "text": body}]})
        self.assertIn(body, session.look_up(MemoryRequest(entity_ids=[self.id_of(session, "Billing notice")])))

    def test_old_or_future_save_files_are_rejected_without_changing_them(self):
        with tempfile.TemporaryDirectory() as folder:
            for version in (1, 5, SCHEMA_VERSION + 1):
                path = Path(folder) / f"v{version}.sqlite3"
                with sqlite3.connect(path) as db:
                    db.execute("CREATE TABLE campaign (id INTEGER PRIMARY KEY, schema_version INTEGER)")
                    db.execute("INSERT INTO campaign VALUES (1, ?)", (version,))
                    db.execute(f"PRAGMA user_version = {version}")
                original = path.read_bytes()
                with self.assertRaisesRegex(RuntimeError, "start a new campaign"):
                    CampaignStore(path)
                self.assertEqual(path.read_bytes(), original)
        session = self.new_session()
        tables = {row["name"] for row in self.rows(session, "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertFalse({"memory_cards", "archive_batches", "events", "arcs", "background_jobs"} & tables)
        with self.assertRaises(ValidationError):
            LLMResponse(mode="request_memory")
        with self.assertRaises(ValidationError):
            LLMResponse(mode="narrate", narrative="   ")

    def test_long_history_shortens_to_recaps_and_lets_the_narrator_look_up_older_turns(self):
        lookup = LLMResponse(mode="request_memory", context_request=MemoryRequest(source_turn_ids=[1]))
        refused = Player([NEW, "I remember the quay."], [reply("Rain on the quay.", **OPENING), lookup]).play()
        self.assertTrue("Everything on record is above" in refused.provider.prompts[1] and refused.world["turn"] == 2)
        with mock.patch.object(session_mod, "HISTORY_LIMIT", 260), mock.patch.object(session_mod, "HISTORY_KEEP", 120):
            player = Player(
                [NEW, "I walk the quay.", "I cross the bridge.", "What did Orla say on the first night?"],
                [reply("Orla whispers the harbor code: nine bells.", recap="Orla gave a code.", **OPENING),
                 reply("Wet timber creaks under the fog along the entire length of the quay.", recap="Walked the quay."),
                 reply("Iron chains rattle under the stone bridge as the harbor tide rolls out.", recap="Crossed the bridge."),
                 lookup, reply("She said nine bells.")]).play()
        self.assertEqual(player.seen("narrative")[-1], "She said nine bells.")
        self.assertTrue("Orla gave a code." in player.provider.prompts[-2] and "nine bells" in player.provider.prompts[-1])
        session = self.new_session(name="prefix")
        self.turn(session, text="First scene.")
        with mock.patch.object(config, "supports_cache_marks", return_value=True):
            first = narrator.build_messages("RULES", session.state, "Wait.", "", session.context(), False)
            self.turn(session, text="Second scene.")
            second = narrator.build_messages("RULES", session.state, "Look.", "", session.context(), False)
        plain = lambda msg: msg["content"][0]["text"] if isinstance(msg["content"], list) else msg["content"]
        marked = lambda msgs: [i for i, m in enumerate(msgs) if isinstance(m["content"], list)]
        self.assertEqual((marked(first), marked(second)), ([len(first) - 2], [len(second) - 2]))
        self.assertEqual([plain(m) for m in first[:-1]], [plain(m) for m in second[:len(first) - 1]])


class WorldReviewAndPlanExpiryTests(MemoryTest):
    def review_session(self, name="Maren"):
        state = self.new_state(location="Harbor")
        state.player.name = "Will Voss"
        state.trinkets = [TrinketData("Brass Seal")]
        state.npcs = {"rourke": NPCRecord("rourke", "Rourke", location="Mill"),
                      "mara": NPCRecord("mara", "Mara", location="Harbor")}
        return self.new_session(state, name=name)

    def ferry_review(self, name="Maren", target=10):
        session = self.review_session(name=name)
        self.turn(session)
        self.turn(session, text="Rourke swears he will find who cut the ferry loose.", memory={"hooks": [
            {"action": "open", "title": "The cut ferry", "summary": "Rourke wants the culprit.",
             "anchor_ref": self.id_of(session, "Rourke")}]})
        self.play_to(session, target)
        return session, world.plan_review(session.store)

    def hidden(self, session):
        return [row["text"] for row in self.rows(session, "SELECT text FROM facts WHERE visibility = 'hidden'")]

    def test_offscreen_world_review_runs_on_every_tenth_turn_and_respects_opt_out(self):
        session, _ = self.ferry_review(target=9)
        session.client = Provider(reviews=[review_out(("basis-1", "development", REVIEW_TEXT))])
        with mock.patch.object(config, "WORLD_REVIEWS", True):
            self.turn(session, text="The tide rises.")
            session._review[1].result(timeout=5)
            session.finish_review()
        self.assertEqual(self.hidden(session), [REVIEW_TEXT])
        self.assertIn(f"{REVIEW_TEXT} [hidden]", session.context("Find Rourke.").recalled)
        self.assertNotIn(REVIEW_TEXT, str(view.snapshot(session.state, session.store)))
        self.play_to(session, 19)
        self.turn(session, advance_days=1)
        self.assertEqual((session._review, len(session.client.requests)), (None, 1))

    def test_offscreen_events_reach_you_as_talk_only_once(self):
        session, review = self.ferry_review()
        world.apply_review(session.store, review, review_out(("basis-1", "development", REVIEW_TEXT)))
        news = re.search(r"NEWS THAT COULD REACH.*?id (news-\w+)", self.prompt(session), re.S)
        self.turn(session, rumor_heard={"id": news[1], "text": "Rourke is hiring.", "source": "a porter"})
        self.assertNotIn("NEWS THAT COULD REACH", self.prompt(session))

    def test_quiet_intervals_and_onscreen_subjects_produce_no_world_review(self):
        session = self.review_session()
        self.play_to(session, 10)
        self.assertIsNone(world.plan_review(session.store))
        session, review = self.ferry_review(name="quiet", target=10)
        self.assertIsNotNone(review)
        self.play_to(session, 20)
        self.assertIsNone(world.plan_review(session.store))
        self.turn(session, advance_days=1)
        self.play_to(session, 30)
        self.assertIsNotNone(world.plan_review(session.store))
        other = self.review_session(name="onscreen")
        self.turn(other)
        other.store.ensure_entities([("person", "Will Voss", ()), ("item", "Brass Seal", ())])
        self.turn(other, text="Rourke, Mara, and Will Voss argue over the Brass Seal at the Harbor.",
                  memory={"hooks": [{"action": "open", "title": "The seal"}]})
        self.play_to(other, 10)
        self.assertEqual([basis.subject for basis in world.plan_review(other.store).bases], ["Rourke"])

    def test_world_review_rejects_player_mentions_unknown_bases_and_completed_arrangements(self):
        session, review = self.ferry_review()
        self.assertTrue(world.apply_review(session.store, review, review_out()))
        for bad in (
            review_out(("basis-99", "plan", REVIEW_TEXT)),
            review_out(("basis-1", "development", "Rourke hears Will helped.")),
            review_out(("basis-1", "development", "Rourke waits for you.")),
            review_out(("basis-1", "development", REVIEW_TEXT),
                       ("basis-1", "development", "Rourke follows the player.")),
        ):
            self.assertFalse(world.apply_review(session.store, review, bad))
        self.assertEqual(self.hidden(session), [])
        self.assertTrue(world.apply_review(session.store, review, review_out(("basis-1", "plan", "Rourke will search the mill records."))))
        self.assertEqual(self.hidden(session), ["Plan, not carried out: Rourke will search the mill records."])
        other = self.review_session(name="arrangement")
        self.turn(other)
        self.turn(other, text="Rourke promises the ledger tomorrow.", memory={"facts": [
            {"subject_ref": self.id_of(other, "Rourke"), "text": "Rourke promised the ledger.",
             "due_day": 2, "due_time": "09:00"}]})
        self.play_to(other, 10)
        review = world.plan_review(other.store)
        self.assertFalse(world.apply_review(other.store, review, review_out(("basis-1", "development", "Rourke brought the ledger."))))
        self.assertTrue(world.apply_review(other.store, review, review_out(("basis-1", "plan", "Rourke intends to copy two pages first."))))


    def test_world_review_rejects_stale_changes_and_skips_duplicates(self):
        output = review_out(("basis-1", "development", REVIEW_TEXT))
        changes = (
            lambda s: self.turn(s, memory={"hooks": [{"action": "resolve", "hook_ref": self.rows(s, "SELECT id FROM hooks")[0]["id"]}]}),
            lambda s: self.turn(s, memory={"facts": [{"subject_ref": self.id_of(s, "Rourke"), "text": "Rourke is in jail."}]}),
            lambda s: self.turn(s, npcs=[{"id": "rourke", "location": "Jail", "present": False}]),
            lambda s: self.turn(s, location="Mill"),
        )
        for index, mutate in enumerate(changes):
            session, review = self.ferry_review(name=f"stale-{index}")
            mutate(session)
            self.assertFalse(world.apply_review(session.store, review, output))
            self.assertEqual(self.hidden(session), [])
        session, review = self.ferry_review(name="dup")
        self.turn(session, text="A gull lands.")
        self.assertTrue(world.apply_review(session.store, review, output))
        self.turn(session, advance_days=1)
        self.play_to(session, 20)
        self.assertTrue(world.apply_review(session.store, world.plan_review(session.store), output))
        self.assertEqual(len(self.hidden(session)), 1)

    def test_offscreen_plans_expire_with_their_thread_or_after_two_weeks_while_events_stay(self):
        def start(name, kind, text):
            session, review = self.ferry_review(name=name)
            self.assertTrue(world.apply_review(session.store, review, review_out(("basis-1", kind, text))))
            return session, self.rows(session, "SELECT id FROM facts WHERE visibility = 'hidden'")[0]["id"]

        session, plan = start("close", "plan", "Rourke will search the mill.")
        self.turn(session)
        self.assertEqual(self.status(session, "facts", plan), "active")
        self.turn(session, memory={"hooks": [{"action": "resolve", "hook_ref": self.rows(session, "SELECT id FROM hooks")[0]["id"]}]})
        self.assertEqual(self.status(session, "facts", plan), "ended")
        session, plan = start("days", "plan", "Rourke will search the mill.")
        self.turn(session, advance_days=13)
        self.assertEqual(self.status(session, "facts", plan), "active")
        self.turn(session, advance_days=1)
        self.assertEqual(self.status(session, "facts", plan), "ended")
        session, event = start("event", "development", "Rourke burned the mill.")
        self.turn(session, advance_days=20)
        self.turn(session, memory={"hooks": [{"action": "resolve", "hook_ref": self.rows(session, "SELECT id FROM hooks")[0]["id"]}]})
        self.assertEqual(self.status(session, "facts", event), "active")


class CrowdedSceneTests(MemoryTest):
    def test_a_secret_about_someone_in_the_room_is_never_crowded_out(self):
        state = self.new_state(location="Hall")
        state.npcs["bram"] = NPCRecord("bram", "Bram", location="Hall")
        state.trinkets = [TrinketData("Guild token")]
        session = self.new_session(state)
        session.context()
        self.turn(session, memory={"new_entities": [entity("new:guild", "faction", "Guild")], "facts": [
            {"subject_ref": "new:guild", "text": f"Guild rule {n}."} for n in range(20)]})
        guild, bram, token = (self.id_of(session, name) for name in ("Guild", "Bram", "Guild token"))
        self.turn(session, memory={
            "facts": [{"subject_ref": bram, "text": "Bram poisoned the well.", "visibility": "hidden"},
                      *({"subject_ref": guild, "text": f"Guild oath {n}."} for n in range(20))],
            "relations": [relation("establish", token, "issued by", guild)]})
        self.assertIn("Bram poisoned the well.", self.prompt(session, "I sit down."))
