import os, random, re, statistics, subprocess, sys
from pathlib import Path
from unittest import mock

from game import combat, config, saves
from game.engine import (
    ARMOR_VALUES, WEAPON_VALUES, ArmorData, Capability, ConsumableData,
    EngineState, PlayerCharacter, StatusEffect, WeaponData, state_from_dict, state_to_dict,
)
from game.memory import CampaignStore
from game.schema import EnemyDescriptor
from tests.helpers import CLOSE, NEW, GameTest, Player, changes, reply, verdict

PLAYERS = {"weak": ("improvised", "none", 100), "normal": ("basic", "light", 100), "strong": ("fine", "medium", 120)}
FREE_FLEE = {d: 100 for d in combat.DIFFICULTIES}
INTENTS = lambda w: {d: w for d in combat.DIFFICULTIES}


class _Screen:
    def __init__(self, policy=None, actions=(), verdicts=(), target=None):
        self.policy, self.actions, self.verdicts, self.target = policy, list(actions), list(verdicts), target
        self.rounds, self.lines, self.last_target = 0, [], None

    def update(self, *_): pass
    def after_player(self): pass
    def checkpoint(self, *_): pass
    def log(self, message, pause=False): self.lines.append(message)
    def adjudicate(self, *_): return self.verdicts.pop(0) if self.verdicts else None

    def choose(self, state, alive, odds):
        self.rounds += 1
        if self.policy:
            return self.policy(self, state, alive)
        action = self.actions.pop(0) if len(self.actions) > 1 else (self.actions[0] if self.actions else "attack")
        if action == "attack":
            picked = self.target(alive) if self.target else alive[0]
            self.last_target = picked.id
            return "attack", picked
        if action == "item":
            return "item", state.consumables[0]
        return action if isinstance(action, tuple) else (action, None)


def _fighter(weapon="basic", armor="light", hp=100):
    state = EngineState(PlayerCharacter("Maren", "", ""), location="Quay", hp=hp, max_hp=hp)
    state.equipped_weapon = WeaponData("weapon", WEAPON_VALUES[weapon])
    state.equipped_armor = ArmorData("armor", ARMOR_VALUES[armor])
    return state


def _foe(difficulty="medium", count=1, traits=(), name="raider"):
    return EnemyDescriptor(name=name, difficulty=difficulty, count=count, traits=list(traits))


def _simulate(groups, profile):
    weapon, armor, hp = PLAYERS[profile]
    state = _fighter(weapon, armor, hp)
    policy = lambda s, st, alive: ("flee", None) if s.rounds > 40 else (
        ("brace", None) if any(e.intent == "wind_up" for e in alive) and st.hp < 0.5 * st.max_hp
        else ("attack", min(alive, key=lambda e: e.hp)))
    screen = _Screen(policy=policy)
    return combat.run_combat(state, groups, screen)["result"], screen.rounds, hp - state.hp


def _summary(results):
    return {"win": 100 * sum(r[0] in ("victory", "routed") for r in results) / len(results),
            "rounds": statistics.median(r[1] for r in results), "lost": statistics.median(r[2] for r in results),
            "stall": sum(r[1] > 40 for r in results)}


def _crash_fight(data_dir, kill=""):
    os.environ["GAME_DATA_DIR"], config.WORLD_REVIEWS = data_dir, False
    random.seed(5)
    trigger = reply(
        "The guard draws on you.", recap="A guard drew on Ada.", combat_triggered=True, coin_delta=-5,
        capability_used="ember", inventory={"trinkets_add": [{"name": "Token"}]}, npcs=[{"id": "sal", "present": True}],
        encounters=[{"name": "Guard", "difficulty": "medium", "count": 1, "traits": ["tough", "fearless"]}],
        memory={"new_entities": [{"temporary_id": "new:ro", "kind": "person", "name": "Captain Ro"}]},
    )
    rounds = [0]

    def fight_move(question):
        rounds[0] += 1
        if kill == "mid" and rounds[0] >= 2:
            os._exit(9)
        return {"do": "attack", "target": question["targets"][0]}

    player = Player([{"do": "load", "slot": "ada"}, "Fight Sal"],
                    [trigger, lambda _p: os._exit(9) if kill == "end" else reply("The guard stays down.")],
                    fight=fight_move)
    if kill == "start":
        original = player.window.send
        player.window.send = lambda ev, **kw: os._exit(9) if ev == "fight_open" else original(ev, **kw)
    player.play()


