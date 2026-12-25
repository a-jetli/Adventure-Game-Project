"""Combat balance and the words-to-numbers contract. No API calls.

The balance test plays thousands of seeded fights through the real run_combat with a
simple policy: hit the weakest foe, brace against a telegraphed heavy below half HP.
"""
import os
import random
import re
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from game import combat, logs
from game.engine import (ARMOR_VALUES, WEAPON_VALUES, ArmorData, EngineState,
                         PlayerCharacter, WeaponData)
from game.memory import CampaignStore
from game.session import GameSession
from game.game_logic import handle_local_command
from game.schema import ActionAdjudication, ArmorItem, ConditionGrant, EnemyDescriptor, \
    InventoryUpdate, LLMResponse, NPCUpdate, StateChanges, WeaponItem

PLAYERS = {  # weapon grade, armor grade, HP
    "weak": ("improvised", "none", 100),
    "normal": ("basic", "light", 100),
    "strong": ("fine", "medium", 120),
}
FIGHTS = 2000


class _Policy(combat.CombatInterface):
    def __init__(self, cap=40):
        self.rounds, self.cap = 0, cap

    def choose_action(self, state, alive, odds):
        self.rounds += 1
        if self.rounds > self.cap:
            return "flee"
        if any(e.intent == "wind_up" for e in alive) and state.hp < 0.5 * state.max_hp:
            return "brace"
        return "attack"

    def choose_target(self, alive):
        return min(alive, key=lambda e: e.hp)


def _player(weapon="basic", armor="light", hp=100):
    state = EngineState(player=PlayerCharacter("Sim", "", ""), hp=hp, max_hp=hp)
    state.equipped_weapon = WeaponData("weapon", WEAPON_VALUES[weapon])
    state.equipped_armor = ArmorData("armor", ARMOR_VALUES[armor])
    return state


def _enc(difficulty, count=1, traits=(), name=None):
    return EnemyDescriptor(enemy_type="foe", difficulty=difficulty, count=count,
                           traits=list(traits), name=name)


def _fight(groups, player):
    weapon, armor, hp = PLAYERS[player]
    state = _player(weapon, armor, hp)
    policy = _Policy()
    result = combat.run_combat(state, groups, policy)
    return result["result"], policy.rounds, hp - state.hp


def _summary(results):
    return {
        "win": 100 * sum(r[0] in ("victory", "routed") for r in results) / len(results),
        "rounds": statistics.median(r[1] for r in results),
        "lost": statistics.median(r[2] for r in results),
        "stall": sum(r[1] > 40 for r in results),
    }


class BalanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        random.seed(7)
        cls.table = {(p, d): _summary([_fight([_enc(d)], p) for _ in range(FIGHTS)])
                     for p in PLAYERS for d in combat.DIFFICULTIES}

    def test_levels_are_clearly_distinct(self):
        # Each step up costs 12 points of win rate, 50% more HP, or another round,
        # and never gets easier.
        for player in PLAYERS:
            for low, high in zip(combat.DIFFICULTIES, combat.DIFFICULTIES[1:]):
                a, b = self.table[player, low], self.table[player, high]
                with self.subTest(player=player, step=f"{low}->{high}"):
                    self.assertGreaterEqual(a["win"], b["win"])
                    self.assertGreaterEqual(b["lost"], a["lost"])
                    self.assertTrue(a["win"] - b["win"] >= 12
                                    or (b["lost"] + 1) / (a["lost"] + 1) >= 1.5
                                    or b["rounds"] - a["rounds"] >= 1)

    def test_fights_are_short(self):
        for (player, level), s in self.table.items():
            with self.subTest(player=player, level=level):
                self.assertLessEqual(s["rounds"], 5)
                self.assertEqual(s["stall"], 0)

    def test_deadly_means_run_or_be_clever(self):
        self.assertTrue(5 <= self.table["normal", "deadly"]["win"] <= 10,
                        self.table["normal", "deadly"])

    def test_mixed_group_stays_short(self):
        random.seed(8)
        s = _summary([_fight([_enc("medium"), _enc("trivial", count=2)], "normal")
                      for _ in range(500)])
        self.assertLessEqual(s["rounds"], 5)
        self.assertGreater(s["win"], 90)


