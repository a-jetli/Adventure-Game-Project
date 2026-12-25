"""The desktop window's Python side: what it shows, asks and undoes. No Electron, no network."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from openai import OpenAI

from game import driver, logs
from game.desktop_ui import BACK, DesktopUI, typeset
from game.engine import EngineState, PlayerCharacter
from game.memory import CampaignStore
from game.schema import EnemyDescriptor
from game.uikit import PAUSE_SENTINEL, CallControl, GameUIProtocol


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.sent, self.replies = [], []
        self.ui = DesktopUI(self.heard)
        self.addCleanup(self.ui.close)

    def heard(self, line):
        """Plays the window: records what Python sends and answers its questions."""
        message = json.loads(line)
        self.sent.append(message)
        if message["t"] == "ask" and self.replies:
            for value in self.replies.pop(0):
                threading.Thread(target=self.ui.receive, args=(
                    {"t": "answer", "id": message["id"], "value": value},)).start()
        elif message["t"] == "drain":
            threading.Thread(target=self.ui.receive, args=({"t": "drained", "id": message["id"]},)).start()

    def last(self, kind):
        return [m for m in self.sent if m["t"] == kind][-1]

    def test_it_offers_everything_the_game_calls(self):
        self.assertIsInstance(self.ui, GameUIProtocol)

    def test_menu_choices_come_back_unchanged(self):
        self.replies = [[1], [-1]]
        self.assertEqual(self.ui.show_menu("Speed", [("Slow", 60), ("Instant", 0)]), 0)
        self.assertEqual(self.ui.show_menu("Speed", [("Slow", 60)]), BACK)

    def test_escape_pauses_and_moves_are_trimmed(self):
        self.replies = [["  look around "], [PAUSE_SENTINEL]]
        self.assertEqual(self.ui.get_input(), "look around")
        self.assertEqual(self.ui.get_input(), PAUSE_SENTINEL)

    def test_an_api_key_arrives_exactly_as_typed(self):
        self.replies = [[{"api_key": " sk-abc "}], [{"api_key": ""}], [None]]
        self.assertEqual([self.ui.read_api_key() for _ in range(3)], ["sk-abc", "", None])

    def test_an_answer_to_an_earlier_question_is_ignored(self):
        self.replies = [[0]]
        self.ui.show_menu("First", [("A", "a")])
        old = self.last("ask")["id"]
        result = []
        waiting = threading.Thread(target=lambda: result.append(self.ui.show_menu("Delete?", [("Yes", "yes"), ("No", "no")])))
        waiting.start()
        while self.last("ask")["id"] == old:
            pass
        self.ui.receive({"t": "answer", "id": old, "value": 0})
        self.assertEqual(result, [])
        self.ui.receive({"t": "answer", "id": self.last("ask")["id"], "value": 1})
        waiting.join(2)
        self.assertEqual(result, ["no"])

    def test_closing_the_window_frees_a_waiting_game_and_stops_the_request(self):
        control, result = CallControl(), []
        self.ui.begin_call(control, None)
        waiting = threading.Thread(target=lambda: result.append(self.ui.get_input()))
        waiting.start()
        self.ui.receive({"t": "quit"})
        waiting.join(2)
        self.assertEqual((result, self.ui.running, control.cancelled.is_set()), ([""], False, True))

    def test_known_names_can_be_looked_up_and_text_is_never_lost(self):
        text = 'Orla Venn nods. "Tessel Quay," says Orla.'
        self.ui.set_context("Maren", ["Tessel Quay"], [], ["Orla Venn"], {"Orla Venn": "Orla Venn", "Tessel Quay": "Tessel Quay"})
        self.ui.set_npc_aliases({"orla": "Orla Venn"})
        self.ui.add_narrative(text)
        segments = self.last("block")["segments"]
        self.assertEqual("".join(s[0] for s in segments), typeset(text))
        self.assertEqual([(s[0], s[2]) for s in segments if s[2]], [
            ("Orla Venn", "orla venn"), ("Tessel Quay", "tessel quay"), ("Orla", "orla venn")])

    def test_a_turn_that_was_not_saved_leaves_no_story_behind(self):
        self.ui.add_narrative("Before.")
        self.ui.begin_turn()
        for add, text in ((self.ui.add_player_input, "I run"), (self.ui.add_narrative, "You run."),
                          (self.ui.add_system, "✦ New condition"), (self.ui.add_system, "Connection lost.")):
            add(text)
        self.ui.end_turn(False)
        gone = set(self.last("remove")["ids"])
        left = [m["segments"][0][0] for m in self.sent if m["t"] == "block" and m["id"] not in gone]
        self.assertEqual(left, ["Before.", "I run", "Connection lost."])

    def test_lookups_work_while_a_reply_is_written_and_moves_wait(self):
        self.ui.begin_call(CallControl(), lambda command: "HP 40" if command == "hp" else None)
        self.ui.receive({"t": "command", "text": "I open the door"})
        self.assertFalse([m for m in self.sent if m["t"] == "accepted"])
        self.ui.receive({"t": "command", "text": "/hp"})
        self.assertEqual((self.last("block")["segments"][0][0], self.last("accepted")["text"]), ("HP 40", "/hp"))

    def test_stray_prints_do_not_reach_the_window_and_a_closed_pipe_ends_the_game(self):
        code = ("import sys\nfrom game import desktop_ui\n"
                "def worker(ui):\n    print('stray'); ui.get_input()\n"
                "sys.exit(desktop_ui.main(worker))")
        game = subprocess.Popen([sys.executable, "-c", code], text=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=Path(__file__).resolve().parent.parent)
        lines = [game.stdout.readline(), game.stdout.readline()]  # set up, then the question
        rest, errors = game.communicate(timeout=20)               # closes the pipe
        self.assertEqual(game.returncode, 0, errors)
        self.assertEqual([json.loads(line)["t"] for line in lines + rest.splitlines()], ["setup", "ask"])
        self.assertIn("stray", errors)


class MenuAndSaveTests(unittest.TestCase):
    """Menu and save problems found by playing. They hold for either interface."""

    def test_backing_out_of_choosing_a_target_does_not_spend_the_round(self):
        state = EngineState(PlayerCharacter("Ada", "", ""))
        ui = mock.Mock(running=True)
        ui.get_combat_action.side_effect = ["attack", "__back__", "brace"] + ["flee"] * 60
        rats = EnemyDescriptor(enemy_type="rat", difficulty="trivial", count=2)
        with mock.patch.object(driver.time, "sleep"):
            driver.run_combat_ui(ui, state, [rats])
        first = [[value for _, value in call.args[0]] for call in ui.get_combat_action.call_args_list[:3]]
        self.assertEqual([options[0] for options in first], ["attack", "e0-0", "attack"])
        shown = [call.args[0] for call in ui.update_combat_panel.call_args_list]
        self.assertEqual(shown[0]["player"]["hp"], state.max_hp)

    def test_very_long_names_can_be_saved_and_stay_separate(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
                logs, "_slot_path", lambda slot: f"{folder}/{logs._slugify(slot)}.sqlite3"):
            slots = []
            for _ in range(3):
                slots.append(driver._unique_slot("\U0001f525 Maren of the Long Road " * 30))
                CampaignStore(logs._slot_path(slots[-1]))
            self.assertEqual(len(set(slots)), 3)

    def test_the_save_list_shows_campaigns_and_skips_files_it_cannot_open(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(logs, "SAVES_DIR", folder):
            state = EngineState(PlayerCharacter("Ada", "", ""), location="Hall")
            logs.save_game(state, [], "ada")
            Path(folder, "broken.sqlite3").write_text("not a campaign")
            with sqlite3.connect(Path(folder, "ada.sqlite3")) as db:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.close()
            self.assertEqual([(save["slot"], save["name"], save["location"]) for save in logs.list_saves()],
                             [("ada", "Ada", "Hall")])

    def test_looking_up_many_names_at_once_gives_the_same_answers(self):
        with tempfile.TemporaryDirectory() as folder:
            store = CampaignStore(Path(folder) / "a.sqlite3")
            store.ensure_entities([("person", "Orla Venn", ("Orla", "Red")), ("location", "Red", ()),
                                   ("person", "Bram", ()), ("item", "Bram's Hat", ("hat",))])
            resolve = store.alias_resolver()
            for name in ("Orla Venn", " orla ", "RED", "bram", "hat", "nobody", "", None):
                for kind in (None, "person", "location", "item"):
                    with self.subTest(name=name, kind=kind):
                        self.assertEqual(resolve(name, kind=kind), store.resolve_alias(name, kind=kind))

    def test_a_new_key_applies_to_the_open_campaign(self):
        client, session = OpenAI(api_key="old", base_url="http://old/v1"), mock.Mock()
        fresh = OpenAI(api_key="new", base_url="http://new/v1")
        with mock.patch.object(driver.config, "make_client", return_value=fresh):
            driver._use_new_provider(client, session)
        self.assertEqual((client.auth_headers["Authorization"], client.base_url.host), ("Bearer new", "new"))


if __name__ == "__main__":
    unittest.main()