class BalanceTests(GameTest):
    @classmethod
    def setUpClass(cls):
        random.seed(7)
        cls.table = {(p, d): _summary([_simulate([_foe(d)], p) for _ in range(2000)])
                     for p in PLAYERS for d in combat.DIFFICULTIES}

    def test_harder_enemies_lower_win_rate_or_cost_more_health_and_rounds(self):
        for player in PLAYERS:
            for low, high in zip(combat.DIFFICULTIES, combat.DIFFICULTIES[1:]):
                a, b = self.table[player, low], self.table[player, high]
                with self.subTest(player=player, step=f"{low}->{high}"):
                    self.assertGreaterEqual(a["win"], b["win"])
                    self.assertGreaterEqual(b["lost"], a["lost"])
                    self.assertTrue(a["win"] - b["win"] >= 12 or (b["lost"] + 1) / (a["lost"] + 1) >= 1.5
                                    or b["rounds"] - a["rounds"] >= 1)

    def test_fights_stay_short_deadly_is_rarely_won_and_mixed_groups_hold_up(self):
        for (player, level), stats in self.table.items():
            with self.subTest(player=player, level=level):
                self.assertLessEqual(stats["rounds"], 5)
                self.assertEqual(stats["stall"], 0)
        self.assertTrue(5 <= self.table["normal", "deadly"]["win"] <= 10, self.table["normal", "deadly"])
        random.seed(8)
        mixed = _summary([_simulate([_foe("medium"), _foe("trivial", count=2)], "normal") for _ in range(500)])
        self.assertTrue(mixed["rounds"] <= 5 and mixed["win"] > 90)