class TraitTests(unittest.TestCase):
    def setUp(self):
        random.seed(1)

    def _hp(self, *groups):
        return [e.max_hp for e in combat.build_enemies(list(groups))]

    def test_tough_and_groups_change_hp(self):
        base = combat.ENEMY_STATS["medium"][0]
        self.assertTrue(all(base * 0.9 <= hp <= base * 1.1 for hp in self._hp(_enc("medium"))))
        self.assertTrue(all(hp > base * 1.2 for hp in self._hp(_enc("medium", traits=["tough"]))))
        self.assertTrue(all(hp < base * 0.8 for hp in self._hp(_enc("medium", count=3))))

    def test_at_most_two_traits_and_only_known_ones(self):
        enc = _enc("hard", traits=["quick", "brutal", "quick", "tough"])
        self.assertEqual(enc.traits, ["quick", "brutal"])
        with self.assertRaises(ValueError):
            _enc("hard", traits=["huge"])

    def _damage_dealt(self, traits, rounds=3000):
        state = _player("basic", "none")
        dealt = 0
        for _ in range(rounds):
            enemy = combat.build_enemies([_enc("deadly", traits=traits)])[0]
            enemy.hp = enemy.max_hp = 10_000
            with mock.patch.object(combat, "build_enemies", return_value=[enemy]), \
                    mock.patch.object(combat, "_pick_intent", return_value="guard"):
                combat.run_combat(state, [_enc("deadly")], _Script(["attack", "flee"]))
            dealt += 10_000 - enemy.hp
        return dealt

    def test_armored_and_quick_blunt_the_players_hits(self):
        plain = self._damage_dealt(())
        self.assertLess(self._damage_dealt(["armored"]), plain * 0.8)
        self.assertLess(self._damage_dealt(["quick"]), plain * 0.9)

    def test_brutal_hits_harder_per_hit(self):
        def hits(traits):
            state = _player("basic", "none", hp=100_000)
            ui = _Script(["brace"] * 4000 + ["flee"])
            with mock.patch.object(combat, "_pick_intent", return_value="attack"):
                combat.run_combat(state, [_enc("hard", traits=traits)], ui)
            return [int(m[1]) for line in ui.lines if (m := re.search(r"for (\d+) damage", line))]
        plain, brutal = hits(()), hits(["brutal"])
        self.assertGreater(statistics.mean(brutal), statistics.mean(plain) * 1.2)
        self.assertLess(len(brutal), len(plain))

    def test_nerve_traits(self):
        def breaks(traits):
            e = combat.Enemy(id="a", name="a", hp=1, max_hp=10, difficulty="medium",
                             traits=tuple(traits))
            return sum(combat._breaks(e, [e], 3) for _ in range(3000))
        self.assertEqual(breaks(["fearless"]), 0)
        self.assertGreater(breaks(["skittish"]), breaks(()) * 2)


class _Script(combat.CombatInterface):
    def __init__(self, actions):
        self.actions, self.i, self.lines = list(actions), 0, []

    def log(self, message, animate=False):
        self.lines.append(message)

    def choose_action(self, state, alive, odds):
        action = self.actions[min(self.i, len(self.actions) - 1)]
        self.i += 1
        return action

    def choose_target(self, alive):
        return alive[0]


class GradeTests(unittest.TestCase):
    def test_new_items_store_their_grade(self):
        state = EngineState(player=PlayerCharacter("A", "", ""))
        self.assertEqual(state.equipped_weapon.grade, "improvised")   # fists
        self.assertEqual(state.equipped_armor.grade, "none")
        state.apply_state_changes(StateChanges(inventory=InventoryUpdate(
            weapons_add=[WeaponItem(name="longsword", grade="fine")],
            armor_add=[ArmorItem(name="mail", grade="medium")])))
        self.assertEqual((state.equipped_weapon.name, state.equipped_weapon.grade),
                         ("longsword", "fine"))
        self.assertEqual((state.equipped_armor.name, state.equipped_armor.grade),
                         ("mail", "medium"))

    def test_old_numbers_map_to_grades(self):
        weapons = {4: "improvised", 6: "improvised", 7: "basic", 10: "basic", 11: "fine",
                   14: "fine", 15: "superior", 10_000: "superior"}
        armors = {0: "none", 1: "light", 2: "light", 3: "medium", 5: "medium", 6: "heavy",
                  10_000: "heavy"}
        for value, grade in weapons.items():
            self.assertEqual(WeaponData("w", value).grade, grade, value)
        for value, grade in armors.items():
            self.assertEqual(ArmorData("a", value).grade, grade, value)

    def test_old_save_loads(self):
        old = {"player": {"name": "A", "background": "b", "tone": "t"},
               "location": "inn", "time_of_day": 8.0, "hp": 80, "max_hp": 100,
               "visited_locations": [], "session_turn": 40, "hot_context": [],
               "weapons": [{"name": "longsword", "damage_range": 14}],
               "armor": [{"name": "plate", "armor_value": 8}]}
        state, _ = logs.state_from_dict(old)
        self.assertEqual((state.equipped_weapon.name, state.equipped_weapon.grade),
                         ("fists", "improvised"))
        self.assertEqual(state.weapons[0].grade, "fine")
        self.assertEqual(state.armor[0].grade, "heavy")
        prompt = state.to_prompt_string()
        self.assertIn("EQUIPPED: fists (improvised weapon) | armor: none", prompt)
        self.assertIn("STANDING: at full HP, medium is safe", prompt)

    def test_typed_actions_scale_with_weapon_grade(self):
        def magnitude(grade):
            state = _player(grade, "none")
            enemy = combat.build_enemies([_enc("hard")])[0]
            enemy.hp = enemy.max_hp = 500
            adj = ActionAdjudication(verdict="works", intensity="moderate", capability_used=None,
                                     target_id=enemy.id, effect_kind="none", effect_label="",
                                     narration="")
            combat.apply_adjudication(state, adj, [enemy])
            return 500 - enemy.hp
        self.assertEqual([magnitude(g) for g in WEAPON_VALUES], [7, 9, 11, 13])


