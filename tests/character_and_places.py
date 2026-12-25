import sqlite3
from unittest import mock

from pydantic import ValidationError

from game import encounters, narrator, recall, regions, view
from game.engine import (
    KEEP_SETTLED_RUMORS, MAX_CAPABILITY_LEVEL, MAX_CONDITIONS, MAX_OPEN_RUMORS,
    NPCRecord, StatusEffect, state_from_dict, state_to_dict, tick_effects,
)
from game.schema import ArmorItem, EnemyDescriptor, MemoryRequest, StateChanges, WeaponItem
from tests.helpers import CLOSE, GameTest, NEW, OPENING, Player, changes, reply


def inv(**fields):
    return {"inventory": fields}


def by_turn(player: Player) -> dict[int, dict]:
    return {e["turn"]: e for e in player.events if e["t"] == "world"}


def notices_of(player: Player) -> list[tuple[str, str]]:
    return [(e["label"], e["text"]) for e in player.events if e["t"] == "block" and e["kind"] == "notice"]


def run_game(replies, moves=None, opening=OPENING, **kw) -> Player:
    steps = [f"Turn {i}." for i in range(len(replies))] if moves is None else moves
    return Player([NEW, *steps, CLOSE], [reply("Rain.", **opening), *replies], **kw).play()


def present_at(session, place: str) -> list[str]:
    with session.store.connect() as db:
        return [e.name for e in recall.local_world(db, session.store.alias_resolver()(place, "location")).present]