class CombatRulesTests(GameTest):
    def test_enemy_groups_traits_and_gear_grades_follow_the_rules(self):
        enemies = combat.build_enemies([_foe("hard", 1, name="brute"), _foe("easy", 3, name="archer")])
        self.assertEqual([e.name for e in enemies], ["brute", "archer 1", "archer 2", "archer 3"])
        self.assertEqual((enemies[0].difficulty, enemies[1].difficulty), ("hard", "easy"))
        self.assertEqual(len(combat.build_enemies([_foe("trivial", 50, name="rat")])), combat.MAX_ENEMIES)
        base = combat.ENEMY_STATS["medium"][0]
        self.assertTrue(all(base * 0.9 <= e.max_hp <= base * 1.1 for e in combat.build_enemies([_foe("medium")])))
        self.assertTrue(all(e.max_hp > base * 1.2 for e in combat.build_enemies([_foe("medium", traits=["tough"])])))
        self.assertTrue(all(e.max_hp < base * 0.8 for e in combat.build_enemies([_foe("medium", count=3)])))
        self.assertEqual(_foe("hard", traits=["quick", "brutal", "quick", "tough"]).traits, ["quick", "brutal"])
        with self.assertRaises(ValueError):
            _foe("hard", traits=["huge"])
        self.assertEqual([WeaponData("w", v).grade for v in (4, 6, 10, 14, 99)],
                         ["improvised", "improvised", "basic", "fine", "superior"])
        self.assertEqual([ArmorData("a", v).grade for v in (0, 2, 5, 8, 99)], ["none", "light", "medium", "heavy", "heavy"])
        data = {**state_to_dict(self.new_state()), "weapons": [{"name": "longsword", "damage_range": 14}],
                "armor": [{"name": "plate", "armor_value": 8}]}
        data.pop("fight")
        loaded = state_from_dict(data)
        self.assertEqual((loaded.fight, loaded.equipped_weapon.grade, loaded.weapons[0].grade, loaded.armor[0].grade),
                         (None, "improvised", "fine", "heavy"))

    def test_armored_quick_and_brutal_traits_change_damage_and_accuracy(self):
        def dealt(traits):
            random.seed(1)
            state, total = _fighter("basic", "none"), 0
            for _ in range(1500):
                foe = combat.build_enemies([_foe("deadly", traits=traits)])[0]
                foe.hp = foe.max_hp = 10_000
                with mock.patch.object(combat, "build_enemies", return_value=[foe]), \
                        mock.patch.object(combat, "INTENTS", INTENTS((0, 100, 0))), \
                        mock.patch.object(combat, "FLEE_ODDS", FREE_FLEE):
                    combat.run_combat(state, [_foe("deadly")], _Screen(actions=["attack", "flee"]))
                total += 10_000 - foe.hp
            return total

        plain = dealt(())
        self.assertLess(dealt(["armored"]), plain * 0.8)
        self.assertLess(dealt(["quick"]), plain * 0.9)

        def hits(traits):
            random.seed(1)
            screen = _Screen(actions=["brace"] * 1500 + ["flee"])
            with mock.patch.object(combat, "INTENTS", INTENTS((100, 0, 0))), mock.patch.object(combat, "FLEE_ODDS", FREE_FLEE):
                combat.run_combat(_fighter("basic", "none", hp=100_000), [_foe("hard", traits=traits)], screen)
            return [int(m[1]) for line in screen.lines if (m := re.search(r"for (\d+) damage", line))]

        normal_hits, brutal_hits = hits(()), hits(["brutal"])
        self.assertTrue(statistics.mean(brutal_hits) > statistics.mean(normal_hits) * 1.2 and len(brutal_hits) < len(normal_hits))

    def test_chosen_targets_fall_first_and_a_dead_enemy_never_strikes_back(self):
        with mock.patch.object(combat, "PLAYER_HIT", 1.0):
            res = combat.run_combat(_fighter("superior", "none", hp=400),
                                    [_foe("trivial", name="front", traits=["fearless"]), _foe("trivial", name="back")],
                                    _Screen(actions=["attack"], target=lambda alive: alive[-1]))
            self.assertEqual(res["log"][0], "back defeated")
            for _ in range(40):
                fresh = _fighter("superior", "none", hp=100)
                self.assertEqual((combat.run_combat(fresh, [_foe("trivial")], _Screen(actions=["attack"]))["result"], fresh.hp),
                                 ("victory", 100))

    def test_telegraphed_guard_and_wind_up_work_with_bracing(self):
        def taken(action, weights):
            random.seed(9)
            lost = 0
            with mock.patch.object(combat, "FLEE_ODDS", FREE_FLEE), mock.patch.object(combat, "INTENTS", INTENTS(weights)):
                for _ in range(300):
                    state = _fighter("basic", "none", hp=10_000)
                    combat.run_combat(state, [_foe("medium")], _Screen(actions=[action, "flee"]))
                    lost += 10_000 - state.hp
            return lost

        plain = taken("attack", (100, 0, 0))
        self.assertTrue(0 < taken("brace", (100, 0, 0)) < plain * 0.65 and taken("attack", (0, 0, 100)) > plain * 1.5)
        foe, state = combat.Enemy("e0-0", "Guard", 100, 100, "medium", intent="guard"), _fighter("basic", "none", hp=100)
        with mock.patch.object(combat, "build_enemies", return_value=[foe]), mock.patch.object(combat, "PLAYER_HIT", 1.0), \
                mock.patch.object(combat, "INTENTS", INTENTS((0, 100, 0))), mock.patch.object(combat, "FLEE_ODDS", FREE_FLEE):
            combat.run_combat(state, [_foe("medium")], _Screen(actions=["attack", "flee"]))
        self.assertTrue(state.hp == 100 and 100 - foe.hp <= 6)

    def test_flee_odds_scale_with_threat_and_fleeing_ends_the_fight(self):
        solo = [combat.flee_odds(combat.build_enemies([_foe(d)])) for d in combat.DIFFICULTIES]
        self.assertTrue(all(a > b for a, b in zip(solo, solo[1:])) and all(10 <= o <= 95 for o in solo))
        self.assertLess(combat.flee_odds(combat.build_enemies([_foe("medium", 4)])), solo[2])
        self.assertLess(combat.flee_odds(combat.build_enemies([_foe("trivial"), _foe("deadly")])),
                        combat.flee_odds(combat.build_enemies([_foe("trivial", 2)])))
        self.new_session(self.new_state(), name="Maren")
        with mock.patch.object(combat, "FLEE_ODDS", FREE_FLEE):
            player = Player([{"do": "load", "slot": "maren"}, "I back away."],
                            [reply("A thug blocks the alley.", combat_triggered=True,
                                   encounters=[{"name": "Thug", "difficulty": "easy", "count": 1}]),
                             reply("You slip down the side street.")], fight=lambda q: {"do": "flee"}).play()
        self.assertEqual((CampaignStore(saves.slot_path("maren")).turns()[-1].combat["result"], player.seen("narrative")[-1]),
                         ("fled", "You slip down the side street."))

    def test_only_losing_foes_break_nerve_and_a_bloodless_break_is_a_rout(self):
        def breaks(hp, rnd, traits=(), stakes="lethal", others=()):
            foe = combat.Enemy("a", "a", hp, 10, "trivial", tuple(traits))
            return sum(combat.Fight(_fighter(), _Screen(), stakes, [foe, *others], rnd).breaks(foe) for _ in range(1500))

        self.assertEqual((breaks(1, 1), breaks(10, 4), breaks(1, 3, traits=["fearless"])), (0, 0, 0))
        self.assertTrue(breaks(1, 2) > 0 and breaks(10, 3, others=[combat.Enemy("b", "b", 0, 10, status="down")]) > 0)
        self.assertGreater(breaks(1, 3, traits=["skittish"]), breaks(1, 3) * 1.8)
        random.seed(2)
        outcomes = set()
        for _ in range(40):
            res = combat.run_combat(_fighter("improvised", "none", hp=100_000),
                                    [_foe("medium", traits=["tough", "skittish"])], _Screen(actions=["attack"]))
            outcomes.add(res["result"])
            if res["result"] == "routed":
                self.assertFalse(any("defeated" in e for e in res["log"]))
                self.assertTrue(any("fled" in e or "surrendered" in e for e in res["log"]))
        self.assertIn("routed", outcomes)

    def test_a_brawl_knocks_people_out_breaks_nerve_sooner_and_allows_giving_up(self):
        random.seed(3)
        texts, results = [], set()
        for profile, level in (("strong", "trivial"), ("strong", "medium"), ("weak", "hard")):
            for _ in range(50):
                screen = _Screen(actions=["attack"])
                res = combat.run_combat(_fighter(*PLAYERS[profile]), [_foe(level, count=2)], screen, stakes="beating")
                results.add(res["result"])
                texts += screen.lines + res["log"]
        joined = "\n".join(texts)
        self.assertTrue({"victory", "defeat"} <= results)
        self.assertTrue(all(w in joined for w in ("knocked out", "player knocked down", "out cold")))
        self.assertFalse(any(w in joined for w in ("defeated", "doesn't rise", "the wound that finishes")))
        b = lambda st, hp: sum(combat.Fight(_fighter(), _Screen(), st, [f := combat.Enemy("a", "a", hp, 10, "medium")], 3).breaks(f)
                               for _ in range(1500))
        self.assertTrue(b("lethal", 4) == 0 < b("beating", 4) and b("beating", 2) > b("lethal", 2) * 1.5)
        for stakes in ("lethal", "beating"):
            slot = f"yield_{stakes}"
            self.new_session(self.new_state(hp=80, max_hp=100), name=slot)
            player = Player([{"do": "load", "slot": slot}, "I step in."],
                            [reply("Blades out.", combat_triggered=True, combat_stakes=stakes,
                                   encounters=[{"name": "Bruiser", "difficulty": "hard", "count": 1}]), reply("They pause.")],
                            verdicts=[verdict(verdict="fizzles", intensity="minor", effect_kind="yield",
                                              narration="You drop your hands.")],
                            fight=lambda q: {"do": "act", "text": "I drop my weapon."}).play()
            turn = CampaignStore(saves.slot_path(slot)).turns()[-1]
            self.assertEqual((turn.combat["result"], turn.combat["log"], player.world["hp"]), ("yielded", ["player yielded"], 80))


