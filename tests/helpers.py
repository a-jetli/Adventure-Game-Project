import json
import os
import random
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("LLM_API_KEY", "test")

from game import config, driver, fights, saves, window
from game.engine import EngineState, PlayerCharacter, state_from_dict
from game.memory import CampaignStore
from game.schema import ActionAdjudication, LLMResponse, StateChanges
from game.session import GameSession


def reply(text="Nothing much happens.", recap="", memory=None, **changes) -> LLMResponse:
    return LLMResponse.model_validate({"mode": "narrate", "narrative": text, "recap": recap or text[:80],
                                       "state_changes": changes, "memory_proposals": memory or {}})


def changes(**fields) -> StateChanges:
    return StateChanges.model_validate(fields)


def verdict(**fields) -> ActionAdjudication:
    return ActionAdjudication.model_validate({"verdict": "works", "intensity": "moderate", "narration": "It works.", **fields})


class Provider:
    def __init__(self, replies=(), verdicts=(), reviews=()):
        self.replies, self.verdicts, self.reviews = list(replies), list(verdicts), list(reviews)
        self.prompts, self.requests = [], []
        self.api_key = "test"
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self.parse, stream=self.stream))

    def _next(self, request):
        self.requests.append(request)
        prompt = "\n\n".join(message["content"] if isinstance(message["content"], str) else message["content"][0]["text"]
                             for message in request["messages"])
        self.prompts.append(prompt)
        form = request["response_format"]
        queue = (self.verdicts if form is ActionAdjudication else self.replies if form is LLMResponse else self.reviews)
        answer = queue.pop(0) if queue else verdict() if form is ActionAdjudication else reply()
        answer = answer(prompt) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(
            parsed=answer.model_copy(deep=True)))])

    def parse(self, **request):
        return self._next(request)

    def stream(self, **request):
        done = self._next(request)
        parsed = done.choices[0].message.parsed

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def __iter__(self):
                for end in range(20, len(parsed.narrative) + 20, 20):
                    yield SimpleNamespace(type="content.delta",
                                          parsed={"mode": parsed.mode, "narrative": parsed.narrative[:end]})

            def get_final_completion(self):
                return done

            def close(self):
                pass
        return Stream()


class Player:
    def __init__(self, moves=(), replies=(), verdicts=(), reviews=(), fight=None):
        self.moves, self.provider = list(moves), Provider(replies, verdicts, reviews)
        self.fight = fight or (lambda question: {"do": "attack", "target": question["targets"][0]})
        self.screen, self.events, self.asked = {}, [], []
        self.window = window.Window(self._receive)

    def _receive(self, line: str) -> None:
        event = json.loads(line)
        self.events.append(event)
        kind = event["t"]
        if kind == "block":
            self.screen[event["id"]] = event
        elif kind == "stream":
            shown = self.screen.setdefault(event["id"], {"kind": "narrative", "text": ""})
            shown["text"] = event.get("text") or shown["text"] + event.get("add", "")
        elif kind == "remove":
            for number in event["ids"]:
                self.screen.pop(number, None)
        elif kind == "clear":
            self.screen.clear()
        elif kind == "drain":
            self.window.receive({"t": "drained", "id": event["id"]})
        elif kind == "ask":
            self.asked.append(event)
            threading.Thread(target=self._answer, args=(event,), daemon=True).start()

    def _answer(self, question: dict) -> None:
        if question["kind"] == "fight":
            value = self.fight(question)
        elif self.moves:
            move = self.moves.pop(0)
            value = move(question) if callable(move) else move
        else:
            value = {"do": "quit"}
        if value is CLOSE:
            self.window.receive({"t": "quit"})
        else:
            self.window.receive({"t": "answer", "id": question["id"], "value": value})

    def play(self) -> "Player":
        with mock.patch.object(config, "make_client", return_value=self.provider), \
             mock.patch.object(config, "needs_setup", return_value=False), mock.patch.object(fights.time, "sleep"):
            driver.run(self.window)
        return self

    @property
    def world(self) -> dict:
        return next(event for event in reversed(self.events) if event["t"] == "world")

    def seen(self, kind=None) -> list[str]:
        return [event["text"] for event in self.screen.values() if kind in (None, event["kind"])]


CLOSE = object()
NEW = {"do": "new", "character": {"name": "Maren", "background": "a ferry pilot", "setting": "", "tone": "dry",
                                  "notes": ""}}
OPENING = dict(location="Tessel Quay", location_type="harbor", region="The Tessel Shore", coin_delta=20,
               npcs=[{"id": "orla", "name": "Orla Venn", "role": "harbormaster"}])


class GameTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in (mock.patch.dict(os.environ, {"GAME_DATA_DIR": folder.name}),
                      mock.patch.object(config, "WORLD_REVIEWS", False)):
            patch.start()
            self.addCleanup(patch.stop)
        random.seed(7)

    def new_state(self, **fields) -> EngineState:
        return EngineState(PlayerCharacter("Maren", "a ferry pilot", "dry"), **{"location": "Tessel Quay", **fields})

    def new_session(self, state=None, name="Maren") -> GameSession:
        session = GameSession(state or self.new_state(), CampaignStore(saves.slot_path(name)), Provider())
        self.addCleanup(session.close)
        session.save()
        return session

    def turn(self, session: GameSession, text="Time passes.", typed="I wait.", memory=None, **fields) -> None:
        from game.engine import state_to_dict
        before, answer = state_to_dict(session.state), reply(text, memory=memory, **fields)
        session.state.apply_state_changes(answer.state_changes)
        session.record_turn(player_input=typed, response=answer, state_before=before)

    def saved(self, name="Maren") -> EngineState:
        return state_from_dict(CampaignStore(saves.slot_path(name)).load_state())

    def id_of(self, session: GameSession, name: str) -> str:
        return session.store.alias_resolver()(name)

    def rows(self, session: GameSession, query: str, *values) -> list[dict]:
        with session.store.connect() as db:
            return [dict(row) for row in db.execute(query, values)]

    def prompt(self, session: GameSession, typed="I look around.") -> str:
        from game import narrator
        messages = narrator.build_messages("RULES", session.state, typed, "", session.context(typed), False)
        return "\n\n".join(message["content"] if isinstance(message["content"], str) else message["content"][0]["text"]
                           for message in messages)