class GearMoneyAndHealthTests(GameTest):
    def test_better_gear_equips_automatically_and_dropping_it_equips_the_next_best(self):
        player = run_game([
            reply("1", **inv(weapons_add=[{"name": "iron dagger", "grade": "basic"}])),
            reply("2", **inv(weapons_add=[{"name": "steel sword", "grade": "fine"}])),
            reply("3", **inv(weapons_add=[{"name": "oak club", "grade": "improvised"}])),
            reply("4", **inv(weapons_remove=["steel sword"])), reply("5", **inv(weapons_remove=["iron dagger"])),
            reply("6", **inv(weapons_remove=["oak club"])),
            reply("7", **inv(armor_add=[{"name": "leather vest", "grade": "light"}])),
            reply("8", **inv(armor_add=[{"name": "chain mail", "grade": "medium"}])),
            reply("9", **inv(armor_remove=["chain mail"])), reply("10", **inv(armor_remove=["leather vest"])),
        ], ["a", "b", "c", {"do": "equip", "item": "iron dagger"}, {"do": "equip", "item": "silver lance"},
            {"do": "equip", "item": "steel sword"}, "d", "e", "f", "g", "h", "i", "j"])
        turns = by_turn(player)
        self.assertEqual([turns[t]["weapon"] for t in (2, 3, 4, 5, 6, 7)],
                         ["iron dagger", "steel sword", "steel sword", "iron dagger", "oak club", "fists"])
        self.assertEqual([turns[t]["armor"] for t in (8, 9, 10, 11)],
                         ["leather vest", "chain mail", "leather vest", "none"])
        self.assertTrue(any("silver lance" in e["text"] for e in player.events if e["t"] == "toast"))

    def test_purchases_fail_when_coin_is_short_and_ordinary_losses_stop_at_zero(self):
        player = run_game([
            reply("1", coin_delta=25),
            reply("2", coin_delta=-10, **inv(armor_add=[{"name": "wool cloak", "grade": "light"}])),
            *[reply("3", coin_delta=-50, **inv(trinkets_add=[{"name": "yacht deed"}]))] * 2,
            *[reply("4", coin_delta=-999)] * 2, reply("5", hp_delta=-999), reply("6", hp_delta=999),
        ], ["Coins.", "Buy cloak.", "Buy yacht.", "Fined.", "Hurt.", "Heal."],
            opening={k: v for k, v in OPENING.items() if k != "coin_delta"})
        turns = by_turn(player)
        self.assertEqual([turns[t]["coin"] for t in (1, 2, 3, 4)], [10, 35, 25, 0])
        self.assertEqual((turns[5]["hp"], turns[6]["hp"], player.world["turn"]), (0, 100, 6))
        self.assertFalse(any(i["name"] == "yacht deed" for i in player.world["items"]))
        self.assertTrue(any("cannot afford" in t.lower() for t in player.seen("system")))
        self.assertTrue(any(e["t"] == "restore" and e["text"] == "Buy yacht." for e in player.events))

    def test_eating_one_loaf_leaves_the_rest_and_a_sold_knife_leaves_the_bag(self):
        loaf, knife = {"name": "Loaf", "effect": "heal_5"}, {"name": "Courier's Knife", "grade": "basic"}
        player = run_game([reply("You eat one.", **inv(consumables_remove=["loaf"])),
                           reply("Sold.", **inv(weapons_remove=["courier's knife"])),
                           reply("You eat two.", **inv(consumables_remove=["Loaf", "Loaf"]))],
                          opening={**OPENING, **inv(consumables_add=[loaf] * 4, weapons_add=[knife, knife])})
        turns = by_turn(player)
        self.assertEqual([[item["name"] for item in turns[t]["items"]] for t in (2, 3, 4)],
                         [["Courier's Knife"] * 2 + ["Loaf"] * 3, ["Courier's Knife"] + ["Loaf"] * 3,
                          ["Courier's Knife", "Loaf"]])
        self.assertTrue(turns[4]["items"][0]["equipped"])

    def test_healing_is_not_wasted_at_full_health(self):
        player = run_game([], [{"do": "use", "item": "Loaf"}],
                          opening={**OPENING, **inv(consumables_add=[{"name": "Loaf", "effect": "heal_5"}])})
        self.assertEqual([item["name"] for item in player.world["items"]], ["Loaf"])
        self.assertIn("You are already at full health.", [e["text"] for e in player.events if e["t"] == "toast"])

    def test_each_turn_ends_with_one_line_on_what_you_gained_and_lost(self):
        player = run_game([
            reply("Bought.", coin_delta=-8, **inv(consumables_add=[{"name": "Loaf", "effect": "heal_5"}] * 2)),
            reply("They say it rings.", rumor_heard={"id": "bell", "text": "The bell rings by itself."}),
            reply("A beam falls. It was a rope.", hp_delta=-30, rumor_resolved={"id": "bell", "verdict": "false"},
                  **inv(consumables_remove=["Loaf"])),
            reply("Nothing."), reply("A week goes by.", advance_days=7)])
        self.assertEqual(player.seen("system"), [
            "Gained Loaf (2). Money down 8.",
            "Lost Loaf. Health down 30. Proved false: The bell rings by itself.",
            "Health up 35. Maximum health up 5."])
        fought = run_game([
            reply("A thug.", coin_delta=-5, combat_triggered=True, encounters=[
                {"name": "Thug", "difficulty": "trivial", "count": 1}]),
            reply("He drops a ring.", coin_delta=2, **inv(trinkets_add=[{"name": "Ring"}]))], ["I step in."])
        self.assertEqual(fought.seen("system"), ["Gained Ring. Money down 3."])

    def test_consumables_heal_harm_raise_max_health_buff_and_pass_other_items_to_the_story(self):
        bag = inv(consumables_add=[
            {"name": "tonic", "effect": "heal_30"}, {"name": "vial", "effect": "harm_50"},
            {"name": "elixir", "effect": "maxhp_20"}, {"name": "oil", "effect": "buff_damage_5"},
            {"name": "salve", "effect": "buff_armor_3"}, {"name": "torch", "effect": "lights_dark"}],
            trinkets_add=[{"name": "brass key"}])
        moves = ["Hurt.", *({"do": "use", "item": name} for name in
                            ("tonic", "vial", "elixir", "oil", "salve", "torch", "brass key", "missing"))]
        player = run_game([reply("Bruised.", hp_delta=-50), reply("Lit."), reply("Unlocked.")], moves,
                          opening={**OPENING, **bag})
        self.assertEqual((player.world["hp"], player.world["max_hp"], player.world["turn"]), (50, 120, 4))
        self.assertIn("+5 damage (3 rounds)", player.world["effects"])
        self.assertIn("+3 armor (3 rounds)", player.world["effects"])
        self.assertTrue(any("missing" in e["text"] for e in player.events if e["t"] == "toast"))
        self.assertTrue(any("using an item" in p for p in player.provider.prompts[-2:]))
        state = self.new_state()
        state.effects = [StatusEffect("damage", 3, 2), StatusEffect("armor", 2, 1)]
        tick_effects(state)
        tick_effects(state)
        self.assertEqual(state.effects, [])

    def test_invalid_gear_grades_enemy_counts_and_time_strings_are_rejected(self):
        for fn, arg in ((lambda v: WeaponItem(name="g", grade=v), 10),
                        (lambda v: WeaponItem(name="g", grade=v), "legendary"),
                        (lambda v: ArmorItem(name="v", grade=v), "legendary"),
                        (EnemyDescriptor.model_validate, {"difficulty": "easy", "count": 1}),
                        (EnemyDescriptor.model_validate, {"name": "g", "difficulty": "easy", "count": 0}),
                        (EnemyDescriptor.model_validate, {"name": "g", "difficulty": "epic", "count": 1}),
                        (EnemyDescriptor.model_validate, {"name": "g", "difficulty": "easy", "count": 1, "traits": ["huge"]}),
                        (lambda v: StateChanges(set_time_of_day=v), "24:00"),
                        (lambda v: StateChanges(set_time_of_day=v), "12:60"),
                        (lambda v: StateChanges(set_time_of_day=v), "9:00"),
                        (lambda v: StateChanges(advance_days=v), -1)):
            with self.assertRaises(ValidationError):
                fn(arg)
        foe = EnemyDescriptor(name="guard", difficulty="easy", count=50, traits=["quick", "quick", "armored", "tough"])
        self.assertEqual(foe.traits, ["quick", "armored"])


class TimeCalendarAndWeatherTests(GameTest):
    def test_actions_clock_jumps_and_multi_day_waits_advance_the_day_and_clock(self):
        player = run_game([
            reply("1", action_type="none"), reply("2", action_type="short"), reply("3", action_type="medium"),
            reply("4", set_time_of_day="22:00"), reply("5", action_type="long"),
            reply("6", set_time_of_day="morning"), reply("7", set_time_of_day="12:37"),
            reply("8", advance_days=18, set_time_of_day="13:45"),
        ])
        turns = by_turn(player)
        self.assertEqual([turns[t]["hour"] for t in (2, 3, 4)], [8.0, 8.25, 9.25])
        self.assertEqual((turns[6]["day"], turns[6]["hour"], turns[7]["day"], turns[7]["hour"]), (2, 2.0, 2, 8.0))
        self.assertEqual((turns[9]["day"], turns[9]["hour"]), (20, 13.75))
        self.assertIn("TIME: 12:37", player.provider.prompts[-1])

    def test_seasons_follow_the_calendar_year_and_weather_clears_after_long_gaps(self):
        state = self.new_state(season_offset=0)
        for day, label in ((1, "early spring"), (92, "late spring"), (93, "early summer"),
                           (365, "late winter"), (366, "early spring")):
            state.day = day
            self.assertEqual(state.season_label(), label)
        state.season_offset = 120
        reloaded = state_from_dict(state_to_dict(state))
        self.assertEqual((reloaded.season_offset, reloaded.season_label()), (120, state.season_label()))
        player = run_game([
            reply("1", weather="grey drizzle", action_type="short"), reply("2", action_type="short"),
            reply("3", action_type="long"), reply("4", weather="first snow", set_time_of_day="night"),
        ])
        turns = by_turn(player)
        self.assertEqual([turns[t]["weather"] for t in (2, 3, 4, 5)], ["grey drizzle", "grey drizzle", "", "first snow"])
        self.assertEqual(self.saved().weather, "first snow")