class _Judge(_Script):
    """Types one action whose verdict is fixed in advance."""
    def __init__(self, actions, verdict):
        super().__init__(actions)
        self.verdict = verdict

    def get_action_text(self):
        return "something"

    def adjudicate(self, state, text, enemies):
        return self.verdict


class StakesTests(unittest.TestCase):
    def test_a_beating_kills_nobody(self):
        random.seed(3)
        texts, results = [], set()
        for player, level in [("strong", "trivial"), ("strong", "medium"), ("weak", "hard")]:
            for _ in range(60):
                ui = _Script(["attack"])
                state = _player(*PLAYERS[player][:2], PLAYERS[player][2])
                result = combat.run_combat(state, [_enc(level, count=2)], ui, stakes="beating")
                results.add(result["result"])
                self.assertEqual(result["stakes"], "beating")
                texts += ui.lines + result["log"]
        self.assertTrue({"victory", "defeat"} <= results, results)
        joined = "\n".join(texts)
        self.assertIn("knocked out", joined)
        self.assertIn("player knocked down", joined)
        self.assertIn("out cold", joined)
        for word in ("defeated", "doesn't rise", "the wound that finishes"):
            self.assertNotIn(word, joined)

    def test_losing_foes_give_up_sooner_in_a_beating(self):
        def breaks(stakes, hp):
            e = combat.Enemy(id="a", name="a", hp=hp, max_hp=10, difficulty="medium")
            return sum(combat._breaks(e, [e], 3, stakes) for _ in range(3000))
        random.seed(2)
        self.assertEqual(breaks("lethal", 4), 0)
        self.assertGreater(breaks("beating", 4), 0)
        self.assertGreater(breaks("beating", 2), breaks("lethal", 2) * 1.5)

    def test_the_player_can_yield(self):
        verdict = ActionAdjudication(verdict="fizzles", intensity="minor", effect_kind="yield",
                                     narration="You drop your hands.")
        for stakes in ("beating", "lethal"):
            state = _player()
            ui = _Judge(["act"], verdict)
            result = combat.run_combat(state, [_enc("hard")], ui, stakes=stakes)
            self.assertEqual(result["result"], "yielded")
            self.assertEqual(result["log"], ["player yielded"])
            self.assertIn("You drop your hands.", ui.lines)
            self.assertEqual(state.hp, 100)


