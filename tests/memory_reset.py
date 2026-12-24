"""Fresh-save cutover checks. No API calls: python3 -m tests.memory_reset."""

import asyncio
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from game import logs
from game.engine import EngineState, NPCRecord, PlayerCharacter
from game.game_logic import handle_local_command
from game.memory import CampaignStore, SCHEMA_VERSION
from game.schema import FactProposal, MemoryRequest, NarratorMemoryProposals, StateChanges
from game.session import GameSession


def seed_campaign(path):
    state = EngineState(PlayerCharacter("Ada", "traveller", "plain"), location="Harbor")
    state.npcs["greta"] = NPCRecord("greta", "Greta", location="Harbor")
    store = CampaignStore(path)
    session = GameSession(state, store, None, "unused", logs._state_to_dict)
    session.context()
    greta = store.resolve_alias("Greta", kind="person")
    before = logs._state_to_dict(state)
    state.session_turn = 1
    session.record_turn("I ask for a room.", "Greta promises you a room.", {}, before,
        memory_proposals=NarratorMemoryProposals(facts=[
            FactProposal(subject_ref=greta, text="Greta promised a room."),
            FactProposal(subject_ref=greta, text="SECRET silver trapdoor", visibility="hidden"),
            FactProposal(subject_ref=greta, text="HINT unexplained footsteps", visibility="hinted"),
        ]))
    session.close()
    return store


class FreshSaveTests(unittest.TestCase):
    def test_live_fixture_uses_source_linked_setup_not_legacy_notes(self):
        from tests.memory_live import _new_state, _seed_world
        with tempfile.TemporaryDirectory() as directory:
            state = _new_state()
            store = CampaignStore(Path(directory) / "fixture.sqlite3")
            session = GameSession(state, store, None, "unused", logs._state_to_dict)
            try:
                _seed_world(session)
                self.assertEqual(len(store.known_facts()), 4)
                self.assertEqual(store.recent_turns()[0].turn_number, 0)
                self.assertEqual(state.session_turn, 0)
                self.assertNotIn("world_facts", store.load_state())
                with store._connect() as db:
                    self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            finally:
                session.close()

    def test_old_and_future_files_are_rejected_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            for version in (1, 5, SCHEMA_VERSION + 1):
                path = Path(directory) / f"v{version}.sqlite3"
                with sqlite3.connect(path) as db:
                    db.execute("CREATE TABLE campaign (id INTEGER PRIMARY KEY, schema_version INTEGER)")
                    db.execute("INSERT INTO campaign VALUES (1, ?)", (version,))
                    db.execute(f"PRAGMA user_version={version}")
                original = path.read_bytes()
                with self.assertRaisesRegex(RuntimeError, "start a new campaign"):
                    CampaignStore(path)
                self.assertEqual(original, path.read_bytes())

    def test_fresh_schema_has_no_retired_storage_or_output_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(Path(directory) / "fresh.sqlite3")
            with store._connect() as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                columns = {r[1] for r in db.execute("PRAGMA table_info(turns)")}
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertFalse({"memory_cards", "archive_batches"} & tables)
            self.assertNotIn("archive_batch_id", columns)
            self.assertNotIn("card_ids", MemoryRequest.model_fields)
            self.assertFalse({"world_facts_add", "new_log_needed"} & StateChanges.model_fields.keys())
            self.assertNotIn("world_facts", EngineState.__dataclass_fields__)
            self.assertNotIn("facts", NPCRecord.__dataclass_fields__)

    def test_saved_facts_drive_commands_and_exports_without_leaking_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fresh.sqlite3"
            seed_campaign(path)
            store = CampaignStore(path)
            state, _ = logs.state_from_dict(store.load_state())
            text = "\n".join([
                handle_local_command("chronicle", state, store),
                handle_local_command("people", state, store),
                logs.format_character_sheet(state, store.known_facts()),
            ])
            from game.driver import _entity_info_for_ui
            text += "\n" + "\n".join(_entity_info_for_ui(state, store).values())
            self.assertIn("Greta promised a room.", text)
            self.assertNotIn("SECRET", text)
            self.assertNotIn("HINT", text)
            self.assertNotIn("world_facts", store.load_state())
            self.assertNotIn("facts", store.load_state()["npcs"]["greta"])
            result = store.retrieve_request(MemoryRequest(entity_ids=[store.resolve_alias("Greta")]))
            self.assertIn("SECRET silver trapdoor", result.text)
            self.assertEqual(len(store.recent_turns()), 1)

    def test_textual_driver_load_save_and_reopen(self):
        from game import driver, config
        from game.tui import GameApp
        from textual.widgets import Input

        old_root = logs.DATA_DIR
        try:
            with tempfile.TemporaryDirectory() as directory:
                logs.set_data_dir(directory)
                logs.init_logs()
                seed_campaign(logs._slot_path("fresh"))
                errors = []
                finished = threading.Event()
                client = Mock()
                client.chat.completions.parse.side_effect = AssertionError("unexpected API call")

                def worker(ui):
                    try:
                        driver.game_thread(ui)
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        finished.set()

                async def run():
                    app = GameApp(worker=worker)
                    async with app.run_test() as pilot:
                        async def ready():
                            for _ in range(100):
                                if app.awaiting_input or finished.is_set():
                                    return
                                await pilot.pause(0.02)
                            self.fail("driver did not request input")

                        for command in ("/chronicle", "/people", "/sheet", "/save copied"):
                            await ready()
                            self.assertFalse(errors)
                            app.query_one("#cmd", Input).value = command
                            await pilot.press("enter")
                            await pilot.pause(0.05)
                        await ready()
                        await pilot.press("ctrl+q")
                        for _ in range(100):
                            if finished.is_set():
                                break
                            await asyncio.sleep(0.02)

                with patch.object(driver, "opening_menu", return_value=("load", "fresh")), \
                     patch.object(config, "needs_setup", return_value=False), \
                     patch.object(config, "make_client", return_value=client), \
                     patch.object(config, "UI_TYPEWRITER_CPS", 0):
                    asyncio.run(run())
                self.assertTrue(finished.is_set())
                self.assertEqual(errors, [])
                client.chat.completions.parse.assert_not_called()
                for slot in ("fresh", "copied"):
                    state, _ = logs.load_game(slot)
                    self.assertEqual(state.session_turn, 1)
                    store = CampaignStore(logs._slot_path(slot))
                    self.assertIn("promised a room", handle_local_command("chronicle", state, store))
                sheet = logs.format_character_sheet(state, store.known_facts())
                self.assertFalse((Path(logs.EXPORTS_DIR) / "characters").exists())
                self.assertIn("promised a room", sheet)
                self.assertNotIn("SECRET", sheet)
        finally:
            logs.set_data_dir(old_root)


if __name__ == "__main__":
    unittest.main()
