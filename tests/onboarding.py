"""Targeted setup and prompt checks. No provider calls."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from dotenv import dotenv_values
from game import config, logs
from game.engine import EngineState, PlayerCharacter, DEFAULT_SETTING, DEFAULT_TONE
from game.game_logic import call_llm, campaign_system_prompt
from game.driver import _resume_session
from game.memory import CampaignStore
from game.schema import LLMResponse
from game.stats import SessionStats


class CampaignPreferenceTests(unittest.TestCase):
    def test_stream_delivers_prose_before_completion_and_records_first_arrival(self):
        from types import SimpleNamespace
        state = EngineState(PlayerCharacter("Ada", "", ""))
        chunks = []
        stats = SessionStats()
        response = LLMResponse(mode="narrate", narrative="Rain falls.")
        completion = SimpleNamespace(usage=SimpleNamespace(
            prompt_tokens=100, completion_tokens=50,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=42),
        ), choices=[SimpleNamespace(
            message=SimpleNamespace(parsed=response))])

        class Stream:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def __iter__(self):
                yield SimpleNamespace(type="content.delta", parsed={"mode": "narrate"})
                yield SimpleNamespace(type="content.delta", parsed={"mode": "narrate", "narrative": "Rain"})
                yield SimpleNamespace(type="content.delta", parsed={"mode": "narrate", "narrative": "Rain falls."})
            def get_final_completion(self):
                if chunks != ["Rain", " falls."]:
                    raise AssertionError("prose was buffered until completion")
                return completion

        client = Mock()
        client.chat.completions.stream.return_value = Stream()
        result = call_llm(client, "rules", state, "Look around.",
                          on_delta=chunks.append, session_stats=stats)
        self.assertEqual(result.narrative, "Rain falls.")
        client.chat.completions.parse.assert_not_called()
        record = stats.calls[0]
        self.assertTrue(record.stream_requested)
        self.assertIsNotNone(record.first_narrative_ms)
        self.assertLessEqual(record.first_narrative_ms, record.latency_ms)
        self.assertLessEqual(record.first_content_ms, record.first_narrative_ms)
        self.assertEqual(record.reasoning_tokens, 42)

    def test_key_loading_and_private_env_updates(self):
        try:
            with tempfile.TemporaryDirectory() as directory:
                env_path = Path(directory) / ".env"
                with patch.object(config, "ENV_PATH", env_path), patch.dict(os.environ, {}, clear=True):
                    config.write_env({"OPENAI_API_KEY": "fake-fallback", "UI_THEME": "dark"})
                    config.reload()
                    self.assertEqual(config.API_KEY, "fake-fallback")
                    config.write_env({"LLM_API_KEY": "your-api-key-here"})
                    config.reload()
                    self.assertEqual(config.API_KEY, "fake-fallback")
                    config.write_env({"LLM_API_KEY": "fake # 'quoted' key"})
                    config.reload()
                    self.assertEqual(config.API_KEY, "fake # 'quoted' key")
                    self.assertEqual(dotenv_values(env_path)["UI_THEME"], "dark")
                    if os.name != "nt":
                        self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
        finally:
            config._read_env()

    def test_preferences_survive_save_and_load(self):
        state = EngineState(PlayerCharacter(
            "Ada", "airship mechanic", "wry and terse", "steampunk", "No magic."
        ))
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(logs, "SAVES_DIR", directory):
                logs.save_game(state, [], "preferences")
                loaded, _ = logs.load_game("preferences")
        self.assertEqual(loaded.player, state.player)
        self.assertIn("WORLD / SETTING: steampunk", loaded.to_prompt_string())
        self.assertIn("PLAYER'S CHOSEN TONE: wry and terse", loaded.to_prompt_string())
        self.assertIn("CAMPAIGN NOTES: No magic.", loaded.to_prompt_string())
        snapshot = logs._state_to_dict(state)
        del snapshot["player"]["notes"]
        self.assertEqual(logs.state_from_dict(snapshot)[0].player.notes, "")

    def test_blank_preferences_have_explicit_defaults(self):
        player = PlayerCharacter("Wanderer", "", "")
        preferences = json.loads(campaign_system_prompt("rules", player).split(
            "CAMPAIGN PREFERENCES\n", 1)[1])
        self.assertEqual(preferences, {
            "setting": DEFAULT_SETTING, "tone": DEFAULT_TONE, "additional_notes": ""
        })

    def test_each_narrator_pass_sends_and_budgets_preferences(self):
        state = EngineState(PlayerCharacter(
            "Ada", "mechanic", "warm", "steampunk", "No magic.\nFocus on repairs."
        ))
        client = Mock()
        client.chat.completions.parse.return_value = Mock(
            usage=None,
            choices=[Mock(message=Mock(parsed=LLMResponse(
                mode="narrate", narrative="You check the engine."
            )))],
        )
        from game import packet
        for situation, allow_lookup in (("opening", False), ("search", True),
                                        ("search", False), ("aftermath", False)):
            with self.subTest(situation=situation, allow_lookup=allow_lookup):
                with patch.object(packet, "build_context_packet",
                                  wraps=packet.build_context_packet) as build:
                    call_llm(client, "rules", state, "Inspect the engine.",
                             force_situation=situation,
                             allow_context_request=allow_lookup,
                             session_stats=SessionStats())
                sent = client.chat.completions.parse.call_args.kwargs["messages"][0]["content"]
                self.assertEqual(sent, build.call_args.args[0])
                self.assertEqual(sent, campaign_system_prompt("rules", state.player))
                self.assertEqual(sent.count("CAMPAIGN PREFERENCES"), 1)


class CampaignResumeTests(unittest.TestCase):
    def test_early_save_replays_only_last_turn_including_combat_aftermath(self):
        state = EngineState(PlayerCharacter("Ada", "", ""))
        state.session_turn = 2
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(logs, "SAVES_DIR", directory):
                logs.save_game(state, [], "resume")
                store = CampaignStore(logs._slot_path("resume"))
                store.append_turn(1, "Look around.", "A quiet street.", {})
                store.append_turn(
                    2, "Protect Mara.", "You step between them. [No retreat.]", {},
                    combat={"result": "victory", "log": ["The thief flees."]},
                    aftermath="Mara thanks you.",
                )
                loaded, transcript = logs.load_game("resume")
        ui, client = Mock(), Mock()
        _resume_session(ui, client, loaded, transcript)
        ui.add_narrative.assert_called_once_with(transcript[-1], instant=True)
        recalled = ui.add_narrative.call_args.args[0]
        self.assertIn("[No retreat.]", recalled)
        self.assertIn("Combat: victory. The thief flees.", recalled)
        self.assertIn("Aftermath: Mara thanks you.", recalled)
        self.assertNotIn("A quiet street.", recalled)
        self.assertEqual(client.mock_calls, [])

    def test_save_without_source_turns_still_resumes(self):
        ui, client = Mock(), Mock()
        _resume_session(ui, client, EngineState(PlayerCharacter("Ada", "", "")), [])
        ui.add_narrative.assert_not_called()
        ui.add_panel.assert_called_once()
        self.assertEqual(client.mock_calls, [])


if __name__ == "__main__":
    unittest.main()
