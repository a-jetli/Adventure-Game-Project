"""Region seeds: drawing, locking in, and what the narrator is told. No provider calls."""

import unittest

from game import logs
from game.engine import EngineState, PlayerCharacter
from game.game_logic import build_beat_guidance
from game.regions import _lists, draw_region, region_prompt
from game.schema import StateChanges


def new_state(tone="warm"):
    return EngineState(PlayerCharacter("Ada", "courier", tone, "a floating city"), world_seed=7)


def travel(state, place, region=None):
    state.apply_state_changes(StateChanges(location=place, region=region))


class RegionTests(unittest.TestCase):
    def test_prompted_seed_is_the_one_saved_and_places_stay_put(self):
        state = new_state()
        offered = draw_region(state)
        self.assertIn(offered["sounds"], build_beat_guidance(state, "", "opening"))
        travel(state, "Dock", "Low Ward")
        self.assertEqual({k: state.regions["Low Ward"][k] for k in offered}, offered)
        travel(state, "Tea room")                      # no claim: same region
        travel(state, "High Gate", "Upper Ward")
        travel(state, "Dock", "Somewhere else")        # a known place cannot be renamed
        travel(state, "Net loft", " low  ward ")       # a known region is reused
        self.assertEqual(list(state.regions), ["Low Ward", "Upper Ward"])
        self.assertEqual(state.place_region, {
            "Dock": "Low Ward", "Tea room": "Low Ward", "High Gate": "Upper Ward", "Net loft": "Low Ward"})

    def test_customs_are_sent_on_arrival_only(self):
        state = new_state()
        travel(state, "Dock", "Low Ward")
        custom = state.regions["Low Ward"]["habits"][0]
        self.assertIn(custom, region_prompt(state, False))
        travel(state, "Tea room")
        later = region_prompt(state, False)
        self.assertNotIn(custom, later)
        self.assertIn(state.regions["Low Ward"]["sounds"], later)

    def test_draws_vary_and_gloom_is_never_next_to_gloom(self):
        gloomy = set(_lists()["moods_gloomy"])
        for tone, low, high in (("warm", .08, .25), ("grim noir", .2, .5)):
            state = new_state(tone)
            for number in range(200):
                travel(state, f"Place {number}", f"Region {number}")
            seeds = list(state.regions.values())
            sounds = [seed["sounds"] for seed in seeds]
            self.assertTrue(all(sound not in sounds[max(0, i - 20):i] for i, sound in enumerate(sounds)))
            dark = [seed["mood"] in gloomy for seed in seeds]
            self.assertFalse(any(a and b for a, b in zip(dark, dark[1:])))
            self.assertTrue(low < sum(dark) / 200 < high, (tone, sum(dark) / 200))

    def test_saves_reload_and_old_saves_get_a_stable_seed(self):
        state = new_state()
        travel(state, "Dock", "Low Ward")
        data = logs._state_to_dict(state)
        reloaded, _ = logs.state_from_dict(data)
        self.assertEqual(draw_region(reloaded), draw_region(state))
        for key in ("world_seed", "regions", "place_region"):
            data.pop(key)
        first, second = logs.state_from_dict(data)[0], logs.state_from_dict(data)[0]
        self.assertEqual(first.regions, {})
        self.assertEqual(draw_region(first), draw_region(second))
        self.assertEqual(region_prompt(first, False), "")

    def test_every_sound_set_is_large_enough(self):
        for sounds in _lists()["sounds"]:
            self.assertGreaterEqual(len(set(sounds.split())), 15, sounds)


if __name__ == "__main__":
    unittest.main()