class ActionsAndItemsTests(GameTest):
    def _apply(self, state, enemies, judged, last_target=None):
        screen = _Screen()
        screen.last_target = last_target
        fight = combat.Fight(state, screen, "lethal", enemies)
        fight.apply(judged)
        return fight

    def test_typed_actions_require_learned_abilities_spend_charges_and_scale_magnitude(self):
        state, enemies = _fighter("basic", "none"), [combat.Enemy("e0-0", "Brute", 40, 40, "hard")]
        fight = self._apply(state, enemies, verdict(intensity="major", capability_used="fireball", target_id="e0-0"))
        self.assertTrue(enemies[0].hp == 40 and "haven't learned" in fight.record[0])
        state.capabilities.append(Capability("Ice-breaking", level=1, drains=True, charges=1))
        self._apply(state, enemies, verdict(capability_used="Ice-breaking", target_id="e0-0"))
        hp_after = enemies[0].hp
        self.assertTrue(state.find_capability("Ice-breaking").charges == 0 and hp_after < 40)
        dry = self._apply(state, enemies, verdict(intensity="major", capability_used="Ice-breaking", target_id="e0-0"))
        self.assertTrue(enemies[0].hp == hp_after and "nothing left" in dry.record[0])
        state.capabilities[0].charges = 1
        state.apply_state_changes(changes(capability_used="ice-breaking"))
        self.assertEqual(state.find_capability("Ice-breaking").charges, 0)
        state.apply_state_changes(changes(advance_days=1))
        self.assertEqual(state.find_capability("Ice-breaking").charges, 1)

        dealt = [500 - (foe := combat.Enemy("e0-0", "B", 500, 500, "hard"),
                        self._apply(_fighter(g, "none"), [foe], verdict(target_id="e0-0")))[0].hp for g in WEAPON_VALUES]
        self.assertEqual(dealt, [7, 9, 11, 13])
        foe = combat.Enemy("e0-0", "Brute", 500, 500, "hard")
        for kw, want in (({"intensity": "minor"}, 4), ({"intensity": "moderate"}, 9), ({"intensity": "major"}, 13),
                         ({"verdict": "partial", "intensity": "major"}, 6), ({"verdict": "fizzles", "intensity": "major"}, 0)):
            before = foe.hp
            self._apply(state, [foe], verdict(target_id="e0-0", **kw))
            self.assertEqual(before - foe.hp, want)
        state.capabilities.append(Capability("Frost", level=2, drains=False))
        before = foe.hp
        self._apply(state, [foe], verdict(capability_used="Frost", target_id="nope"), last_target="e0-0")
        self.assertEqual(before - foe.hp, 13)
        with mock.patch.object(combat, "FLEE_ODDS", FREE_FLEE):
            res = combat.run_combat(_fighter("basic", "none", hp=500), [_foe("medium")],
                                    _Screen(actions=[("act", "kick brazier"), "flee"], verdicts=[None]))
        self.assertTrue(res["result"] == "fled" and not any("freeform" in e for e in res["log"]))

    def test_backfires_talk_downs_enemy_effects_and_combat_items_resolve_cleanly(self):
        state, foe = _fighter("basic", "none", hp=100), combat.Enemy("e0-0", "Brute", 500, 500, "easy")
        screen = _Screen(actions=[("act", "oil"), ("act", "skipped"), "flee"],
                         verdicts=[verdict(verdict="backfires", intensity="minor", effect_kind="stun", effect_label="dazed")])
        with mock.patch.object(combat, "build_enemies", return_value=[foe]), \
                mock.patch.object(combat, "INTENTS", INTENTS((0, 100, 0))), mock.patch.object(combat, "FLEE_ODDS", FREE_FLEE):
            combat.run_combat(state, [_foe("easy")], screen)
        self.assertTrue(state.hp == 96 and "You can't find your feet in time to do anything." in screen.lines)
        weak, target = _fighter("basic", "none", hp=100), combat.Enemy("e0-0", "Brute", 100, 100, "easy")
        weak.effects.append(StatusEffect("weaken", 50, 2, "winded"))
        with mock.patch.object(combat, "PLAYER_HIT", 1.0):
            combat.Fight(weak, _Screen(), "lethal", [target]).attack(target)
        self.assertEqual(target.hp, 99)

        foe = combat.Enemy("e0-0", "Brute", 100, 100, "hard")
        self._apply(state, [foe], verdict(intensity="minor", target_id="e0-0", effect_kind="submit"))
        self.assertTrue(foe.status == "" and any(e.kind == "weaken" for e in foe.effects))
        foe.hp = 20
        self._apply(state, [foe], verdict(intensity="minor", target_id="e0-0", effect_kind="submit"))
        self.assertEqual(foe.status, "surrendered")
        foe2 = combat.Enemy("e0-0", "Brute", 500, 500, "hard")
        self._apply(state, [foe2], verdict(intensity="moderate", target_id="e0-0", effect_kind="dot", effect_label="burning"))
        self.assertEqual((combat.tick_effects(foe2), combat.tick_effects(foe2), foe2.effects), (4, 4, []))
        self._apply(state, [foe2], verdict(intensity="minor", target_id="e0-0", effect_kind="stun", effect_label="rung"))
        fight = combat.Fight(_fighter("basic", "none", hp=100), _Screen(), "lethal", [foe2])
        fight.enemy_turn(braced=False)
        self.assertEqual(fight.state.hp, 100)

        bag = self.new_state(hp=40, max_hp=100)
        bag.equipped_weapon = WeaponData("club", 10)
        bag.weapons = [bag.equipped_weapon]
        bag.consumables = [ConsumableData("tonic", "heal_30"), ConsumableData("draught", "buff_damage_8"),
                           ConsumableData("chalk", "marks_walls")]
        self.new_session(bag, name="Items")
        seen_items, step = [], [0]

        def fight_move(question):
            seen_items.append([i["name"] for i in question["items"]])
            step[0] += 1
            return {"do": "item", "item": question["items"][0]["index"]} if step[0] <= 2 else {
                "do": "attack", "target": question["targets"][0]}

        with mock.patch.dict(combat.ENEMY_STATS, easy=(12, 0, (5, 9))):
            player = Player([{"do": "load", "slot": "items"}, "I swing."],
                            [reply("A rat lunges.", combat_triggered=True,
                                   encounters=[{"name": "Rat", "difficulty": "easy", "count": 1}]), reply("Quiet.")],
                            fight=fight_move).play()
        saved = self.saved("items")
        self.assertEqual((seen_items[0], [c.name for c in saved.consumables], saved.effects),
                         (["tonic", "draught"], ["chalk"], []))
        self.assertEqual(player.world["hp"], 70)

    def test_a_typed_move_is_shown_and_costs_nothing_when_the_narrator_cannot_answer(self):
        moves, health = iter([{"do": "act", "text": "I throw sand."}] * 2), []

        def fight_move(question):
            health.append([e["hp"] for e in player.events if e["t"] == "fight"][-1])
            return next(moves, None) or {"do": "attack", "target": question["targets"][0]}

        player = Player([NEW, "I step in."], [
            reply("Rain.", location="Quay"), reply("A brute.", combat_triggered=True, encounters=[
                {"name": "Brute", "difficulty": "trivial", "count": 1}]), reply("Quiet.")],
            verdicts=[RuntimeError("offline"), verdict(narration="Sand in his eyes.")], fight=fight_move)
        player.play()
        self.assertEqual(health[:2], [100, 100])
        self.assertEqual(player.seen("acted"), ["I throw sand."])
        self.assertEqual([e["text"] for e in player.events if e["t"] == "restore"], ["I throw sand."])
        self.assertTrue(any("not lost your turn" in e["text"] for e in player.events if e["t"] == "toast"))

    def test_a_typed_move_is_still_shown_when_the_fight_is_picked_up_again(self):
        moves = iter([{"do": "act", "text": "I throw sand."}, CLOSE])
        Player([NEW, "I step in."], [reply("Rain.", location="Quay"), reply(
            "A brute.", combat_triggered=True, encounters=[{"name": "Brute", "difficulty": "deadly", "count": 1}])],
            verdicts=[verdict(narration="Sand in his eyes.")], fight=lambda _q: next(moves)).play()
        again = Player([{"do": "load", "slot": "maren"}], [reply("Quiet.")], fight=lambda _q: CLOSE).play()
        self.assertEqual(again.seen("acted"), ["I throw sand."])
        self.assertIn("Sand in his eyes.", again.seen("combat"))


