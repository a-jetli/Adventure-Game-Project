import json, os, sqlite3, subprocess, sys, tempfile, threading, time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from dotenv import dotenv_values
from openai import APIConnectionError, AuthenticationError, RateLimitError

from game import calls, config, driver, narrator, saves, session as game_session, window
from game.engine import DEFAULT_SETTING, DEFAULT_TONE, TrinketData, state_from_dict, state_to_dict
from game.memory import CampaignStore
from game.schema import LLMResponse, MemoryRequest
from tests.helpers import GameTest, NEW, OPENING, Player, Provider, reply


def _request():
    return httpx.Request("POST", "https://example.invalid")


class _Stream:
    def __init__(self, events, final=None, on_close=None):
        self.events, self.final, self.on_close = events, final, on_close

    def __enter__(self): return self
    def __exit__(self, *_): return False
    def __iter__(self): return iter(self.events()) if callable(self.events) else iter(self.events)
    def get_final_completion(self): return self.final() if callable(self.final) else self.final
    def close(self): self.on_close and self.on_close()


class OpeningAndStreamingTests(GameTest):
    def test_opening_scene_saves_turn_one_preferences_and_hidden_memory(self):
        character = {"name": "Ada", "background": "bridge keeper", "setting": "river country",
                     "tone": "plain", "notes": "No magic."}
        opening = reply(
            "Ada wakes beneath the River Arch.", location="River Arch", location_type="landmark",
            location_summary="An old stone river arch.", region="The Low Reach",
            memory={"new_entities": [{"temporary_id": "new:arch", "kind": "location", "name": "River Arch"}],
                    "facts": [{"subject_ref": "new:arch", "text": "A sealed niche lies behind the footing.",
                               "visibility": "hidden"}]},
        )
        player = Player([{"do": "new", "character": character}], [opening]).play()
        store = CampaignStore(saves.slot_path("ada"))
        turns, saved = store.turns(), self.saved("ada")
        self.assertEqual((player.seen("narrative"), len(turns), turns[0].player_input),
                         (["Ada wakes beneath the River Arch."], 1, "[opening scene]"))
        self.assertEqual((saved.player.background, saved.player.setting, saved.player.tone, saved.player.notes),
                         ("bridge keeper", "river country", "plain", "No magic."))
        with store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT visibility, source_turn_id FROM facts").fetchone()),
                             ("hidden", turns[0].id))

    def test_failed_opening_offers_retry_and_declining_leaves_no_empty_save(self):
        fail = APIConnectionError(request=_request())
        with mock.patch.object(calls, "retry_delay", return_value=0):
            first = Player([NEW, "again"], [fail, fail, reply("Rain on the quay.", **OPENING)]).play()
        self.assertEqual((first.seen("narrative"), len(saves.list_saves())), (["Rain on the quay."], 1))
        saves.delete_save("maren")
        with mock.patch.object(calls, "retry_delay", return_value=0):
            Player([NEW, "back"], [fail, fail]).play()
        self.assertEqual(saves.list_saves(), [])

    def test_reopening_a_campaign_replays_recent_turns_and_handles_an_empty_save(self):
        session = self.new_session(self.new_state(), name="Maren")
        self.turn(session, "You wake.", "[opening scene]")
        self.turn(session, "A quiet street.", "Look around.")
        before = state_to_dict(session.state)
        session.state.session_turn += 1
        session.store.commit_turn(
            state_data=state_to_dict(session.state), state_before=before, player_input="Protect Mara.",
            narrative="You step between them.", state_changes={},
            combat={"result": "victory", "log": ["The thief flees"]}, aftermath="Mara thanks you.",
        )
        session.close()
        loaded = Player([{"do": "load", "slot": "maren"}]).play()
        shown = [e["text"] for e in loaded.events if e["t"] == "block" and e["kind"] in ("player", "narrative", "combat")]
        self.assertEqual(shown, ["You wake.", "Look around.", "A quiet street.", "Protect Mara.",
                                 "You step between them.", "You won the fight.", "Mara thanks you."])
        self.new_session(self.new_state(), name="Empty")
        self.assertEqual(Player([{"do": "load", "slot": "empty"}]).play().seen("narrative"), [])

    def test_streaming_delivers_prose_early_silences_memory_lookups_and_tidies_punctuation(self):
        chunks, ev = [], lambda parsed: SimpleNamespace(type="content.delta", parsed=parsed)
        done = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=40,
                                  prompt_tokens_details=SimpleNamespace(cached_tokens=20)),
            choices=[SimpleNamespace(message=SimpleNamespace(parsed=reply("Rain—falls.")))],
        )
        client = mock.Mock()
        client.chat.completions.stream.return_value = _Stream(
            [ev({"mode": "narrate"}), ev({"mode": "narrate", "narrative": "Rain"}),
             ev({"mode": "narrate", "narrative": "Rain—falls."})],
            lambda: done if chunks == ["Rain", "—falls."] else (_ for _ in ()).throw(AssertionError("buffered")),
        )
        result = narrator.narrate(client, "RULES", self.new_state(), "Look.",
                                  context=game_session.CampaignContext(), on_text=chunks.append)
        self.assertEqual((result.narrative, narrator.tidy_prose(result.narrative)), ("Rain — falls.", "Rain — falls."))
        client.chat.completions.parse.assert_not_called()
        entry = json.loads((Path(os.environ["GAME_DATA_DIR"]) / "calls.jsonl").read_text().splitlines()[-1])
        self.assertEqual((entry["input"], entry["cached"], entry["output"]), (100, 20, 40))

        lookup_chunks = []
        req_done = SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(
            parsed=LLMResponse(mode="request_memory", context_request=MemoryRequest(queries=["bridge"]))))])
        client.chat.completions.stream.return_value = _Stream(
            [ev({"mode": "request_memory", "narrative": "private"})], req_done)
        req = narrator.narrate(client, "RULES", self.new_state(), "Look.", context=game_session.CampaignContext(),
                               allow_look_up=True, on_text=lookup_chunks.append)
        self.assertEqual((req.mode, lookup_chunks), ("request_memory", []))


