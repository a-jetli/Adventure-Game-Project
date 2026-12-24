"""Textual interaction and layout checks with no model calls."""

import asyncio
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from textual.widgets import Button, Input, OptionList, Static, TextArea
from textual.widgets._input import Selection
from unittest.mock import Mock, patch

from game.tui import APIKeyScreen, ChoiceScreen, GameApp, NewGameScreen
from game import config, driver, highlight, logs, palette
from game.uikit import CallControl
from game.driver import _read_only_commands, _refresh_ui
from game.engine import (
    ConsumableData, EngineState, NPCRecord, PlayerCharacter, TrinketData, WeaponData,
)
from game.memory import CampaignStore
from game.schema import (
    EntityProposal, FactProposal, LLMResponse, NarratorMemoryProposals, NPCUpdate, StateChanges,
)
from game.session import GameSession


def parked_worker(ui):
    ui.menu_ready.wait()


class UITests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_commands_read_snapshot_and_cancel_without_submitting(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            state = EngineState(PlayerCharacter("Ada", "", ""), coin=30)
            read = _read_only_commands(state)
            state.coin = 5
            control = CallControl()
            await asyncio.to_thread(app.begin_call, control, read)
            field = app.query_one("#cmd", Input)
            field.focus()
            field.value = "/coin"
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app._blocks[-1], ("panel", "Saved state", "Purse: 30"))
            self.assertFalse(app.input_ready.is_set())
            field.value = "/equip sword"
            await pilot.press("enter")
            self.assertEqual(field.value, "/equip sword")
            self.assertEqual(state.coin, 5)
            field.value = "/cancel"
            await pilot.press("enter")
            self.assertTrue(control.cancelled.is_set())
            self.assertFalse(app.input_ready.is_set())
            await asyncio.to_thread(app.end_call, control)
            self.assertIsNone(app._active_call)
            await pilot.press("ctrl+q")

    async def test_save_failure_retracts_finalized_prose_combat_and_banners(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            app._cps = 0
            app.add_narrative("Previously saved.", instant=True)
            app.begin_turn()
            app.begin_narrative_stream()
            app.append_narrative_stream("Unsaved main narration.")
            app.end_narrative_stream("Unsaved main narration.")
            app.add_combat_text("Unsaved fight.", animate=False)
            app.add_narrative("Unsaved aftermath.", instant=True)
            app.add_system("✦ New quest: unsaved", instant=True)
            app.add_panel("Saved state", "Purse: 30")
            app.add_system("The save failed.", instant=True)
            app.end_turn(False)
            await pilot.pause()
            retained = str(app._blocks)
            self.assertIn("Previously saved", retained)
            self.assertIn("The save failed", retained)
            self.assertIn("Purse: 30", retained)
            self.assertNotIn("Unsaved", retained)
            self.assertNotIn("New quest", retained)
            visible = str([w.render() for w in app._transcript().children])
            self.assertNotIn("Unsaved", visible)
            self.assertFalse(app._reveal_queue)
            app.begin_turn()
            app.add_narrative("Now committed.", instant=True)
            app.end_turn(True)
            self.assertIn("Now committed", str(app._blocks))
            await pilot.press("ctrl+q")

    async def test_command_completion_narrows_without_submitting(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            app.awaiting_input = True
            inp = app.query_one("#cmd", Input)
            inp.focus()
            await pilot.press("/", "t")
            await pilot.pause()
            hint = app.query_one("#command-matches", Static)
            self.assertTrue(hint.display)
            self.assertIn("/theme", hint.render().plain)
            self.assertIn("/time", hint.render().plain)
            self.assertIn("/tutorial", hint.render().plain)
            self.assertEqual(inp.value, "/t")
            await pilot.press("h")
            self.assertNotIn("/time", hint.render().plain)
            await pilot.press("right")
            self.assertEqual(inp.value, "/theme")
            self.assertFalse(app.input_ready.is_set())
            for value in ("Talk to Mara", "/read the letter", "/unknown"):
                inp.value = value
                await pilot.pause()
                self.assertFalse(hint.display)
            await pilot.press("ctrl+q")

    async def test_inspect_selection_and_weather_across_themes(self):
        app = GameApp(worker=parked_worker)
        with patch.object(config, "UI_SIDEBAR_ORDER", ""):
            async with app.run_test(size=(120, 40)) as pilot:
                cards = list(app.query_one("#sidebar").children)
                self.assertEqual([card.id for card in cards[:2]], ["card-world", "card-inspect"])
                info = {"mara": "Mara\nKeeps a [brass] key.",
                        "bellwether": "Bellwether\nA busy market town."}
                await asyncio.to_thread(app.set_context, "Ada", ["Bellwether"], [], ["Mara"], info)
                await asyncio.to_thread(app.set_status, 30, 30, "Bellwether", "morning", "fists", "none")
                await asyncio.to_thread(app.set_world_state, {"day": 1, "coin": 14,
                                                            "weather": "light snow flurries"})
                self.assertIn("Ada", app.query_one("#app-title", Static).render().plain)
                status = app.query_one("#statusbar", Static).render().plain
                self.assertNotIn("Ada", status)
                self.assertIn("HP", status)
                self.assertIn("Bellwether", status)
                app.action_inspect("Mara")
                pane = app.query_one("#inspect-detail", Static)
                for theme in palette.THEMES:
                    await asyncio.to_thread(app.set_theme, theme)
                    await pilot.pause()
                    self.assertEqual(pane.render().plain, info["mara"])
                    self.assertEqual(pane.border_title, "Selected")
                    self.assertTrue(pane.render().spans)
                    world = app.query_one("#side-location", Static).render().plain
                    self.assertIn("Weather\nlight snow flurries", world)
                    self.assertIn("Coin: 14", world)
                    self.assertNotIn("▀", world)
                    sky = app.query_one("#sky", Static)
                    self.assertEqual([len(row) for row in sky.render().plain.splitlines()], [26] * 4)
                    self.assertEqual(sky.content_size.height, 4)
                    self.assertEqual(sky.region.x, app.query_one("#side-location").region.x)
                    self.assertEqual(sky.styles.text_wrap, "nowrap")
                # A narrow card crops the picture instead of wrapping its pixels.
                sky.styles.width = 18
                await pilot.pause()
                self.assertEqual(sky.content_size.width, 18)
                self.assertEqual(sky.content_size.height, 4)
                app.action_inspect("Bellwether")
                self.assertEqual(pane.render().plain, info["bellwether"])
                self.assertLess(pane.region.y, app.query_one("#inspect-list").region.y)
                await asyncio.to_thread(app.set_context, "Ada", [], [], [], {})
                self.assertNotIn("Bellwether", pane.render().plain)
                await pilot.press("ctrl+q")

    async def test_api_key_entry_is_masked_and_not_in_command_history(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            pending = asyncio.create_task(asyncio.to_thread(app.read_api_key))
            await pilot.pause()
            self.assertIsInstance(app.screen, APIKeyScreen)
            field = app.screen.query_one("#api-key", Input)
            self.assertTrue(field.password)
            field.value = "test-credential-not-a-real-key"
            await pilot.press("enter")
            self.assertEqual(await asyncio.wait_for(pending, 2), "test-credential-not-a-real-key")
            self.assertEqual(app._hist, [])
            self.assertEqual(app.pending_input, "")
            self.assertIsNone(app.form_result)
            self.assertEqual(field.value, "")
            pending = asyncio.create_task(asyncio.to_thread(app.read_api_key))
            await pilot.pause()
            await pilot.press("escape")
            self.assertIsNone(await asyncio.wait_for(pending, 2))
            await pilot.press("ctrl+q")

    async def test_onboarding_placeholders_are_not_submitted(self):
        app = GameApp(worker=parked_worker)
        captured = []
        async with app.run_test(size=(65, 24)) as pilot:
            screen = NewGameScreen(captured.append)
            await app.push_screen(screen)
            await pilot.pause()
            self.assertFalse(screen.query("#ng-template"))
            self.assertFalse(screen.query("#ng-import"))
            self.assertFalse(screen.query("#ng-adv"))
            self.assertEqual(screen.query_one("#ng-background", TextArea).text, "")
            self.assertTrue(screen.query_one("#ng-background", TextArea).placeholder)
            self.assertGreater(screen.query_one("#ng-scroll").max_scroll_y, 0)
            for width, height in ((40, 24), (65, 24), (120, 40)):
                await pilot.resize_terminal(width, height)
                begin = screen.query_one("#ng-begin").region
                cancel = screen.query_one("#ng-cancel").region
                self.assertLessEqual(begin.bottom, height)
                self.assertLessEqual(cancel.right, width)
                self.assertFalse(begin.overlaps(cancel))
            screen._begin()
            self.assertFalse(any(captured[-1].values()))
            self.assertEqual(captured[-1]["setting"], "")
            self.assertEqual(captured[-1]["notes"], "")
            await pilot.press("ctrl+q")

    async def test_onboarding_custom_preferences_and_cancel(self):
        app = GameApp(worker=parked_worker)
        captured = []
        async with app.run_test() as pilot:
            screen = NewGameScreen(captured.append)
            await app.push_screen(screen)
            screen.query_one("#ng-name", Input).value = "Ada"
            screen.query_one("#ng-setting", Input).value = "steampunk"
            screen.query_one("#ng-voice", Input).value = "wry"
            screen.query_one("#ng-background", TextArea).text = "airship mechanic"
            screen.query_one("#ng-notes", TextArea).text = "No magic."
            screen._begin()
            self.assertEqual(captured[-1]["notes"], "No magic.")
            self.assertEqual(captured[-1]["setting"], "steampunk")
            self.assertEqual(captured[-1]["tone"], "wry")
            self.assertEqual(captured[-1]["background"], "airship mechanic")
            await pilot.pause()
            screen = NewGameScreen(captured.append)
            await app.push_screen(screen)
            await pilot.press("escape")
            self.assertIsNone(captured[-1])
            await pilot.press("ctrl+q")

    async def test_option_delete_uses_native_word_editing(self):
        from textual._xterm_parser import XTermParser

        # Ghostty supports the extended keyboard protocol Textual enables.
        extended_key = list(XTermParser().feed("\x1b[127;3u"))[0].key
        legacy_key = list(XTermParser().feed("\x1b\x7f"))[0].key
        self.assertEqual(extended_key, "alt+backspace")
        self.assertEqual(legacy_key, "ctrl+w")
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            inp = app.query_one("#cmd", Input)
            inp.focus()
            for key in (extended_key, legacy_key):
                inp.value = "Ask Mara quietly"
                inp.cursor_position = len("Ask Mara")
                await pilot.press(key)
                self.assertEqual(inp.value, "Ask  quietly")
                self.assertEqual(inp.cursor_position, 4)
            inp.value = "Ask Mara quietly"
            inp.selection = Selection(4, 8)
            await pilot.press(extended_key)
            self.assertEqual(inp.value, "Ask  quietly")
            inp.cursor_position = 0
            await pilot.press(extended_key)
            self.assertEqual(inp.value, "Ask  quietly")
            inp.cursor_position = len(inp.value)
            await pilot.press("backspace")
            self.assertEqual(inp.value, "Ask  quietl")
            await pilot.press("ctrl+u")
            self.assertEqual(inp.value, "")
            await pilot.press("ctrl+q")

    async def test_history_restores_unsent_draft(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            app.awaiting_input = True
            app._hist = ["Inspect the gate.", "Ask Mara."]
            inp = app.query_one("#cmd", Input)
            inp.focus()
            inp.value = "My unfinished action"
            await pilot.press("up", "up", "down", "down")
            self.assertEqual(inp.value, "My unfinished action")
            self.assertEqual(inp.cursor_position, len(inp.value))
            await pilot.press("enter")
            self.assertEqual(app.pending_input, "My unfinished action")
            self.assertFalse(app.awaiting_input)
            # A second event must not replace the input the worker has not consumed.
            app.on_input_submitted(Input.Submitted(inp, "Repeated input"))
            self.assertEqual(app.pending_input, "My unfinished action")
            await pilot.press("ctrl+q")

    async def test_narrow_inspection_has_visible_scrollable_details(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test(size=(65, 24)) as pilot:
            detail = "Mara keeps a [brass] key.\n" * 40
            await asyncio.to_thread(
                app.set_context, "Ada", [], [], ["Mara"], {"mara": detail}
            )
            self.assertFalse(app.query_one("#sidebar").display)
            app.action_inspect("Mara")
            await pilot.pause()
            self.assertIsInstance(app.screen, ChoiceScreen)
            body = app.screen.query_one(".modal-body", Static)
            self.assertEqual(body.render().plain, detail)
            self.assertGreater(app.screen.query_one("#modal-box").max_scroll_y, 0)
            await pilot.press("escape")
            self.assertNotIsInstance(app.screen, ChoiceScreen)
            await pilot.resize_terminal(120, 35)
            self.assertTrue(app.query_one("#sidebar").display)
            app.action_inspect("Mara")
            self.assertEqual(app.query_one("#inspect-detail", Static).render().plain, detail)
            await pilot.press("ctrl+q")

    async def test_combat_buttons_fit_after_resize(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test(size=(120, 35)) as pilot:
            app._open_combat_panel("Bear encounter")
            choices = [(name, name.lower()) for name in
                       ("Attack", "Brace", "Act", "Items", "Flee", "Wait")]
            app.combat_options = choices
            await app._mount_combat_actions(choices)
            for width in (120, 65, 40):
                await pilot.resize_terminal(width, 30)
                await pilot.pause()
                buttons = list(app.query("#combat-actions Button"))
                row = app.query_one("#combat-actions").region
                self.assertEqual(len(buttons), len(choices))
                for index, button in enumerate(buttons):
                    self.assertTrue(row.contains_region(button.region))
                    self.assertLessEqual(button.region.right, width)
                    self.assertLessEqual(button.region.bottom, 30)
                    for other in buttons[index + 1:]:
                        self.assertFalse(button.region.overlaps(other.region))
                buttons[0].focus()
                await pilot.press("down")
                columns = app.query_one("#combat-actions").styles.grid_size_columns
                self.assertIs(app.focused, buttons[columns % len(buttons)])
                await pilot.press("up")
                self.assertIs(app.focused, buttons[0])
            await pilot.click("#cbt-4")
            self.assertEqual(app.combat_choice, "flee")
            await pilot.press("ctrl+q")

    async def test_new_output_does_not_pull_reader_to_bottom(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test(size=(100, 28)) as pilot:
            for number in range(30):
                await asyncio.to_thread(
                    app.add_narrative, f"Turn {number}: The road continues.\n" * 3,
                    instant=True,
                )
            await pilot.pause()
            transcript = app._transcript()
            transcript.scroll_home(animate=False)
            await pilot.pause()
            self.assertEqual(transcript.scroll_y, 0)
            await asyncio.to_thread(app.add_panel, "Note", "A new note arrived.")
            await pilot.pause()
            self.assertEqual(transcript.scroll_y, 0)
            await asyncio.to_thread(app.begin_narrative_stream)
            await asyncio.to_thread(app.append_narrative_stream, "The rain eases.")
            await asyncio.to_thread(app.end_narrative_stream, "The rain eases.")
            await pilot.pause()
            self.assertEqual(transcript.scroll_y, 0)
            app._reveal_all()
            await pilot.pause()
            self.assertGreater(transcript.scroll_y, 0)
            await asyncio.to_thread(app.add_panel, "Another note", "Still following.")
            await pilot.pause()
            self.assertEqual(transcript.scroll_y, transcript.max_scroll_y)
            await pilot.press("ctrl+q")

    async def test_failed_stream_is_removed_and_input_restored_without_clobbering_draft(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            await asyncio.to_thread(app.begin_narrative_stream)
            await asyncio.to_thread(app.append_narrative_stream, "Unfinished draft")
            item = app._stream_item
            self.assertIsNotNone(item)
            await asyncio.to_thread(app.discard_narrative_stream)
            await pilot.pause()
            self.assertIsNone(app._stream_item)
            self.assertNotIn(item, app._reveal_queue)
            self.assertFalse(item.widget.is_attached)
            self.assertFalse(any("Unfinished draft" in str(block) for block in app._blocks))
            await asyncio.to_thread(app.restore_input, "My original action")
            self.assertEqual(app.query_one("#cmd", Input).value, "My original action")
            app.query_one("#cmd", Input).value = "An edited action"
            await asyncio.to_thread(app.restore_input, "Do not overwrite")
            self.assertEqual(app.query_one("#cmd", Input).value, "An edited action")
            await pilot.press("ctrl+q")

    async def test_spinner_stops_and_input_ignores_unrelated_fields(self):
        app = GameApp(worker=parked_worker)
        async with app.run_test() as pilot:
            await asyncio.to_thread(app.start_loading)
            self.assertIsNotNone(app._spinner_timer)
            await asyncio.to_thread(app.stop_loading)
            self.assertIsNone(app._spinner_timer)
            self.assertIsNone(app._spinner)
            app.awaiting_input = True
            app.on_input_submitted(Input.Submitted(Input(id="some-form"), "Not a turn"))
            self.assertFalse(app.input_ready.is_set())
            self.assertEqual(app.pending_input, "")
            await pilot.press("ctrl+q")

    async def _run_driver_session(self, directory, slot, fake_call_llm, steps):
        old_root = logs.DATA_DIR
        logs.set_data_dir(directory)
        logs.init_logs()
        errors = []
        finished = threading.Event()

        def worker(ui):
            try:
                driver.game_thread(ui)
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()

        try:
            with patch.object(driver, "opening_menu", return_value=("load", slot)), \
                 patch.object(config, "needs_setup", return_value=False), \
                 patch.object(config, "make_client", return_value=Mock()), \
                 patch.object(config, "UI_TYPEWRITER_CPS", 0), \
                 patch.object(driver, "call_llm", side_effect=fake_call_llm) as mock_llm:
                app = GameApp(worker=worker)
                async with app.run_test(size=(120, 40)) as pilot:
                    async def wait_ready():
                        for _ in range(200):
                            if app.awaiting_input or finished.is_set():
                                return
                            await pilot.pause(0.02)
                        self.fail("driver did not request input")

                    await steps(app, pilot, wait_ready, mock_llm)
                    await pilot.press("ctrl+q")
                    for _ in range(200):
                        if finished.is_set():
                            break
                        await asyncio.sleep(0.02)
            self.assertTrue(finished.is_set())
            self.assertEqual(errors, [])
        finally:
            logs.set_data_dir(old_root)

    def _seed_isolated_campaign(self, directory, slot="test"):
        old_root = logs.DATA_DIR
        try:
            logs.set_data_dir(directory)
            logs.init_logs()
            path = Path(logs._slot_path(slot))
            store = CampaignStore(path)
            state = EngineState(
                PlayerCharacter("Ada", "Dockhand", "grounded"),
                location="Harbor",
                hp=50,
                max_hp=100,
                coin=20,
                weapons=[WeaponData("fists", 2), WeaponData("Iron Sword", 6, "Chipped blade.")],
                consumables=[
                    ConsumableData("Tea", "heal_10", "Warm mint brew."),
                    ConsumableData("Signal Flare", "red smoke", "Lights the pier."),
                ],
                trinkets=[TrinketData("Brass Key", "Opens the shed.")],
            )
            session = GameSession(state, store, None, "unused", logs._state_to_dict)
            before = logs._state_to_dict(state, [])
            changes = StateChanges(npcs=[
                NPCUpdate(
                    id="repairer",
                    name="Sal Neri",
                    role="tinker",
                    location="Harbor",
                    description="Smells of solder.",
                    aliases=["Patch"],
                )
            ])
            state.apply_state_changes(changes)
            session.record_turn(
                player_input="Arrive at the harbor",
                narrative="Patch waves from the workbench.",
                state_changes=changes.model_dump(mode="json"),
                state_before=before,
                memory_proposals=NarratorMemoryProposals(
                    new_entities=[EntityProposal(temporary_id="new:sal", kind="person", name="Sal Neri", aliases=["Patch"])],
                    facts=[FactProposal(subject_ref="new:sal", text="Sal fixes dock lanterns.")],
                ),
            )
            session.close()
            return path
        finally:
            logs.set_data_dir(old_root)

    async def test_mechanical_use_and_equip_persist_refresh_and_keep_busy_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._seed_isolated_campaign(directory)
            in_flight = threading.Event()
            release = threading.Event()
            seen_calls = []

            def fake_llm(*args, **kwargs):
                seen_calls.append((args[3], kwargs.get("force_situation")))
                if len(seen_calls) == 1:
                    live_state = args[2]
                    live_hp = live_state.hp
                    live_state.hp = 12  # Uncommitted live mutation must not leak to busy /hp.
                    in_flight.set()
                    try:
                        if not release.wait(3):
                            raise TimeoutError("test did not release narrator call")
                    finally:
                        live_state.hp = live_hp
                    return LLMResponse(mode="narrate", narrative="The harbor stays quiet.")
                return LLMResponse(mode="narrate", narrative="Red smoke climbs over the harbor.")

            async def steps(app, pilot, wait_ready, mock_llm):
                await wait_ready()
                self.assertIn("50%", app.query_one("#statusbar", Static).render().plain)

                # Non-mutating /use reports cleanly without calling narrator or changing SQLite.
                app.query_one("#cmd", Input).value = "/use missing potion"
                await pilot.press("enter")
                await wait_ready()
                self.assertEqual(mock_llm.call_count, 0)
                self.assertIn("isn't something you can use", str(app._blocks[-1]))

                # Mechanical /use heals, updates HUD, keeps store facts, persists to SQLite, no narrator turn.
                app.query_one("#cmd", Input).value = "/use tea"
                await pilot.press("enter")
                await wait_ready()
                self.assertEqual(mock_llm.call_count, 0)
                self.assertIn("60%", app.query_one("#statusbar", Static).render().plain)
                saved = CampaignStore(path).load_state()
                self.assertEqual(saved["hp"], 60)
                self.assertEqual([c["name"] for c in saved["consumables"]], ["Signal Flare"])
                self.assertIn("Sal fixes dock lanterns.", app.entity_info.get("sal neri", ""))

                # Mechanical /equip persists and updates HUD, no narrator turn.
                app.query_one("#cmd", Input).value = "/equip iron sword"
                await pilot.press("enter")
                await wait_ready()
                self.assertEqual(mock_llm.call_count, 0)
                self.assertIn("Iron Sword", app.query_one("#statusbar", Static).render().plain)
                saved = CampaignStore(path).load_state()
                self.assertEqual(saved["equipped_weapon"]["name"], "Iron Sword")

                # Next narrator request: busy /hp and /inventory read committed SQLite snapshot (60 HP, Iron Sword).
                app.query_one("#cmd", Input).value = "Look around"
                await pilot.press("enter")
                for _ in range(100):
                    if in_flight.is_set() and app._active_call is not None:
                        break
                    await pilot.pause(0.02)
                self.assertTrue(in_flight.is_set())
                app.query_one("#cmd", Input).value = "/hp"
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertEqual(app._blocks[-1][0], "panel")
                self.assertIn("60/100 HP", app._blocks[-1][2])
                app.query_one("#cmd", Input).value = "/inventory"
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertIn("Iron Sword", app._blocks[-1][2])
                self.assertNotIn("Tea", app._blocks[-1][2])
                release.set()
                await wait_ready()

                # Narrative /use still delegates to a narrator turn with forced "item" beat.
                app.query_one("#cmd", Input).value = "/use signal flare"
                await pilot.press("enter")
                await wait_ready()
                self.assertEqual(mock_llm.call_count, 2)
                self.assertEqual(seen_calls[1], ("use signal flare", "item"))

            await self._run_driver_session(directory, "test", fake_llm, steps)

    async def test_failed_save_restores_state_and_hud_for_use_and_equip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._seed_isolated_campaign(directory)

            def no_llm(*args, **kwargs):
                raise AssertionError("narrator should not be called")

            async def steps(app, pilot, wait_ready, mock_llm):
                await wait_ready()
                with patch.object(CampaignStore, "save_state", side_effect=sqlite3.OperationalError("disk full")):
                    app.query_one("#cmd", Input).value = "/use tea"
                    await pilot.press("enter")
                    await wait_ready()
                    self.assertEqual(mock_llm.call_count, 0)
                    self.assertIn("50%", app.query_one("#statusbar", Static).render().plain)
                    self.assertEqual(CampaignStore(path).load_state()["hp"], 50)
                    self.assertIn("Tea", [c["name"] for c in CampaignStore(path).load_state()["consumables"]])
                    self.assertNotIn("Restored 10 HP", str(app._blocks))
                    self.assertIn("could not be saved", str(app._blocks[-1]).lower())

                    app.query_one("#cmd", Input).value = "/equip iron sword"
                    await pilot.press("enter")
                    await wait_ready()
                    self.assertEqual(mock_llm.call_count, 0)
                    self.assertIn("fists", app.query_one("#statusbar", Static).render().plain)
                    self.assertEqual(CampaignStore(path).load_state()["equipped_weapon"]["name"], "fists")
                    self.assertNotIn("Equipped: Iron Sword", str(app._blocks))
                    self.assertIn("could not be saved", str(app._blocks[-1]).lower())

                # Live state itself was restored, so read-outs match the rolled-back state.
                app.query_one("#cmd", Input).value = "/hp"
                await pilot.press("enter")
                await wait_ready()
                self.assertIn("50/100 HP", str(app._blocks[-1]))
                app.query_one("#cmd", Input).value = "/inventory"
                await pilot.press("enter")
                await wait_ready()
                self.assertIn("Tea", str(app._blocks[-1]))
                self.assertIn("Weapon: fists", str(app._blocks[-1]))
                self.assertIn("Sal fixes dock lanterns.", app.entity_info.get("sal neri", ""))

            await self._run_driver_session(directory, "test", no_llm, steps)

    async def test_unique_saved_npc_alias_opens_canonical_inspect_without_collisions_or_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "aliases.sqlite3"
            store = CampaignStore(path)
            state = EngineState(
                PlayerCharacter("Ada", "Dockhand", "grounded"),
                location="Harbor",
                weapons=[WeaponData("fists", 2), WeaponData("Dagger", 4)],
            )
            session = GameSession(state, store, None, "unused", logs._state_to_dict)
            before = logs._state_to_dict(state, [])
            changes = StateChanges(npcs=[
                NPCUpdate(
                    id="repairer",
                    name="Sal Neri",
                    role="tinker",
                    location="Harbor",
                    description="Smells of solder.",
                    aliases=["Patch"],
                ),
            ])
            state.apply_state_changes(changes)
            session.record_turn(
                player_input="Meet Sal",
                narrative="Patch waves from the workbench.",
                state_changes=changes.model_dump(mode="json"),
                state_before=before,
                memory_proposals=NarratorMemoryProposals(
                    new_entities=[
                        EntityProposal(temporary_id="new:sal", kind="person", name="Sal Neri", aliases=["Patch"]),
                        EntityProposal(temporary_id="new:lantern", kind="item", name="Lantern"),
                    ],
                    facts=[FactProposal(subject_ref="new:sal", text="Sal fixes dock lanterns.")],
                ),
            )
            # Add colliding aliases in memory to confirm collisions are never guessed.
            state.npcs["repairer"].aliases.extend(["Dagger", "Lantern", "Red"])
            state.npcs["rival"] = NPCRecord(id="rival", name="Tomas", aliases=["Red"])

            # Existing compute_highlight_spans signature remains intact without npc_aliases.
            plain_spans = highlight.compute_highlight_spans(
                "Sal Neri waits.", player_name="Ada", locations=[], items=[], descriptors=[], npcs=["Sal Neri"],
            )
            self.assertEqual(len(plain_spans), 1)

            app = GameApp(worker=parked_worker)
            async with app.run_test(size=(120, 40)) as pilot:
                app._cps = 0
                await asyncio.to_thread(_refresh_ui, app, state, store)
                await pilot.pause()

                # Canonical Sal Neri appears once in Inspect; no duplicate Patch entry.
                option_labels = [
                    opt.prompt.plain.strip()
                    for opt in app.query_one("#inspect-list", OptionList).options
                    if not opt.disabled
                ]
                self.assertEqual(option_labels.count("Sal Neri"), 1)
                self.assertNotIn("Patch", option_labels)

                # Prose highlights unique alias Patch -> canonical Sal Neri, ignores partial words and collisions.
                rendered = app._render("Patch fixed a patched Lantern with Red and Dagger.")
                clicks = {
                    rendered.plain[s.start:s.end]: s.style.meta.get("@click")
                    for s in rendered.spans
                    if hasattr(s.style, "meta") and s.style.meta.get("@click")
                }
                self.assertEqual(clicks.get("Patch"), "app.inspect('sal neri')")
                self.assertNotIn("patched", clicks)
                self.assertNotIn("Red", clicks)
                self.assertNotIn("Lantern", clicks)
                self.assertEqual(clicks.get("Dagger"), "app.inspect('dagger')")

                # Clicking Patch in the transcript opens Sal Neri's Inspect card.
                await asyncio.to_thread(app.add_narrative, "Patch nods from the doorway.", instant=True)
                await pilot.pause()
                block = list(app._transcript().children)[-1]
                app.query_one("#card-inspect").collapsed = True
                await pilot.click(block, offset=(2, 0))
                await pilot.pause()
                pane = app.query_one("#inspect-detail", Static)
                self.assertFalse(app.query_one("#card-inspect").collapsed)
                self.assertIn("Sal Neri", pane.render().plain)
                self.assertIn("Sal fixes dock lanterns.", pane.render().plain)

                # Narrow width keeps modal inspect with canonical title and Esc dismissal.
                await pilot.resize_terminal(65, 24)
                await pilot.pause()
                self.assertFalse(app.query_one("#sidebar").display)
                app.action_inspect("Patch")
                await pilot.pause()
                self.assertIsInstance(app.screen, ChoiceScreen)
                self.assertEqual(app.screen.query_one("#modal-box").border_title, "Sal Neri")
                self.assertIn("Sal Neri", app.screen.query_one(".modal-body", Static).render().plain)
                await pilot.press("escape")
                self.assertNotIsInstance(app.screen, ChoiceScreen)
                await pilot.press("ctrl+q")
            session.close()


if __name__ == "__main__":
    unittest.main()