class InjuryAndResumeTests(GameTest):
    def test_named_and_defeat_injuries_sap_health_heal_on_schedule_and_grant_marks_only_for_lethal_defeat(self):
        state = self.new_state(day=3, hp=15, max_hp=100, advance_marker_day=1000)
        state.equipped_weapon = WeaponData("maul", 18)
        state.weapons = [state.equipped_weapon]
        self.new_session(state, name="Hurt")
        with mock.patch.object(combat, "PLAYER_HIT", 1.0):
            player = Player([{"do": "load", "slot": "hurt"}, "I strike.", "Rest six.", "Rest one."], [
                reply("A thug swings.", combat_triggered=True, encounters=[{"name": "Thug", "difficulty": "trivial", "count": 1}]),
                reply("You win.", condition={"name": "Cracked rib", "description": "Grinds when you breathe."}),
                reply("Six slow days.", advance_days=6), reply("Healed.", advance_days=1),
            ]).play()
        self.assertIn("`condition`", player.provider.prompts[1])
        self.assertEqual((player.world["max_hp"], player.world["conditions"]), (100, []))
        worlds = [e for e in player.events if e["t"] == "world"]
        hurt = next(w for w in worlds if any(c["name"] == "Cracked rib" for c in w["conditions"]))
        self.assertEqual((hurt["max_hp"], hurt["conditions"][0]["heals_day"]), (95, 10))
        self.assertEqual([c["name"] for c in next(w for w in worlds if w["day"] == 9)["conditions"]], ["Cracked rib"])

        for stakes, name, days, mark in (("beating", "Bruised", 2, None), ("lethal", "Wounded", 7, "wound")):
            slot = f"lose_{stakes}"
            self.new_session(self.new_state(day=3, hp=5, max_hp=100, advance_marker_day=1000), name=slot)
            with mock.patch.object(combat, "INTENTS", INTENTS((100, 0, 0))), \
                    mock.patch.object(combat, "ENEMY_STATS", {d: (40, 1.0, (20, 20)) for d in combat.DIFFICULTIES}):
                lost = Player([{"do": "load", "slot": slot}, "I swing."],
                              [reply("Hit.", combat_triggered=True, combat_stakes=stakes,
                                     encounters=[{"name": "Bruiser", "difficulty": "hard", "count": 1}]),
                               reply("You wake on the floor.")], fight=lambda q: {"do": "brace"}).play()
            saved = self.saved(slot)
            injury = saved.find_condition(name)
            self.assertEqual((injury.saps, injury.heals_day, saved.pending_advancement), (True, 3 + days, mark))
            if stakes == "beating":
                self.assertIn("nobody died", lost.provider.prompts[1])
        plain = self.new_state()
        plain.add_condition("Old curse")
        plain.apply_state_changes(changes(advance_days=30))
        self.assertIsNotNone(plain.find_condition("Old curse"))

    def _seed_ada(self):
        state = self.new_state(location="Hall", coin=30, hp=500, max_hp=500)
        state.player.name = "Ada"
        state.capabilities.append(Capability("ember", level=1, drains=True, charges=1))
        session = self.new_session(state, name="Ada")
        self.turn(session, "Sal is here.", "Look",
                  npcs=[{"id": "sal", "name": "Sal", "description": "Ink-stained cuffs.", "present": True}])
        session.close()
        return os.environ["GAME_DATA_DIR"]

    def _finish_ada(self, resume=True):
        player = Player([{"do": "load", "slot": "ada"}], [reply("The guard stays down.")]).play() if resume else None
        if not resume:
            _crash_fight(os.environ["GAME_DATA_DIR"], "")
        store = CampaignStore(saves.slot_path("ada"))
        saved, turns = store.load_state(), store.turns()
        self.assertEqual((len(turns), turns[1].player_input, turns[1].aftermath, turns[1].combat["result"]),
                         (2, "Fight Sal", "The guard stays down.", "victory"))
        self.assertEqual((saved["fight"], saved["session_turn"], saved["coin"], saved["capabilities"][0]["charges"],
                          [t["name"] for t in saved["trinkets"]], saved["npcs"]["sal"]["shown_description"]),
                         (None, 2, 25, 0, ["Token"], "Ink-stained cuffs."))
        self.assertEqual([turn.recap for turn in store.turns()], ["Sal is here.", "A guard drew on Ada. The guard stays down."])
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM entities WHERE name = 'Captain Ro'").fetchone()[0], 1)
        if resume:
            self.assertTrue("The guard draws on you." in player.seen("narrative") and len(player.provider.prompts) == 1)
        return player

    def test_a_fight_resumes_cleanly_after_a_crash_at_each_point_or_closing_mid_fight(self):
        self._seed_ada()
        self._finish_ada(resume=False)
        code = "import sys; from tests.fights import _crash_fight; _crash_fight(sys.argv[1], sys.argv[2])"
        for moment in ("start", "mid", "end"):
            with self.subTest(moment=moment):
                self.setUp()
                done = subprocess.run([sys.executable, "-c", code, self._seed_ada(), moment],
                                      cwd=Path(__file__).resolve().parent.parent, timeout=60, capture_output=True)
                self.assertEqual(done.returncode, 9, done.stderr.decode()[-3000:])
                store = CampaignStore(saves.slot_path("ada"))
                saved = store.load_state()
                self.assertEqual(len(store.turns()), 1)
                if moment == "start":
                    self.assertEqual((saved["session_turn"], "round" in saved["fight"]), (2, False))
                elif moment == "mid":
                    self.assertEqual(saved["fight"]["round"], 2)
                else:
                    self.assertEqual(saved["fight"]["result"]["result"], "victory")
                player = self._finish_ada(resume=True)
                opened = [e for e in player.events if e["t"] == "fight_open"]
                self.assertEqual(opened, []) if moment == "end" else self.assertEqual(
                    (len(opened), opened[0]["resumed"]), (1, moment == "mid"))
                if moment == "mid":
                    fight = saved["fight"]
                    lines = [e["text"] for e in player.events if e["t"] == "block" and e["kind"] == "combat"]
                    self.assertEqual(lines[:len(fight["lines"])], fight["lines"])
                    panel = next(e for e in player.events if e["t"] == "fight")
                    self.assertEqual((panel["hp"], [(e["hp"], e["intent"]) for e in panel["enemies"]]),
                                     (saved["hp"], [(e["hp"], e["intent"]) for e in fight["enemies"]]))
        self.setUp()
        self._seed_ada()
        Player([{"do": "load", "slot": "ada"}, "Fight"],
               [reply("A guard lunges.", combat_triggered=True,
                      encounters=[{"name": "Guard", "difficulty": "hard", "count": 1}])],
               fight=lambda q: CLOSE).play()
        store = CampaignStore(saves.slot_path("ada"))
        saved = store.load_state()
        self.assertEqual((saved["session_turn"], saved["hp"], saved["fight"]["input"], len(store.turns())),
                         (2, 500, "Fight", 1))


