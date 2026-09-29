"""Textual interaction and layout checks with no model calls."""

import asyncio
import unittest

from textual.widgets import Button, Input, Static, TextArea
from unittest.mock import patch

from game.tui import APIKeyScreen, ChoiceScreen, GameApp, NewGameScreen
from game import config, palette


def parked_worker(ui):
    ui.menu_ready.wait()


class UITests(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