class RetryStopAndRefusalTests(GameTest):
    def test_a_temporary_failure_retries_once_and_discards_partial_prose(self):
        self.new_session(self.new_state(), name="Maren")
        attempts = [0]

        def fail_mid_stream():
            yield SimpleNamespace(type="content.delta", parsed={"mode": "narrate", "narrative": "Unfinished prose"})
            raise APIConnectionError(request=_request())

        player = Player([{"do": "load", "slot": "maren"}, "I wait."], [reply("The fog lifts.")])
        real_stream = player.provider.stream
        player.provider.chat.completions.stream = lambda **req: (
            attempts.__setitem__(0, attempts[0] + 1),
            _Stream(fail_mid_stream) if attempts[0] == 1 else real_stream(**req),
        )[1]
        with mock.patch.object(calls, "retry_delay", return_value=0):
            player.play()
        self.assertEqual((attempts[0], player.seen("narrative")), (2, ["The fog lifts."]))
        self.assertTrue(any(e["t"] == "remove" for e in player.events))
        self.assertTrue(any(e["t"] == "toast" and "Trying once more" in e["text"] for e in player.events))

    def test_two_temporary_failures_leave_the_turn_undone_and_restore_input(self):
        self.new_session(self.new_state(), name="Maren")
        fail = APIConnectionError(request=_request())
        with mock.patch.object(calls, "retry_delay", return_value=0):
            player = Player([{"do": "load", "slot": "maren"}, "I knock.", "I knock again."],
                            [fail, fail, reply("The door opens.")]).play()
        self.assertTrue(any(e["t"] == "restore" and e["text"] == "I knock." for e in player.events))
        self.assertEqual((len(CampaignStore(saves.slot_path("maren")).turns()), player.seen("narrative")[-1]),
                         (1, "The door opens."))

    def test_bad_credentials_quota_invalid_replies_and_long_delays_never_retry(self):
        auth = AuthenticationError("secret provider body", response=httpx.Response(401, request=_request()), body={})
        quota = RateLimitError("no credits", response=httpx.Response(429, request=_request()),
                               body={"code": "insufficient_quota"})
        slow = RateLimitError("busy", response=httpx.Response(429, request=_request(), headers={"retry-after": "120"}),
                              body={"code": "rate_limit_exceeded"})
        self.assertEqual((calls.retryable(quota), calls.retry_delay(slow)), (False, 120))
        for error in (auth, quota, slow, ValueError("bad response")):
            with self.subTest(error=type(error).__name__):
                self.new_session(self.new_state(), name="Err")
                player = Player([{"do": "load", "slot": "err"}, "I check the lock."], [error]).play()
                self.assertEqual((len(player.provider.requests), CampaignStore(saves.slot_path("err")).turns()), (1, []))
                self.assertTrue(any(e["t"] == "restore" and e["text"] == "I check the lock." for e in player.events))
                self.assertNotIn("secret provider body", " ".join(player.seen("system")))
        self.assertNotIn("secret provider body", (Path(os.environ["GAME_DATA_DIR"]) / "calls.jsonl").read_text())
        with mock.patch.object(config, "OpenAI") as factory:
            config.make_client()
        self.assertEqual((factory.call_args.kwargs["max_retries"], factory.call_args.kwargs["timeout"]),
                         (0, config.REQUEST_TIMEOUT_SECONDS))

    def test_stopping_a_reply_closes_the_stream_never_retries_and_keeps_input(self):
        self.new_session(self.new_state(), name="Stop")
        started, closed, get_final = threading.Event(), threading.Event(), mock.Mock()

        def stalled():
            started.set()
            if not closed.wait(2):
                raise TimeoutError("stream did not close")
            yield SimpleNamespace(type="content.delta", parsed={"mode": "narrate", "narrative": "Late prose"})

        player = Player([{"do": "load", "slot": "stop"}, "I open the chest."])
        player.provider.chat.completions.stream = lambda **req: _Stream(stalled, get_final, closed.set)
        stopper = threading.Thread(target=lambda: started.wait(2) and player.window.receive({"t": "stop"}), daemon=True)
        stopper.start()
        player.play()
        stopper.join(2)
        get_final.assert_not_called()
        self.assertTrue(any("Stopped" in text for text in player.seen("system")))
        self.assertTrue(any(e["t"] == "restore" and e["text"] == "I open the chest." for e in player.events))
        self.assertEqual(CampaignStore(saves.slot_path("stop")).turns(), [])

    def test_stopping_after_a_fight_keeps_the_win(self):
        session = self.new_session(self.new_state(), name="FightStop")
        self.turn(session, "At the quay.", "[opening scene]")
        session.close()
        player = Player(
            [{"do": "load", "slot": "fightstop"}, "Fight"],
            [reply("A thug swings.", combat_triggered=True,
                   encounters=[{"name": "Thug", "difficulty": "trivial", "count": 1}]),
             lambda _p: (player.window.receive({"t": "stop"}), reply("Late aftermath."))[1]],
        )
        player.play()
        saved = self.saved("fightstop")
        turns = CampaignStore(saves.slot_path("fightstop")).turns()
        self.assertEqual((saved.session_turn, saved.fight, len(turns), turns[-1].recap),
                         (2, None, 2, "A thug swings. You won the fight."))

    def test_an_unaffordable_purchase_refuses_the_turn_and_leaves_no_trace(self):
        self.new_session(self.new_state(coin=20), name="Shop")
        bad = reply("You buy the compass.", location="Market", coin_delta=-30,
                    inventory={"trinkets_add": [{"name": "Compass"}]})
        player = Player([{"do": "load", "slot": "shop"}, "I buy the compass."], [bad, bad]).play()
        self.assertEqual((self.saved("shop").coin, self.saved("shop").location, self.saved("shop").trinkets,
                          CampaignStore(saves.slot_path("shop")).turns(), player.seen("narrative")),
                         (20, "Tessel Quay", [], [], []))
        self.assertTrue(any("cannot afford" in text.lower() for text in player.seen("system")))
        self.assertTrue(any(e["t"] == "restore" and e["text"] == "I buy the compass." for e in player.events))

    def test_a_price_you_cannot_pay_is_played_as_a_refusal_and_a_thief_takes_only_what_you_have(self):
        self.new_session(self.new_state(coin=3), name="Debt")
        player = Player([{"do": "load", "slot": "debt"}, "I pay Bram the eleven.", "I sleep."], [
            reply("Bram pockets eleven coins.", coin_delta=-11), reply("Bram counts three and pushes them back."),
            reply("A thief takes fifty.", coin_delta=-50), reply("A thief empties your purse.", coin_delta=-50)]).play()
        self.assertEqual(player.seen("narrative"),
                         ["Bram counts three and pushes them back.", "A thief empties your purse."])
        self.assertEqual((self.saved("debt").coin, self.saved("debt").session_turn), (0, 2))
        self.assertIn("They have exactly 3.", player.provider.prompts[1])
        self.assertNotIn("They have exactly", player.provider.prompts[0] + player.provider.prompts[2])
        self.assertEqual(player.seen("system"), ["Money down 3."])

    def test_an_invalid_aftermath_purchase_preserves_combat_state_and_discards_contradictory_prose(self):
        self.new_session(self.new_state(coin=1, hp=80, max_hp=100), name="Loot")
        bad = reply("You buy a spyglass.", coin_delta=-12, inventory={"trinkets_add": [{"name": "Spyglass"}]})
        player = Player([{"do": "load", "slot": "loot"}, "I fight."],
                        [reply("A rat lunges.", combat_triggered=True,
                               encounters=[{"name": "Rat", "difficulty": "trivial", "count": 1}]), bad]).play()
        saved = self.saved("loot")
        self.assertEqual((saved.coin, saved.trinkets, CampaignStore(saves.slot_path("loot")).turns()[-1].aftermath),
                         (1, [], ""))
        self.assertNotIn("You buy a spyglass.", player.seen("narrative"))

    def test_failed_saves_and_mid_commit_crashes_keep_the_previous_turn_and_notices_stay_clean(self):
        session = self.new_session(self.new_state(coin=30), name="Disk")
        self.turn(session, "Before.", "[opening scene]")
        session.close()
        with mock.patch.object(CampaignStore, "commit_turn", side_effect=sqlite3.OperationalError("disk full")):
            player = Player([{"do": "load", "slot": "disk"}, "I walk north."],
                            [reply("You reach the ridge.", location="Ridge",
                                   quest_added={"id": "q1", "title": "Cross", "description": "d"})]).play()
        self.assertEqual((self.saved("disk").location, self.saved("disk").session_turn, player.seen("narrative"),
                          player.seen("notice")), ("Tessel Quay", 1, ["Before."], []))
        self.assertIn("I walk north.", player.seen("player"))

        with mock.patch.object(CampaignStore, "commit_turn", side_effect=sqlite3.OperationalError("disk full")):
            Player([{"do": "load", "slot": "disk"}, "Fight"],
                   [reply("A thug swings.", combat_triggered=True,
                          encounters=[{"name": "Thug", "difficulty": "trivial", "count": 1}]), reply("Over.")]).play()
        self.assertEqual((self.saved("disk").session_turn, self.saved("disk").fight), (1, None))

        crash = ("import os, sys\nfrom game.engine import state_from_dict, state_to_dict\n"
                 "from game.memory import CampaignStore\nstore = CampaignStore(sys.argv[1])\n"
                 "s = state_from_dict(store.load_state()); b = state_to_dict(s)\ns.session_turn += 1; s.coin = 999\n"
                 "store._save_state = lambda *a, **k: os._exit(9)\n"
                 "store.commit_turn(state_data=state_to_dict(s), state_before=b, player_input='X', narrative='Y', state_changes={})")
        done = subprocess.run([sys.executable, "-c", crash, str(saves.slot_path("disk"))],
                              cwd=Path(__file__).resolve().parent.parent, timeout=10, capture_output=True)
        self.assertEqual((done.returncode, self.saved("disk").coin, len(CampaignStore(saves.slot_path("disk")).turns())),
                         (9, 30, 1))

        notices = Player([NEW, "I accept.", "I follow tracks.", "I finish."], [
            reply("Rain.", **OPENING),
            reply("Deal.", quest_added={"id": "q1", "title": "Find the Ferryman", "description": "d"}),
            reply("Tracks.", quest_updated={"id": "q1", "stage": "reached crossing"}),
            reply("Found.", quest_updated={"id": "q1", "status": "completed"}),
        ]).play()
        self.assertEqual([(e["label"], e["text"]) for e in notices.events if e["t"] == "block" and e["kind"] == "notice"],
                         [("New quest", "Find the Ferryman"), ("Quest completed", "Find the Ferryman")])