class AllyTests(GameTest):
    def play(self, allies, fight=lambda _q: {"do": "brace"}):
        return Player([NEW, "I shout for help."], [
            reply("Rain.", location="Tessel Quay", npcs=[
                {"id": "orla", "name": "Orla Venn"}, {"id": "bram", "name": "Bram", "location": "Mill", "present": False}]),
            reply("They come at you.", combat_triggered=True, allies=allies,
                  encounters=[{"name": "Thug", "difficulty": "hard", "count": 2}]),
            reply("Quiet.")], fight=fight).play()

    def test_someone_here_can_fight_beside_you_and_is_hurt_but_never_killed(self):
        player = self.play(["orla", "bram", "nobody"])
        shown = [event["allies"] for event in player.events if event["t"] == "fight"]
        self.assertEqual(shown[0], [{"name": "Orla Venn", "grit": 3}])
        lines = " ".join(player.seen("combat"))
        self.assertIn("Orla Venn", lines)
        self.assertNotIn("Bram", lines)
        self.assertIn("orla", self.saved().npcs)

    def test_a_friend_makes_a_hard_fight_easier(self):
        def wins(allies):
            random.seed(4)
            return sum(combat.run_combat(_fighter("basic", "light"), [_foe("hard", count=2)], _Screen(actions=["attack"] * 60),
                                         allies=allies)["result"] in ("victory", "routed") for _ in range(300))
        self.assertGreater(wins(["Orla"]), wins([]) * 1.15)

    def test_a_friend_is_still_there_when_a_fight_is_picked_up_again(self):
        turns = iter([{"do": "brace"}, CLOSE])
        self.play(["orla"], fight=lambda _q: next(turns))
        again = Player([{"do": "load", "slot": "maren"}], [reply("Quiet.")], fight=lambda _q: {"do": "brace"}).play()
        shown = [event["allies"] for event in again.events if event["t"] == "fight"]
        self.assertEqual(shown[0][0]["name"], "Orla Venn")