class PlacesAndRegionsTests(GameTest):
    def test_moving_records_both_ways_between_places_and_updates_place_notes(self):
        player = run_game([
            reply("1", location="The Pass", location_type="wilderness", direction_travelled="north", location_summary="windy gorge"),
            reply("2", location_summary="burned gorge"),
            reply("3", location="tessel quay", direction_travelled="south"), reply("4", location="The Pass"),
        ])
        saved = self.saved()
        self.assertEqual((saved.location_graph["Tessel Quay"]["north"], saved.location_graph["The Pass"]["south"]),
                         ("The Pass", "Tessel Quay"))
        self.assertEqual((saved.location_descriptions["The Pass"], saved.active_npc), ("burned gorge", None))
        self.assertEqual((saved.visited_locations.count("Tessel Quay"), saved.visited_locations.count("The Pass")), (1, 1))
        self.assertIn("CONNECTIONS FROM HERE", player.provider.prompts[2])
        tidied = narrator.tidy_prose("## Heading\n**Row**—halfway.  _Stop_--now.")
        self.assertEqual((tidied, narrator.tidy_prose(tidied)), ("Heading\nRow — halfway. Stop — now.", tidied))

    def test_a_new_region_keeps_its_offered_seed_and_only_sends_customs_on_arrival(self):
        player = run_game(
            [reply("2", location="Tea Room"), reply("3", location="High Gate", region="Upper Ward"),
             reply("4", location="Tessel Quay", region="Wrong Ward"), reply("5", location="Net Loft", region=" low  ward ")],
            opening={"location": "Tessel Quay", "region": "Low Ward"},
        )
        saved = self.saved()
        self.assertEqual(list(saved.regions), ["Low Ward", "Upper Ward"])
        self.assertEqual(saved.place_region, {"Tessel Quay": "Low Ward", "Tea Room": "Low Ward",
                                              "High Gate": "Upper Ward", "Net Loft": "Low Ward"})
        low = saved.regions["Low Ward"]
        self.assertIn(low["sounds"], player.provider.prompts[0])
        self.assertIn(low["habits"][0], player.provider.prompts[0])
        self.assertIn(low["sounds"], player.provider.prompts[1])
        self.assertNotIn(low["habits"][0], player.provider.prompts[1])
        self.assertEqual(regions.draw_region(state_from_dict(state_to_dict(saved))), regions.draw_region(saved))

    def test_region_draws_stay_varied_and_never_put_two_gloomy_regions_together(self):
        lists = regions._lists()
        self.assertTrue(all(len(set(s.split())) >= 15 for s in lists["sounds"]))
        gloomy = set(lists["moods_gloomy"])
        for tone, low, high in (("warm", 0.08, 0.25), ("grim noir", 0.20, 0.50)):
            state = self.new_state(world_seed=7)
            state.player.tone = tone
            for n in range(200):
                state.apply_state_changes(changes(location=f"Place {n}", region=f"Region {n}"))
            seeds = list(state.regions.values())
            sounds = [s["sounds"] for s in seeds]
            self.assertTrue(all(s not in sounds[max(0, i - 20):i] for i, s in enumerate(sounds)))
            dark = [s["mood"] in gloomy for s in seeds]
            self.assertFalse(any(a and b for a, b in zip(dark, dark[1:])))
            self.assertTrue(low < sum(dark) / 200 < high)
        raw = {k: v for k, v in state_to_dict(self.new_state()).items() if k not in ("world_seed", "regions", "place_region")}
        self.assertEqual(regions.draw_region(state_from_dict(raw)), regions.draw_region(state_from_dict(raw)))