class SaveProviderAndWindowTests(GameTest):
    def test_save_copies_long_duplicate_names_and_deleting_saves(self):
        player = Player([NEW, {"do": "save", "name": "before docks"}, {"do": "save", "name": "before docks"},
                         {"do": "save", "name": ""}, "I move on."],
                        [reply("Rain.", **OPENING), reply("At the warehouse.", location="Warehouse")]).play()
        self.assertEqual((self.saved("maren").location, self.saved("before docks").location,
                          self.saved("before docks 2").location, self.saved("Maren turn 1").location),
                         ("Warehouse", "Tessel Quay", "Tessel Quay", "Tessel Quay"))
        self.assertTrue(any(e["t"] == "toast" and "before docks" in e["text"] for e in player.events))
        self.assertEqual({(item["name"], item["copy"]) for item in saves.list_saves()},
                         {("Maren", ""), ("Maren", "before docks"), ("Maren", "before docks 2"), ("Maren", "maren turn 1")})
        slots = []
        for _ in range(3):
            slot = saves.unused_slot('\U0001f525 St. Anne: The "Long Road"?* ' * 20)
            slots.append(slot)
            path = saves.slot_path(slot)
            self.assertFalse(any(ch in path.name for ch in '<>:"\\|?*'))
            CampaignStore(path)
        self.assertEqual(len(set(slots)), 3)
        target = saves.slot_path("before docks")
        Player([{"do": "delete", "slot": "before docks"}]).play()
        self.assertFalse(target.exists() or target.with_name(target.name + "-wal").exists())
        self.assertNotIn("before_docks", [item["slot"] for item in saves.list_saves()])

    def test_save_list_skips_bad_files_and_loading_mid_game_switches_campaigns(self):
        Player([NEW, "I ask Orla."], [reply("Quay.", **OPENING), reply("Orla nods.")]).play()
        other = {"do": "new", "character": {"name": "Bram", "background": "smith", "setting": "", "tone": "dry", "notes": ""}}
        Player([other], [reply("Forge fires.", location="Old Forge", region="Ironworks")]).play()
        (saves.campaigns_dir() / "broken.sqlite3").write_text("not a campaign")
        (saves.campaigns_dir() / "old.json").write_text('{"player": {"name": "Old"}}')
        self.assertEqual([(item["slot"], item["name"]) for item in saves.list_saves()], [("bram", "Bram"), ("maren", "Maren")])
        switched = Player([{"do": "load", "slot": "maren"}, "I buy rope.", {"do": "load", "slot": "bram"}, "I stoke the fire."],
                          [reply("You take the rope.", coin_delta=-5), reply("Sparks rise.")]).play()
        self.assertEqual((self.saved("maren").coin, self.saved("bram").session_turn, switched.world["player"]["name"],
                          switched.seen("narrative")), (15, 2, "Bram", ["Forge fires.", "Sparks rise."]))
        retired = {**state_to_dict(self.new_state()), "threads": [{"id": "old"}], "turns_since_new_location": 9}
        self.assertNotIn("threads", state_to_dict(state_from_dict(retired)))

    def test_provider_key_updates_env_privately_and_rebuilds_the_active_client(self):
        with tempfile.TemporaryDirectory() as folder:
            env_path = Path(folder) / ".env"
            try:
                with mock.patch.object(config, "ENV_PATH", env_path), mock.patch.dict(os.environ, {"GAME_DATA_DIR": folder}, clear=True):
                    config.write_env({"OPENAI_API_KEY": "fallback-key", "UI_THEME": "dark"})
                    config.reload()
                    self.assertEqual(config.API_KEY, "fallback-key")
                    config.write_env({"LLM_API_KEY": "your-api-key-here"})
                    config.reload()
                    self.assertEqual(config.API_KEY, "fallback-key")
                    config.write_env({"LLM_API_KEY": "fake # 'quoted' key"})
                    config.reload()
                    self.assertEqual((config.API_KEY, dotenv_values(env_path)["UI_THEME"]), ("fake # 'quoted' key", "dark"))
                    if os.name != "nt":
                        self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
                    self.new_session(self.new_state(), name="KeyTest")
                    first_client, second_client = Provider(), Provider([reply("After switch.")])
                    made = iter([first_client, second_client])
                    player = Player([{"do": "load", "slot": "keytest"},
                                     {"do": "key", "provider": "gemini", "key": "new-secret"}, "I look around."])
                    with mock.patch.object(config, "make_client", side_effect=lambda: next(made)), \
                            mock.patch.object(config, "needs_setup", return_value=False), \
                            mock.patch.object(narrator, "rules", return_value="RULES"):
                        driver.run(player.window)
                    self.assertEqual((config.API_KEY, len(second_client.prompts), player.seen("narrative")[-1]),
                                     ("new-secret", 1, "After switch."))
            finally:
                config.reload()

    def test_stale_window_answers_closing_stray_prints_and_closed_pipe(self):
        sent, win = [], None
        win = window.Window(lambda line: sent.append(json.loads(line)))

        def ask_async():
            out, before = [], len(sent)
            thread = threading.Thread(target=lambda: out.append(win.ask("input")))
            thread.start()
            while len(sent) == before or sent[-1]["t"] != "ask":
                time.sleep(0.005)
            return thread, out, sent[-1]["id"]

        t1, a1, id1 = ask_async()
        win.receive({"t": "answer", "id": id1, "value": "first"})
        t1.join(2)
        t2, a2, id2 = ask_async()
        win.receive({"t": "answer", "id": id1, "value": "stale"})
        self.assertEqual((a1, a2), (["first"], []))
        win.receive({"t": "answer", "id": id2, "value": "fresh"})
        t2.join(2)
        control = win.begin_call()
        t3, a3, _ = ask_async()
        win.receive({"t": "quit"})
        t3.join(2)
        self.assertEqual((a2, a3, win.running, control.cancelled.is_set()), (["fresh"], [None], False, True))

        code = ("import sys\nfrom game import driver, window\n"
                "driver.run = lambda w: (print('stray'), w.ask('input'))\nsys.exit(window.main())")
        proc = subprocess.Popen([sys.executable, "-c", code], text=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=Path(__file__).resolve().parent.parent)
        first = proc.stdout.readline()
        rest, errors = proc.communicate(timeout=20)
        self.assertEqual((proc.returncode, [json.loads(line)["t"] for line in [first] + rest.splitlines()]), (0, ["ask"]))
        self.assertIn("stray", errors)