class InjuryTests(unittest.TestCase):
    def aftermath(self, stakes, condition=None, result="victory"):
        from game import driver
        state = _player()
        state.day = 3
        reply = LLMResponse(mode="narrate", narrative="It ends.", state_changes=StateChanges(
            condition=condition))
        ui, session = mock.Mock(running=True), mock.Mock()
        with mock.patch.object(driver, "_call_turn", return_value=(reply, [False])), \
                mock.patch.object(driver, "_refresh_ui"), mock.patch.object(driver, "trace"):
            driver._handle_combat_aftermath(ui, None, "rules", state, result, None, session,
                                            stakes=stakes, injured=True)
        return state, ui

    def test_named_injury_heals_on_its_day(self):
        grant = ConditionGrant(name="Cracked rib", description="It grinds when you breathe.")
        state, ui = self.aftermath("lethal", grant)
        rib = state.find_condition("Cracked rib")
        self.assertEqual((rib.saps, rib.heals_day), (True, 10))
        self.assertEqual(state.max_hp, 95)
        self.assertIn("heals on day 10", handle_local_command("hp", state))
        self.assertIn("Cracked rib", str(ui.add_system.call_args))
        state, _ = logs.state_from_dict(logs._state_to_dict(state))
        state.advance_marker_day = 1_000   # keep the yearly vitality bump out of the sum
        state.apply_state_changes(StateChanges(advance_days=6))
        self.assertIsNotNone(state.find_condition("Cracked rib"))
        state.apply_state_changes(StateChanges(advance_days=1))
        self.assertIsNone(state.find_condition("Cracked rib"))
        self.assertEqual(state.max_hp, 100)

    def test_unnamed_injury_gets_a_plain_name_and_heals_across_a_long_skip(self):
        state, _ = self.aftermath("beating", result="defeat")
        bruise = state.find_condition("Bruised")
        self.assertEqual((bruise.saps, bruise.heals_day), (True, 5))
        self.assertIsNone(state.pending_advancement)   # a beating leaves no lasting mark
        state.apply_state_changes(StateChanges(advance_days=7))
        self.assertEqual(state.conditions, [])
        lethal, _ = self.aftermath("lethal", result="defeat")
        self.assertEqual(lethal.find_condition("Wounded").heals_day, 10)
        self.assertEqual(lethal.pending_advancement, "wound")

    def test_prompt_says_the_stakes_and_asks_for_the_injury(self):
        from game import driver
        reply = LLMResponse(mode="narrate", narrative="It ends.")
        with mock.patch.object(driver, "_call_turn", return_value=(reply, [False])) as call, \
                mock.patch.object(driver, "_refresh_ui"), mock.patch.object(driver, "trace"):
            driver._handle_combat_aftermath(mock.Mock(running=True), None, "rules", _player(),
                                            "victory", None, mock.Mock(), stakes="beating",
                                            injured=True)
        prompt = call.call_args.args[4]
        self.assertIn("nobody died", prompt)
        self.assertIn("`condition`", prompt)

    def test_old_saves_have_no_fight_or_healing_day(self):
        data = logs._state_to_dict(_player())
        data.pop("fight")
        state, _ = logs.state_from_dict(data)
        self.assertIsNone(state.fight)
        state.add_condition("Old curse")
        self.assertIsNone(state.conditions[0].heals_day)
        state.apply_state_changes(StateChanges(advance_days=30))
        self.assertIsNotNone(state.find_condition("Old curse"))


TRIGGER = {
    "mode": "narrate", "narrative": "The guard draws on you.", "recap": "A guard drew on Ada.",
    "state_changes": {
        "combat_triggered": True, "coin_delta": -5, "capability_used": "ember",
        "inventory": {"trinkets_add": [{"name": "Token"}]},
        "npcs": [{"id": "sal", "present": True}],
        "encounters": [{"enemy_type": "guard", "name": "Guard", "difficulty": "medium",
                        "count": 1, "traits": ["tough", "fearless"]}]},
    "memory_proposals": {"new_entities": [
        {"temporary_id": "new:ro", "kind": "person", "name": "Captain Ro"}]},
}


def _campaign(path):
    """A saved campaign one turn in, with a charge to spend and someone to look at."""
    state = EngineState(PlayerCharacter("Ada", "", ""), location="Hall", coin=30,
                        hp=500, max_hp=500)
    state.grant_capability("ember", drains=True)
    session = GameSession(state, CampaignStore(path), None, "unused", logs._state_to_dict)
    before = logs._state_to_dict(state)
    state.apply_state_changes(StateChanges(npcs=[NPCUpdate(
        id="sal", name="Sal", description="Ink-stained cuffs.", present=True)]))
    session.record_turn("Look", "Sal is here.", {}, before)
    session.close()
    return state.capabilities[0].max_charges