class PeopleAndEncountersTests(GameTest):
    def test_meeting_people_merges_nicknames_ignores_taken_ones_and_keeps_traits(self):
        state = self.new_state(location="Hall")
        for kw in ({"npcs": [{"id": "repairer", "name": "Sal Neri", "aliases": ["Patch"], "role": "smith",
                              "temperament": " shrewd ", "disposition_delta": 2, "present": True}]},
                   {"npcs": [{"id": "patch", "name": "Patch", "disposition_delta": -4, "present": True}]},
                   {"npcs": [{"id": "sal-neri", "present": True}]}):
            state.apply_state_changes(changes(**kw))
        sal = state.npcs["repairer"]
        self.assertEqual((list(state.npcs), sal.name, sal.temperament, sal.disposition, sal.last_seen_turn, sal.location),
                         (["repairer"], "Sal Neri", "shrewd", -2, 3, "Hall"))
        state.apply_state_changes(changes(npcs=[{"id": "other", "name": "Bram", "aliases": ["Patch", "Red"], "present": False}]))
        self.assertEqual((state.npcs["other"].aliases, state.npcs["other"].location, state.npcs["other"].last_seen_turn),
                         (["Red"], None, 0))
        state.apply_state_changes(changes(location="Market", npcs=[{"id": "repairer", "present": True}]))
        state.apply_state_changes(changes(npcs=[{"id": "repairer", "location": "unknown", "present": False}]))
        state.apply_state_changes(changes(npcs=[{"id": "repairer", "present": True}]))
        state.apply_state_changes(changes(npcs=[{"id": "greta", "name": "Greta", "location": "Inn", "present": True}]))
        state.apply_state_changes(changes(npcs=[{"id": "greta", "disposition_delta": 1, "present": True}]), counts_as_turn=False)
        self.assertEqual((sal.location, state.npcs["greta"].location, state.npcs["greta"].last_seen_turn),
                         ("Market", "Inn", state.session_turn))
        state.npcs["a1"], state.npcs["a2"] = NPCRecord("a1", "Alex", last_seen_turn=1), NPCRecord("a2", "Alex", last_seen_turn=5)
        state.apply_state_changes(changes(npcs=[{"id": "alex-new", "name": "Alex", "disposition_delta": 3}]))
        self.assertEqual((state.npcs["a2"].disposition, state.npcs["a1"].disposition), (3, 0))

    def test_focus_fades_after_two_quiet_turns_and_looks_are_sent_once_until_asked_or_long_apart(self):
        looks = "Salt-crusted coat and brass spectacles."
        player = run_game(
            [reply("1", npcs=[{"id": "orla", "present": True}]), reply("2", npcs=[{"id": "orla", "present": True}]),
             reply("3", npcs=[{"id": "orla", "present": True}]), reply("4"), reply("5")],
            ["Chat with Orla.", "I inspect Orla closely.", "Ask about tides.", "Wait.", "Wait."],
            opening={"location": "Tessel Quay", "npcs": [
                {"id": "orla", "name": "Orla Venn", "description": looks, "present": True},
                {"id": "bo", "name": "Bo", "present": False}]},
        )
        self.assertNotIn(looks, player.provider.prompts[1])
        self.assertIn(looks, player.provider.prompts[2])
        self.assertNotIn(looks, player.provider.prompts[3])
        self.assertNotIn("NPC CARD — Bo", player.provider.prompts[4])
        saved = self.saved()
        self.assertIsNone(saved.active_npc)
        saved.session_turn += 30
        self.assertIn(saved.npcs["orla"], narrator.looks_due(saved, "I greet Orla."))

    def test_ties_between_known_people_update_in_place_and_appear_from_both_sides(self):
        player = run_game(
            [reply("1", npcs=[{"id": "rellan", "tie_to": "nobody", "tie_word": "rival"},
                              {"id": "maera", "tie_to": "maera", "tie_word": "kin"}]),
             reply("2", npcs=[{"id": "rellan", "tie_to": "maera", "tie_word": "Rival", "tie_note": "undercut"}]),
             reply("3", npcs=[{"id": "rellan", "tie_to": "maera", "tie_word": "rival", "tie_note": "remembers it"}]),
             reply("4")],
            ["Bad ties.", "Real tie.", "Update tie.", "Ask Maera."],
            opening={"location": "Tessel Quay", "npcs": [
                {"id": "rellan", "name": "Rellan", "present": True}, {"id": "maera", "name": "Maera", "present": True}]},
        )
        saved = self.saved()
        self.assertEqual((saved.npcs["rellan"].ties, saved.npcs["maera"].ties),
                         ([{"other_id": "maera", "word": "rival", "note": "remembers it"}], []))
        self.assertIn("Rellan holds them rival (remembers it)", player.provider.prompts[-1])
        self.assertEqual(next(p for p in player.world["people"] if p["name"] == "Rellan")["ties"],
                         ["rival of Maera: remembers it"])

    def test_person_placement_syncs_with_memory_and_rolls_back_if_saving_fails(self):
        session = self.new_session(self.new_state(location="Hall"))
        self.turn(session, npcs=[{"id": "yara", "name": "Yara", "present": True}], memory={
            "new_entities": [{"temporary_id": "new:yara", "kind": "person", "name": "Yara"},
                             {"temporary_id": "new:far", "kind": "location", "name": "Elsewhere"}],
            "facts": [{"subject_ref": "new:yara", "text": "Yara disabled the badges."}],
            "relations": [{"action": "establish", "subject_ref": "new:yara", "relation": "present at", "object_ref": "new:far"}],
        })
        self.assertEqual((present_at(session, "Hall"), present_at(session, "Elsewhere")), (["Yara"], []))
        self.assertIn("Yara disabled the badges.", self.prompt(session))
        self.turn(session, npcs=[{"id": "yara", "location": "Pump gallery", "present": False}])
        self.assertEqual((present_at(session, "Hall"), present_at(session, "Pump gallery")), ([], ["Yara"]))
        for lost in ("unknown", " Unknown ", "", "  "):
            self.turn(session, npcs=[{"id": "yara", "location": "Hall", "present": True}])
            self.turn(session, npcs=[{"id": "yara", "location": lost, "present": False}])
            self.assertEqual(present_at(session, "Hall"), [])
        self.turn(session, npcs=[{"id": "davi", "name": "Davi", "present": False}], memory={
            "new_entities": [{"temporary_id": "new:davi", "kind": "person", "name": "Davi"},
                             {"temporary_id": "new:dock", "kind": "location", "name": "Dock"}],
            "relations": [{"action": "establish", "subject_ref": "new:davi", "relation": "present at", "object_ref": "new:dock"}],
        })
        self.turn(session, npcs=[{"id": "davi", "present": False}])
        self.assertEqual(present_at(session, "Dock"), ["Davi"])
        session.state.npcs["a1"], session.state.npcs["a2"] = NPCRecord("a1", "Alex", location="Hall"), NPCRecord("a2", "Alex")
        self.turn(session)
        self.turn(session, npcs=[{"id": "a1", "location": "unknown", "present": False}])
        self.assertEqual(present_at(session, "Hall"), ["Alex"])
        before = len(self.rows(session, "SELECT id FROM turns"))
        with mock.patch.object(session.store, "_save_state", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                self.turn(session, npcs=[{"id": "ghost", "name": "Ghost", "present": True}])
        self.assertEqual((len(self.rows(session, "SELECT id FROM turns")), self.id_of(session, "Ghost")), (before, None))

    def test_encounter_history_tracks_real_visits_meetings_and_items_without_noise(self):
        session = self.new_session(self.new_state(location="unknown", coin=50))
        self.turn(session, location="Hall")
        self.turn(session)
        self.turn(session, location="hall")
        self.turn(session, location="Market", direction_travelled="east", memory={
            "new_entities": [{"temporary_id": "new:book", "kind": "item", "name": "Notebook", "aliases": ["Green book"]},
                             {"temporary_id": "new:hound", "kind": "creature", "name": "Mire Hound"},
                             {"temporary_id": "new:vault", "kind": "location", "name": "Vault"}],
            "facts": [{"subject_ref": "new:vault", "text": "Someone mentioned the Vault."}],
        })
        market = self.id_of(session, "Market")
        self.turn(session, coin_delta=-12, **inv(trinkets_add=[{"name": "Green book", "text": "Page 1"}]),
                  npcs=[{"id": "repairer", "name": "Sal Neri", "aliases": ["Patch"], "present": True},
                        {"id": "offstage", "name": "Davi", "present": False}],
                  memory={"facts": [{"subject_ref": market, "text": "The market gates are shut."}],
                          "relations": [{"action": "establish", "subject_ref": self.id_of(session, "Mire Hound"),
                                         "relation": "present at", "object_ref": market}]})
        self.turn(session, **inv(trinkets_remove=["Green book"], trinkets_add=[{"name": "Green book", "text": "Page 2"}]),
                  combat_triggered=True, encounters=[{"name": "Mire Hound", "difficulty": "easy", "count": 1},
                                                     {"name": "Nameless Bandit", "difficulty": "easy", "count": 2}])
        self.turn(session, location="Hall", direction_travelled="west")
        session.state.location = session.state.npcs["repairer"].location = "unknown"
        self.turn(session, npcs=[{"id": "patch", "present": True}])
        hall, sal, book, hound = (self.id_of(session, n) for n in ("Hall", "Sal Neri", "Notebook", "Mire Hound"))
        rows = self.rows(session, "SELECT entity_id, turn_id, kind, location_id FROM entity_encounters")
        self.assertEqual([(r["turn_id"], r["kind"]) for r in rows if r["entity_id"] == hall], [(1, "visited"), (7, "visited")])
        self.assertEqual([(r["turn_id"], r["kind"], r["location_id"]) for r in rows if r["entity_id"] == book],
                         [(5, "acquired", market)])
        self.assertEqual((sum(r["entity_id"] == hound for r in rows), self.id_of(session, "Nameless Bandit")), (2, None))
        self.assertFalse(any(r["entity_id"] in {self.id_of(session, "Davi"), self.id_of(session, "Vault")} for r in rows))
        with session.store.connect() as db:
            text = encounters.history(db, [hall, sal])
            encounters.record(session.store, db, 8, state_to_dict(session.state), state_to_dict(session.state), {})
            for d in ("1", "2"):
                db.execute("INSERT INTO entities (id, kind, name, created_at) VALUES (?, 'person', 'Alex', '2026-01-01')",
                           ("npc:" + d * 32,))
        self.assertIn("first turn 1, last turn 7 (2x)", text)
        self.assertIn("last at Market", text)
        self.assertEqual(len(self.rows(session, "SELECT 1 FROM entity_encounters")), len(rows))
        self.turn(session, npcs=[{"id": "alex-one", "name": "Alex", "present": True}])
        self.assertEqual(self.rows(session, "SELECT 1 FROM entity_encounters WHERE turn_id = 9"), [])
        session.state.location = "Hall"
        self.assertIn("The market gates are shut.", self.prompt(session, "I go east."))
        self.assertNotIn("The market gates are shut.", self.prompt(session, "I wait."))


class QuestsRumorsConditionsAndProgressionTests(GameTest):
    def test_a_story_that_opens_before_dawn_starts_on_day_one(self):
        player = run_game([reply("Later.", set_time_of_day="02:00")], opening={"set_time_of_day": "03:15"})
        opened = next(event for event in player.events if event["t"] == "world")
        self.assertEqual((opened["day"], opened["hour"], player.world["day"]), (1, 3.25, 2))

    def test_quests_deduplicate_track_stages_and_announce_opening_and_closing_only(self):
        player = run_game([
            reply("1", quest_added={"id": "q1", "title": "Find the Ferryman", "description": "Ask at the pier."}),
            reply("2", quest_added={"id": "q1", "title": "Find the ferryman", "description": "Ignore."}),
            reply("3", quest_updated={"id": "q1", "stage": "reached the crossing"}),
            reply("4", quest_updated={"id": "q1", "stage": "found him", "status": "completed"}),
            reply("5", quest_updated={"id": "ghost", "status": "failed"}),
        ])
        self.assertEqual(player.world["quests"], [{"title": "Find the Ferryman", "text": "Ask at the pier.",
                                                   "stages": ["reached the crossing", "found him"], "status": "completed"}])
        self.assertEqual(notices_of(player), [("New quest", "Find the Ferryman"), ("Quest completed", "Find the Ferryman")])

    def test_rumors_are_capped_resolved_once_and_leave_the_prompt_when_settled(self):
        player = run_game([
            reply("1", rumor_heard={"id": "ferry-toll", "text": "toll doubles at new moon", "source": "deckhand"}),
            reply("2", rumor_heard={"id": "ferry-toll", "text": "different wording"}),
            reply("3", rumor_resolved={"id": "ferry-toll", "verdict": "false", "note": "keeper laughed"}), reply("4"),
        ])
        self.assertIn("RUMORS THE PLAYER HAS HEARD", player.provider.prompts[2])
        self.assertNotIn("RUMORS THE PLAYER HAS HEARD", player.provider.prompts[4])
        self.assertEqual(player.world["rumors"],
                         [{"text": "toll doubles at new moon", "source": "deckhand", "status": "false", "note": "keeper laughed",
                           "local": False}])
        state = self.saved()
        for i in range(15):
            state.apply_state_changes(changes(rumor_heard={"id": f"s{i}", "text": f"settled {i}"}))
            state.apply_state_changes(changes(rumor_resolved={"id": f"s{i}", "verdict": "true"}))
        self.assertEqual(sum(r.status != "open" for r in state.rumors), KEEP_SETTLED_RUMORS)
        for i in range(20):
            state.apply_state_changes(changes(rumor_heard={"id": f"r{i}", "text": f"claim {i}"}))
        self.assertEqual(len(state.open_rumors()), MAX_OPEN_RUMORS)

    def test_rumors_stay_in_the_region_where_they_were_heard_or_that_they_name(self):
        far = {"location": "High Gate", "region": "Upper Ward"}
        player = run_game([
            reply("1", rumor_heard={"id": "toll", "text": "The toll doubles at new moon."}),
            reply("2", rumor_heard={"id": "gate", "text": "They hang thieves at the High Gate."}),
            reply("3", **far, rumor_heard={"id": "bell", "text": "The upper bell is cracked."}), reply("4"),
            reply("5", location="Tessel Quay"),
        ])
        local = [{rumor["text"][:8] for rumor in message["rumors"] if rumor["local"]}
                 for message in player.events if message["t"] == "world"]
        self.assertEqual((local[-3], local[-1]), ({"They han", "The uppe"}, {"The toll", "They han"}))
        self.assertNotIn("The toll doubles", player.provider.prompts[4])
        self.assertIn("The upper bell", player.provider.prompts[4])

    def test_conditions_sap_and_restore_max_health_and_respect_the_cap(self):
        player = run_game([
            reply("1", condition={"name": "Weeper's blessing", "description": "opens a door", "single_use": True}),
            reply("2", condition={"name": "Marsh fever", "saps": True}),
            reply("3", condition={"name": "marsh fever", "saps": True}),
            reply("4", condition_ended="Marsh fever"), reply("5", condition_ended="no such thing"),
        ])
        self.assertEqual((player.world["max_hp"], [c["name"] for c in player.world["conditions"]],
                          player.world["conditions"][0]["tags"]), (100, ["Weeper's blessing"], "one use"))
        self.assertIn("RIDING ON THEM", player.provider.prompts[2])
        self.assertEqual(notices_of(player), [("New condition", "Weeper's blessing"),
                                              ("New condition", "Marsh fever"), ("No longer", "Marsh fever")])
        state = self.saved()
        for i in range(6):
            state.add_condition(f"curse-{i}")
        self.assertEqual(len(state.conditions), MAX_CONDITIONS)

    def test_fight_injuries_sap_health_and_heal_on_their_day(self):
        foes = [{"name": "Reaver", "difficulty": "deadly", "count": 2, "traits": ["brutal", "fearless"]}]
        lethal = run_game(
            [reply("1", hp_delta=-95, combat_triggered=True, combat_stakes="lethal", encounters=foes),
             reply("2", condition={"name": "Cracked rib", "description": "grinds when breathing"}),
             reply("3", advance_days=6), reply("4", advance_days=1)],
            ["Fight.", "Six days.", "One day."], fight=lambda q: {"do": "brace"},
        )
        injured = next(e for e in lethal.events if e["t"] == "world" and any(c["name"] == "Cracked rib" for c in e["conditions"]))
        self.assertEqual((injured["conditions"][0]["heals_day"], injured["max_hp"]), (8, 95))
        self.assertEqual((lethal.world["conditions"], lethal.world["max_hp"]), ([], 105))
        self.assertTrue(any("IT COST THEM" in p for p in lethal.provider.prompts))
        beating = run_game(
            [reply("1", hp_delta=-95, combat_triggered=True, combat_stakes="beating", encounters=foes),
             reply("2"), reply("3", advance_days=4, condition={"name": "Old curse"})],
            ["Brawl.", "Wait."], fight=lambda q: {"do": "brace"},
        )
        self.assertEqual(([c["name"] for c in beating.world["conditions"]], beating.world["max_hp"]), (["Old curse"], 100))
        self.assertIsNone(self.saved("maren 2").pending_advancement)

    def test_earned_advancements_require_a_milestone_and_vitality_rises_once_per_turn(self):
        player = run_game([
            reply("1", advancement={"kind": "skill", "name": "Unowed"},
                  quest_added={"id": "q2", "title": "Two", "description": "d"}),
            reply("2", quest_updated={"id": "q1", "status": "completed"}),
            reply("3", quest_updated={"id": "q2", "status": "completed"}),
            reply("4", advancement={"kind": "skill", "name": "Steady hands", "description": "earned on the docks"}),
            reply("5", advance_days=21),
        ], opening={**OPENING, "quest_added": {"id": "q1", "title": "One", "description": "d"}})
        self.assertIn("EARNED SOMETHING", player.provider.prompts[4])
        self.assertEqual((player.world["skills"], player.world["max_hp"]),
                         ([{"name": "Steady hands", "text": "earned on the docks", "kind": "skill"}], 105))
        state = self.saved()
        state.request_advancement("deed")
        for _ in range(6):
            state.apply_state_changes(changes())
        self.assertIsNone(state.pending_advancement)
        for i in range(8):
            state.request_advancement("deed")
            state.apply_state_changes(changes(advancement={"kind": "skill", "name": f"Skill {i}"}))
        self.assertIn("(+3 older)", state.prompt_text())

    def test_capabilities_level_up_after_cooldown_cap_at_five_and_refill_each_day(self):
        player = run_game([
            reply("1", capability={"name": "Ice-breaking", "description": "on Ndaki's rig", "drains": True}),
            reply("2", capability={"name": "ice-breaking"}), reply("3", capability_used="Ice-breaking"),
            reply("4", action_type="short"), reply("5", advance_days=1),
            reply("6", capability={"name": "Reading", "drains": False}),
        ])
        caps = {c["name"]: c for c in player.world["capabilities"]}
        self.assertEqual((caps["Ice-breaking"]["level"], caps["Ice-breaking"]["charges"], caps["Reading"]["max_charges"]),
                         (1, 1, 0))
        self.assertIn("Ice-breaking (level 1/5, 0/1 left today)", player.provider.prompts[4])
        state = self.saved()
        for _ in range(10):
            state.session_turn += 15
            state.apply_state_changes(changes(capability={"name": "Ice-breaking", "drains": True}))
        ice = state.find_capability("ice-breaking")
        self.assertEqual((ice.level, ice.max_charges), (MAX_CAPABILITY_LEVEL, MAX_CAPABILITY_LEVEL))
        state.apply_state_changes(changes(capability={"name": "   "}))
        self.assertEqual(len(state.capabilities), 2)


class DocumentsAndSnapshotTests(GameTest):
    def test_written_documents_can_be_read_edited_and_reloaded(self):
        body = "Charges begin next cycle. No posting date is given."
        player = run_game(
            [reply("1"), reply("2", **inv(trinkets_remove=["Notebook"],
                                           trinkets_add=[{"name": "Notebook", "text": "First line\nSecond line"}])),
             reply("3"), reply("4", **inv(trinkets_remove=["Billing notice"]))],
            ["Read the notice exactly.", "Edit notebook.", "Read notebook.", "Drop notice."],
            opening={**OPENING, **inv(trinkets_add=[
                {"name": "Billing notice", "description": "stamped", "text": body},
                {"name": "Notebook", "text": "First line"}, {"name": "Lucky bolt", "description": "bent rivet"}])},
        )
        self.assertIn(body, player.provider.prompts[1])
        self.assertIn("complete saved text", player.provider.prompts[1])
        self.assertIn("First line\nSecond line", player.provider.prompts[3])
        items = {item["name"]: item for item in player.world["items"]}
        self.assertNotIn("Billing notice", items)
        self.assertEqual((items["Notebook"]["kind"], items["Notebook"]["writing"], items["Lucky bolt"]["kind"]),
                         ("writing", "First line\nSecond line", "trinket"))
        self.assertEqual({t.name: t.text for t in self.saved().trinkets}["Notebook"], "First line\nSecond line")

    def test_looking_up_a_written_document_returns_its_saved_text(self):
        body = "Charges begin next cycle. No posting date is given."
        session = self.new_session(self.new_state(location="Hall"))
        self.turn(session, **inv(trinkets_add=[{"name": "Billing notice", "text": body}]))
        item = self.id_of(session, "Billing notice")
        self.assertIn(body, session.look_up(MemoryRequest(entity_ids=[item])))

    def test_the_window_snapshot_shows_people_places_items_facts_and_lore_cleanly(self):
        first = run_game(
            [reply("Walk.", location="North Pier", direction_travelled="north",
                   npcs=[{"id": "orla", "tie_to": "bram", "tie_word": "creditor", "present": False}])],
            opening=dict(
                location="Tessel Quay", location_type="harbor", region="Low Ward", location_summary="tar and gulls",
                weather="sea fog", coin_delta=40,
                **inv(weapons_add=[{"name": "iron sword", "grade": "fine"}], armor_add=[{"name": "leather coat", "grade": "light"}],
                      consumables_add=[{"name": "salve", "effect": "heal_15"}], trinkets_add=[{"name": "pass", "text": "Admit one."}]),
                npcs=[{"id": "orla", "name": "Orla Venn", "role": "harbormaster", "temperament": "blunt",
                       "aliases": ["Red", "Bo", "Tessel Quay"], "disposition_delta": 6, "present": True},
                      {"id": "bram", "name": "Bram", "location": "North Pier", "disposition_delta": -7, "present": False}],
                memory={"new_entities": [{"temporary_id": "new:orla", "kind": "person", "name": "Orla Venn"},
                                         {"temporary_id": "new:quay", "kind": "location", "name": "Tessel Quay"},
                                         {"temporary_id": "new:guild", "kind": "faction", "name": "Pilot Guild"}],
                        "facts": [{"subject_ref": "new:orla", "text": "Orla keeps the spare key."},
                                  {"subject_ref": "new:orla", "text": "Orla smuggles salt.", "visibility": "hidden"},
                                  {"subject_ref": "new:quay", "text": "The lamp has been dark nine nights."},
                                  {"subject_ref": "new:guild", "text": "The guild sets the river tolls."}]},
            ),
        )
        world = first.world
        people = {p["name"]: p for p in world["people"]}
        self.assertEqual((people["Orla Venn"]["standing"], people["Bram"]["standing"], people["Orla Venn"]["aliases"]),
                         ("loyal", "hostile", ["Red"]))
        self.assertEqual((people["Orla Venn"]["facts"], people["Orla Venn"]["here"], people["Bram"]["here"],
                          people["Orla Venn"]["ties"]), (["Orla keeps the spare key."], False, True, ["creditor of Bram"]))
        places = {p["name"]: p for p in world["places"]}
        self.assertEqual((places["Tessel Quay"]["facts"], places["Tessel Quay"]["text"], world["lore"]),
                         (["The lamp has been dark nine nights."], "tar and gulls",
                          [{"name": "Pilot Guild", "facts": ["The guild sets the river tolls."]}]))
        self.assertEqual([view.standing(s) for s in (-6, -2, 0, 5, 6)], ["hostile", "wary", "neutral", "friendly", "loyal"])
        reloaded = Player([{"do": "load", "slot": "maren"}, CLOSE]).play().world
        items = {item["name"]: item for item in reloaded["items"]}
        self.assertEqual((items["iron sword"]["equipped"], items["leather coat"]["equipped"],
                          items["salve"]["detail"], items["pass"]["kind"]), (True, True, "restores 15 health", "writing"))

        session = self.new_session(self.new_state(location="Hub"), name="Hub")
        session.state.location_graph["Hub"] = {"east": "Cellar"}
        for i in range(12):
            session.state.npcs[f"p{i}"] = NPCRecord(f"p{i}", f"Person {i}", location="Hub", last_seen_turn=i)
        self.turn(session, memory={"new_entities": [{"temporary_id": "new:hub", "kind": "location", "name": "Hub"}],
                                   "facts": [{"subject_ref": "new:hub", "text": "The roof leaks."}]})
        fact_id = self.rows(session, "SELECT id FROM facts")[0]["id"]
        self.turn(session, memory={"facts": [{"action": "dispute", "fact_ref": fact_id}]})
        roster = self.prompt(session).split("PEOPLE HERE")[1].split("\n\n")[0]
        self.assertIn("and 4 others about", roster)
        self.assertNotIn("Person 0", roster)
        snap = view.snapshot(session.state, session.store)
        snap_places = {p["name"]: p for p in snap["places"]}
        self.assertEqual((len(snap["people"]), snap_places["Cellar"]["visited"], snap_places["Hub"]["facts"]),
                         (12, False, ["The roof leaks. (disputed)"]))


class ConnectionTests(GameTest):
    def test_a_proven_lie_is_remembered_against_whoever_told_it(self):
        session = self.new_session()
        self.turn(session, npcs=[{"id": "fen", "name": "Fen"}],
                  rumor_heard={"id": "light", "text": "The keeper is dead.", "source": "Fen"})
        self.assertNotIn("proved", self.prompt(session, "I ask Fen."))
        self.turn(session, rumor_resolved={"id": "light", "verdict": "false", "note": "He opened the door."})
        self.assertIn('told the player "The keeper is dead.", which proved false', self.prompt(session, "I ask Fen."))

    def test_a_person_knows_how_you_stand_with_those_close_to_them(self):
        session = self.new_session()
        self.turn(session, npcs=[{"id": "fen", "name": "Fen", "disposition_delta": -4}, {"id": "orla", "name": "Orla"}])
        self.turn(session, npcs=[{"id": "orla", "tie_to": "fen", "tie_word": "aunt"}])
        self.assertIn("aunt — Fen; Fen's disposition to the player: -4", self.prompt(session, "I ask Orla."))

    def test_days_of_rest_heal_and_an_ordinary_hour_does_not(self):
        state = self.new_state(hp=20)
        state.apply_state_changes(changes(action_type="medium"))
        self.assertEqual(state.hp, 20)
        state.apply_state_changes(changes(advance_days=2))
        self.assertEqual(state.hp, 70)

    def test_promises_show_with_their_deadline_and_turn_late(self):
        session = self.new_session()
        self.turn(session, memory={"new_entities": [{"temporary_id": "new:orla", "kind": "person", "name": "Orla"}],
                                   "facts": [{"subject_ref": "new:orla", "text": "Orla holds the lamp for you.",
                                              "due_day": 2, "due_time": "18:00"}]})
        self.assertEqual(view.snapshot(session.state, session.store)["promises"],
                         [{"text": "Orla holds the lamp for you.", "day": 2, "time": "18:00", "late": False}])
        self.turn(session, advance_days=3)
        self.assertTrue(view.snapshot(session.state, session.store)["promises"][0]["late"])

    def test_a_road_already_known_keeps_its_direction_and_always_leads_back(self):
        state = self.new_state()
        for place, way in (("Pefil", "south"), ("Tessel Quay", "south"), ("Shalul", "by ferry")):
            state.apply_state_changes(changes(location=place, direction_travelled=way))
        self.assertEqual(state.location_graph, {"Tessel Quay": {"south": "Pefil", "by ferry": "Shalul"},
                                                "Pefil": {"north": "Tessel Quay"}, "Shalul": {"by ferry": "Tessel Quay"}})