class PromptStructureTests(GameTest):
    def test_prompts_hold_sections_in_order_and_mark_the_last_past_turn_for_caching(self):
        state = self.new_state(location="Tessel Quay", coin=20)
        state.player.setting = state.player.tone = state.player.notes = ""
        state.trinkets.append(TrinketData("Harbor Letter", text="Meet at midnight."))
        session = self.new_session(state, name="Prompt")
        self.turn(session, "Rain falls.", "[opening scene]", **OPENING, location_summary="Wet planks.",
                  rumor_heard={"id": "r1", "text": "The bell is cracked.", "source": "Orla"},
                  memory={"new_entities": [{"temporary_id": "new:quay", "kind": "location", "name": "Tessel Quay"}],
                          "facts": [{"subject_ref": "new:quay", "text": "The beacon is dark.",
                                     "due_day": 1, "due_time": "12:00"}],
                          "hooks": [{"action": "open", "title": "Dark beacon", "summary": "Nine nights out."}]})
        self.turn(session, "At the pier.", "Go north.", location="North Pier", direction_travelled="north")
        self.turn(session, "Back at the quay.", "Go south.", location="Tessel Quay", direction_travelled="south")
        base = session.context("I read the Harbor Letter and ask Orla.")
        context = game_session.CampaignContext(
            earlier="- 1 | Rain falls.", turns=base.turns, identities=base.identities, deadlines=base.deadlines,
            threads=base.threads, place=base.place, recalled="Related fact.", pacing=base.pacing)
        with mock.patch.object(config, "BASE_URL", None):
            messages = narrator.build_messages("RULES", session.state, "I read the Harbor Letter and ask Orla.",
                                               "", context, allow_look_up=True)
        self.assertEqual((messages[0]["role"], messages[0]["content"].count("CAMPAIGN PREFERENCES")), ("system", 1))
        prefs = json.loads(messages[0]["content"].split("CAMPAIGN PREFERENCES\n", 1)[1])
        self.assertEqual(prefs, {"setting": DEFAULT_SETTING, "tone": DEFAULT_TONE, "additional_notes": ""})
        cached = messages[-2]["content"]
        self.assertEqual((isinstance(cached, list), cached[0]["prompt_cache_breakpoint"], "[Turn 3]" in cached[0]["text"],
                          all(isinstance(m["content"], str) for m in messages[1:-2])),
                         (True, {"mode": "explicit"}, True, True))
        order = ["ENGINE STATE:", "STABLE MEMORY IDS", "DEADLINES:", "WRITTEN DOCUMENT", "CONNECTIONS FROM HERE",
                 "PEOPLE HERE", "NPC CARD", "RUMORS THE PLAYER HAS HEARD", "RECENT UNFINISHED THREADS",
                 "WHERE THEY ARE", "RETRIEVED MEMORY:", "REGION:", "MEMORY RULE:", "PLAYER INPUT:"]
        positions = [messages[-1]["content"].index(section) for section in order]
        self.assertEqual(positions, sorted(positions))
        with mock.patch.object(config, "BASE_URL", "https://other.invalid/v1"):
            other = narrator.build_messages("RULES", session.state, "Look.", "", context, allow_look_up=False)
        self.assertTrue(isinstance(other[-2]["content"], str) and "Everything on record is above." in other[-1]["content"])
        client = mock.Mock()
        client.chat.completions.parse.return_value = SimpleNamespace(
            usage=None, choices=[SimpleNamespace(message=SimpleNamespace(parsed=LLMResponse(
                mode="request_memory", context_request=MemoryRequest(queries=["beacon"]))))])
        with self.assertRaises(RuntimeError):
            narrator.narrate(client, "RULES", session.state, "Look.", context=context, allow_look_up=False)