def _drive(path, kill="", resume=False):
    """Play the fight turn through the real driver loop with a scripted UI. `kill` ends
    the process hard at one moment: start (before round one), mid (after the player's
    blow in round two) or end (after the last blow, in the aftermath call)."""
    from game import config, driver
    random.seed(5)
    prompts, actions = [], []

    def act(options, focus=0):
        actions.append(options)
        return "attack"

    def shown(text, animate=True):
        if kill == "mid" and len(actions) >= 2:
            os._exit(9)

    def llm(client, system_prompt, state, prompt_text, *args, **kwargs):
        prompts.append(prompt_text)
        if not prompt_text.startswith("["):
            return LLMResponse.model_validate(TRIGGER)
        if kill == "end":
            os._exit(9)
        return LLMResponse(mode="narrate", narrative="The guard stays down.")

    ui = mock.Mock(running=True, turn_cancelled=False)
    ui.get_input.side_effect = ["/quit"] if resume else ["Fight Sal", "/quit"]
    ui.get_combat_action.side_effect = act
    ui.add_combat_text.side_effect = shown
    if kill == "start":
        ui.begin_combat_intro.side_effect = lambda *a, **k: os._exit(9)
    load = lambda slot: (logs.state_from_dict(CampaignStore(path).load_state())[0], [])
    with mock.patch.object(driver, "init_logs"), \
            mock.patch.object(config, "needs_setup", return_value=False), \
            mock.patch.object(driver, "opening_menu", return_value=("load", "test")), \
            mock.patch.object(driver, "load_game", side_effect=load), \
            mock.patch.object(logs, "_slot_path", return_value=str(path)), \
            mock.patch.object(config, "make_client", return_value=mock.Mock()), \
            mock.patch.object(driver, "call_llm", side_effect=llm), \
            mock.patch.object(driver, "_debug_log"), mock.patch.object(driver, "trace"), \
            mock.patch.object(driver.time, "sleep"):
        driver.game_thread(ui)
    return ui, prompts


class ResumeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "campaign.sqlite3"
        self.charges = _campaign(self.path)

    def kill_at(self, moment):
        script = "import sys; from tests.combat import _drive; _drive(sys.argv[1], sys.argv[2])"
        done = subprocess.run([sys.executable, "-c", script, str(self.path), moment],
                              cwd=Path(__file__).resolve().parent.parent, timeout=60,
                              capture_output=True)
        self.assertEqual(done.returncode, 9, done.stderr.decode()[-3000:])
        store = CampaignStore(self.path)
        self.assertEqual(len(store.turns_by_id([1, 2, 3])), 1)
        return store.load_state()

    def finish(self, resume=True):
        ui, prompts = _drive(self.path, resume=resume)
        store = CampaignStore(self.path)
        saved = store.load_state()
        turns = store.turns_by_id([1, 2, 3])
        self.assertEqual(len(turns), 2)
        self.assertEqual((turns[1].player_input, turns[1].aftermath),
                         ("Fight Sal", "The guard stays down."))
        self.assertEqual(turns[1].combat["result"], "victory")
        self.assertIsNone(saved["fight"])
        self.assertEqual(saved["session_turn"], 2)
        self.assertEqual(saved["coin"], 25)
        self.assertEqual([t["name"] for t in saved["trinkets"]], ["Token"])
        self.assertEqual(saved["capabilities"][0]["charges"], self.charges - 1)
        self.assertEqual(saved["npcs"]["sal"]["shown_description"], "Ink-stained cuffs.")
        self.assertEqual([line for _, line in store.recaps()], ["A guard drew on Ada."])
        with store._connect() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM entities WHERE name='Captain Ro'").fetchone()[0], 1)
        # The trigger reply is never asked for again, so its looks go out once.
        self.assertEqual([p for p in prompts if not p.startswith("[")],
                         [] if resume else ["Fight Sal"])
        if resume:
            ui.add_narrative.assert_any_call("The guard draws on you.", instant=True)
        return ui

    def test_uninterrupted_fight_is_one_turn(self):
        self.finish(resume=False)

    def test_killed_before_the_first_round(self):
        saved = self.kill_at("start")
        self.assertEqual(saved["session_turn"], 2)   # the trigger landed, once
        self.assertNotIn("round", saved["fight"])
        self.finish().begin_combat_intro.assert_called()

    def test_killed_mid_round(self):
        saved = self.kill_at("mid")
        fight = saved["fight"]
        self.assertEqual(fight["round"], 2)
        ui = self.finish()
        self.assertEqual([c.args[0] for c in ui.add_combat_text.call_args_list[:len(fight["lines"])]],
                         fight["lines"])
        first = ui.update_combat_panel.call_args_list[0].args[0]
        self.assertEqual([(e["hp"], e["intent"]) for e in first["enemies"]],
                         [(e["hp"], e["intent"]) for e in fight["enemies"]])
        self.assertEqual(first["player"]["hp"], saved["hp"])
        ui.begin_combat_intro.assert_not_called()

    def test_killed_after_the_last_blow(self):
        saved = self.kill_at("end")
        self.assertEqual(saved["fight"]["result"]["result"], "victory")
        self.finish().open_combat_panel.assert_not_called()


if __name__ == "__main__":
    unittest.main()
