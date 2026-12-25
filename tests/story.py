from tests.helpers import CLOSE, GameTest, NEW, OPENING, Player, reply


class StoryTests(GameTest):
    def test_a_new_campaign_is_played_closed_and_picked_up_again(self):
        first = Player([NEW, "I ask Orla about the light.", CLOSE],
                       [reply("Rain on the quay.", **OPENING), reply("Orla shrugs. \"Nine nights dark.\"")]).play()
        self.assertEqual(first.seen("narrative"), ["Rain on the quay.", "Orla shrugs. \"Nine nights dark.\""])
        again = Player([{"do": "load", "slot": "maren"}, "I wait."], [reply("Gulls.")]).play()
        self.assertEqual(again.seen("narrative")[-2:], ["Orla shrugs. \"Nine nights dark.\"", "Gulls."])
        self.assertEqual((again.world["turn"], again.world["place"]), (3, "Tessel Quay"))

    def test_a_fight_ends_and_the_turn_is_kept(self):
        foes = [{"name": "wrecker", "difficulty": "easy", "count": 1}]
        player = Player([NEW, "I cross the causeway."], [
            reply("Rain.", **OPENING), reply("A shape stands up.", combat_triggered=True, encounters=foes),
            reply("The tide takes the noise.")]).play()
        self.assertEqual(player.seen("narrative")[-1], "The tide takes the noise.")
        self.assertEqual(player.world["turn"], 2)
        self.assertIsNone(self.saved().fight)