class CampaignSafetyTests(GameTest):
    def test_a_save_from_an_older_version_still_opens(self):
        self.turn(self.new_session(), "Rain.")
        path = saves.slot_path("Maren")
        db = sqlite3.connect(path)
        db.execute("ALTER TABLE turns DROP COLUMN recap")
        db.commit()
        db.close()
        self.assertEqual([turn.narrative for turn in CampaignStore(path).turns()], ["Rain."])

    def test_trouble_planning_offscreen_events_never_costs_a_turn(self):
        session = self.new_session(self.new_state(session_turn=9))
        with mock.patch.object(config, "WORLD_REVIEWS", True), mock.patch("traceback.print_exc"), \
                mock.patch("game.world.plan_review", side_effect=RuntimeError("locked")):
            self.turn(session, "Rain.")
        self.turn(session, "More rain.")
        self.assertEqual((self.saved().session_turn, len(session.store.turns())), (11, 2))

    def test_a_crash_in_the_middle_of_a_turn_saves_none_of_it(self):
        player = Player([NEW, "I buy a rope."], [reply("Rain.", **OPENING), reply("Here you are.", coin_delta=-5)])
        with mock.patch.object(driver.Game, "keep_turn", side_effect=KeyError("bug")), self.assertRaises(KeyError):
            player.play()
        self.assertEqual((self.saved().session_turn, self.saved().coin), (1, 20))

    def test_an_answer_in_the_wrong_form_is_asked_for_again(self):
        lookup = LLMResponse.model_validate({"mode": "request_memory", "context_request": {"queries": ["bear"]}})
        player = Player([NEW, "I wait."], [reply("Rain.", **OPENING), lookup, reply("Gulls.")])
        with mock.patch.object(driver.calls, "retry_delay", return_value=0):
            player.play()
        self.assertEqual(player.seen("narrative")[-1], "Gulls.")
