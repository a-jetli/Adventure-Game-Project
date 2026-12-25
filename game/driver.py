import random
import time
from collections import Counter
from dataclasses import replace

from game import calls, config, narrator, saves
from game.encounters import GEAR
from game.engine import EngineState, PlayerCharacter, YEAR_DAYS, state_from_dict, state_to_dict
from game.fights import FightInterrupted, play_fight
from game.memory import CampaignStore
from game.schema import LLMResponse, MemoryProposals
from game.session import GameSession
from game.view import snapshot

ATTEMPTS = 2
LONGEST_RETRY_WAIT = 10
INJURY_HP = 0.2
STARTING_COIN = 10
FAILED = "Your input is kept; edit or send it again."
AFTERMATHS = {
    "victory": "The fight is over. You came out on top. Narrate the aftermath and any spoils. If anyone broke or "
               "surrendered, say where that left them.",
    "fled": "You broke off the fight and got clear. Narrate the aftermath and what the combat log shows changed. Do "
            "not invent an additional injury or lost possession merely because you fled.",
    "routed": "Their nerve went and the fight ended without you killing anyone. Narrate the aftermath: who ran, and "
              "who is still here with their hands open. If one of them would come back for this, open a hook. "
              "Leave what happens to them in the player's hands. Do not decide it for them.",
    "yielded": "You gave up the fight and they let you live. Narrate what the winners do now. Leave the player's "
               "response to the player.",
    "defeat": "You were defeated. Narrate the aftermath.",
}
OUTCOMES = {"victory": "You won the fight.", "fled": "You ran from the fight.", "routed": "You broke their nerve and won.",
            "yielded": "You gave up the fight.", "defeat": "You lost the fight."}
BEATING = (" It was a beating, not a killing: nobody died, anyone down is out cold, and a loss means knocked down, "
           "not left for dead.")
INJURED = " The fight left them injured: name the injury in `condition`."


def what_changed(before: dict, state: EngineState, fought: bool) -> str:
    had, has = (Counter(item["name"] for group in GEAR for item in bag[group]) for bag in (before, state_to_dict(state)))

    def names(items) -> str:
        return ", ".join(name + (f" ({number})" if number > 1 else "") for name, number in items.items())

    def moved(label: str, change: int) -> str:
        return f"{label} {'up' if change > 0 else 'down'} {abs(change)}" if change else ""
    settled = {rumor["id"] for rumor in before["rumors"] if rumor["status"] != "open"}
    parts = [f"Gained {names(has - had)}" if has - had else "", f"Lost {names(had - has)}" if had - has else "",
             moved("Money", (state.coin or 0) - (before["coin"] or 0)),
             "" if fought else moved("Health", state.hp - before["hp"]),
             moved("Maximum health", max(0, state.max_hp - before["max_hp"])),
             *(f"Proved {rumor.status}: {rumor.text.rstrip('.')}" for rumor in state.rumors
               if rumor.status != "open" and rumor.id not in settled)]
    return " ".join(f"{part}." for part in parts if part)


def run(window) -> None:
    rules = narrator.rules()
    while window.running:
        choice = window.ask("title", saves=saves.list_saves(), needs_key=config.needs_setup(),
                            providers={key: preset["label"] for key, preset in config.PROVIDER_PRESETS.items()})
        action = (choice or {}).get("do")
        if action == "quit":
            window.close()
        elif action == "delete":
            saves.delete_save(choice["slot"])
        elif action == "key":
            save_provider(window, choice["provider"], choice["key"])
        elif action == "load":
            open_campaign(window, rules, choice["slot"])
        elif action == "new":
            start_campaign(window, rules, choice["character"])


def save_provider(window, provider: str, key: str) -> None:
    preset = config.PROVIDER_PRESETS[provider]
    config.write_env({"LLM_API_KEY": key.strip() or "none", "LLM_BASE_URL": preset["LLM_BASE_URL"],
                      "MODEL_NARRATIVE": preset["MODEL"], "MODEL_SUMMARY": preset["MODEL"],
                      "LLM_REASONING_EFFORT": preset["LLM_REASONING_EFFORT"]})
    config.reload()
    window.send("toast", text=f"Saved. {preset['label']} will tell the story, using {config.MODEL_NARRATIVE}.")


def open_campaign(window, rules: str, slot: str) -> None:
    store = CampaignStore(saves.slot_path(slot))
    game = Game(window, rules, slot, state_from_dict(store.load_state()), store)
    game.show_recent_turns()
    game.play()


def start_campaign(window, rules: str, character: dict) -> None:
    fields = {key: (character.get(key) or "").strip() for key in ("name", "background", "setting", "tone", "notes")}
    state = EngineState(PlayerCharacter(**{**fields, "name": fields["name"] or "Wanderer"}))
    state.season_offset, state.world_seed = random.randrange(YEAR_DAYS), random.randrange(1, 2 ** 31)
    slot = saves.unused_slot(state.player.name)
    game = Game(window, rules, slot, state, CampaignStore(saves.slot_path(slot)))
    if game.write_opening():
        game.play()
    else:
        game.session.close()
        saves.delete_save(slot)


class Game:
    def __init__(self, window, rules: str, slot: str, state: EngineState, store: CampaignStore):
        self.window, self.rules, self.slot, self.state, self.store = window, rules, slot, state, store
        self.client = config.make_client()
        self.session = GameSession(state, store, self.client)
        self.window.library = self.read

    def read(self, what: str, request: dict) -> dict | None:
        if what == "saves":
            return {"saves": saves.list_saves()}
        if what == "history":
            return {"turns": [{"turn": turn.turn_number, "recap": turn.recap, "input": turn.player_input,
                               "text": "\n\n".join(filter(None, (turn.narrative, turn.aftermath)))}
                              for turn in self.store.turns()]}
        return None

    def refresh(self) -> None:
        self.window.send("world", **snapshot(self.state, self.store))

    def show_recent_turns(self) -> None:
        self.window.send("clear", resumed=True)
        self.refresh()
        turns = self.store.turns(limit=3)
        for turn in turns:
            if turn.turn_number > 1:
                self.window.say("player", turn.player_input, turn=turn.turn_number)
            self.window.say("narrative", turn.narrative, instant=True)
            if turn.combat:
                self.window.say("combat", OUTCOMES[turn.combat["result"]])
            if turn.aftermath:
                self.window.say("narrative", turn.aftermath, instant=True)

    def play(self) -> None:
        try:
            while self.window.running:
                if self.state.fight:
                    fight = self.state.fight
                    self.window.say("player", fight["input"])
                    self.window.begin_turn()
                    self.window.say("narrative", fight["reply"]["narrative"], instant=True)
                    self.finish_fight()
                    continue
                move = self.window.ask("input")
                self.session.finish_review()
                if isinstance(move, str) and move.strip():
                    self.take_turn(move.strip())
                elif isinstance(move, dict) and self.do(**move):
                    break
            self.session.save()
        finally:
            self.session.close()
            self.window.library = lambda what, request: None

    def do(self, do: str, **details) -> bool:
        if do in ("menu", "load"):
            self.session.save()
            self.window.send("clear")
            if do == "load":
                self.session.close()
                self.slot = details["slot"]
                self.store = CampaignStore(saves.slot_path(self.slot))
                self.state = state_from_dict(self.store.load_state())
                self.session = GameSession(self.state, self.store, self.client)
                self.show_recent_turns()
            return do == "menu"
        if do == "quit":
            self.window.close()
        elif do == "key":
            save_provider(self.window, details["provider"], details["key"])
            self.client = self.session.client = config.make_client()
        elif do == "save":
            name = saves.unused_slot(details["name"].strip() or f"{self.state.player.name} turn {self.state.session_turn}")
            self.session.save()
            self.store.copy_to(saves.slot_path(name))
            self.window.send("toast", text=f"Saved a copy as “{name}”.")
        elif do == "equip":
            self.equip(details["item"])
        elif do == "use":
            self.use(details["item"])
        return False

    def equip(self, name: str) -> None:
        for items, slot in ((self.state.weapons, "equipped_weapon"), (self.state.armor, "equipped_armor")):
            item = next((item for item in items if item.name.casefold() == name.casefold()), None)
            if item:
                setattr(self.state, slot, item)
                self.session.save()
                self.refresh()
                self.window.send("toast", text=f"{item.name} is ready.")
                return
        self.window.send("toast", text=f"You carry no weapon or armor called {name}.")

    def use(self, name: str) -> None:
        state = self.state
        item = next((item for item in state.consumables if item.name.casefold() == name.casefold()), None)
        if item and item.effect.startswith("heal_") and state.hp >= state.max_hp:
            self.window.send("toast", text="You are already at full health.")
            return
        result = item and state.use_consumable(item)
        if result:
            state.consumables.remove(item)
            self.session.save()
            self.refresh()
            self.window.say("system", result)
        elif item or any(item.name.casefold() == name.casefold() for item in state.trinkets):
            self.take_turn(f"I use the {name}.", beat="using an item")
        else:
            self.window.send("toast", text=f"You carry nothing called {name}.")

    def call(self, player_input: str, *, context, beat: str = "", allow_look_up: bool = False,
             show: bool = True, deadline: float) -> LLMResponse | None:
        control = self.window.begin_call()
        try:
            for attempt in range(ATTEMPTS):
                try:
                    control.check()
                    return narrator.narrate(
                        self.client, self.rules, self.state, player_input, context=context, beat=beat,
                        allow_look_up=allow_look_up, on_text=self.window.stream if show else None, control=control,
                        deadline=deadline, timeout=max(1.0, min(config.REQUEST_TIMEOUT_SECONDS,
                                                                deadline - time.monotonic())))
                except Exception as error:
                    self.window.discard_stream()
                    delay = calls.retry_delay(error)
                    if (control.cancelled.is_set() or attempt + 1 == ATTEMPTS or not calls.retryable(error)
                            or delay > LONGEST_RETRY_WAIT or time.monotonic() + delay >= deadline):
                        self.window.say("system", "Stopped. Nothing from that reply was kept."
                                        if control.cancelled.is_set() else calls.failure_message(error))
                        return None
                    self.window.send("toast", text="Temporary connection trouble. Trying once more.")
                    control.cancelled.wait(delay)
        finally:
            self.window.end_call()

    def write_opening(self) -> bool:
        self.window.send("clear")
        while self.window.running:
            before = state_to_dict(self.state)
            reply = self.call(narrator.OPENING, context=self.session.context(), beat="the opening", show=False,
                              deadline=time.monotonic() + config.TURN_WAIT_SECONDS)
            if reply:
                try:
                    self.state.apply_state_changes(reply.state_changes)
                    if self.state.coin is None:
                        self.state.coin = STARTING_COIN
                    self.session.record_turn(player_input="[opening scene]", response=reply, state_before=before)
                except Exception:
                    self.restore(before)
                    self.window.say("system", "The opening could not be saved.")
                else:
                    self.refresh()
                    self.window.say("narrative", reply.narrative, arrival=True)
                    return True
            if self.window.ask("retry") != "again":
                return False
        return False

    def restore(self, before: dict) -> None:
        vars(self.state).update(vars(state_from_dict(before)))

    def abandon_turn(self, before: dict, player_input: str, reason: str = "") -> None:
        self.restore(before)
        if self.state.fight != self.store.load_state()["fight"]:
            self.session.save()
        self.window.end_turn(False)
        self.refresh()
        if reason:
            self.window.say("system", reason)
        self.window.send("restore", text=player_input)

    def take_turn(self, player_input: str, beat: str = "") -> None:
        window, state = self.window, self.state
        window.say("player", player_input, turn=state.session_turn + 1)
        window.begin_turn()
        before, deadline = state_to_dict(state), time.monotonic() + config.TURN_WAIT_SECONDS
        context = self.session.context(player_input)
        reply = self.call(player_input, context=context, beat=beat, allow_look_up=bool(context.earlier), deadline=deadline)
        if reply and reply.mode == "request_memory":
            context = self.session.context(player_input, self.session.look_up(reply.context_request))
            reply = self.call(player_input, context=context, beat=beat, deadline=deadline)
        coin = state.coin or 0
        if reply and coin + reply.state_changes.coin_delta < 0:
            window.discard_stream()
            context = replace(context, correction=narrator.TOO_COSTLY.format(coin=coin))
            reply = self.call(player_input, context=context, beat=beat, deadline=deadline)
        if reply is None:
            self.abandon_turn(before, player_input)
            return
        looks = narrator.looks_due(state, player_input)
        try:
            self.land(reply)
        except ValueError:
            self.abandon_turn(before, player_input, f"You cannot afford that. {FAILED}")
            return
        for person in looks:
            person.shown_description = person.description
        changes = reply.state_changes
        if changes.combat_triggered and changes.encounters:
            state.fight = {"input": player_input, "reply": reply.model_dump(mode="json"), "state_before": before,
                           "stakes": changes.combat_stakes}
            self.session.save()
            self.finish_fight(context)
        else:
            self.keep_turn(player_input, reply, before)

    def land(self, reply: LLMResponse, counts_as_turn: bool = True) -> None:
        state, window = self.state, self.window
        conditions, skills = [item.name for item in state.conditions], len(state.advancements)
        capabilities = {item.name: item.level for item in state.capabilities}
        places, quests = len(state.visited_locations), len(state.quests)
        state.apply_state_changes(reply.state_changes, counts_as_turn)
        self.refresh()
        window.tell(reply.narrative, arrival=len(state.visited_locations) > places)
        for quest in state.quests[quests:]:
            window.say("notice", quest.title, label="New quest")
        updated = reply.state_changes.quest_updated
        quest = updated and updated.status in ("completed", "failed") and next(
            (quest for quest in state.quests if quest.id == updated.id), None)
        if quest:
            window.say("notice", quest.title, label=f"Quest {quest.status}")
        for name in conditions:
            if not state.find_condition(name):
                window.say("notice", name, label="No longer")
        for item in state.conditions:
            if item.name not in conditions:
                window.say("notice", item.name, label="New condition")
        for item in state.advancements[skills:]:
            window.say("notice", item.name, label={"mark": "It left a mark"}.get(item.kind, "Earned"))
        for item in state.capabilities:
            if item.level > capabilities.get(item.name, 0):
                window.say("notice", item.name, label="Learned" if item.level == 1 else f"Now level {item.level}")

    def keep_turn(self, player_input: str, reply: LLMResponse, before: dict, **fight) -> None:
        try:
            self.session.record_turn(player_input=player_input, response=reply, state_before=before, **fight)
        except Exception:
            self.abandon_turn(before, player_input, "The turn could not be saved, so it was undone.")
        else:
            self.window.end_turn(True)
            self.refresh()
            if changed := what_changed(before, self.state, bool(fight)):
                self.window.say("system", changed)

    def finish_fight(self, context=None) -> None:
        state, fight = self.state, self.state.fight
        reply = LLMResponse.model_validate(fight["reply"])

        def judge(action, enemies, allies):
            return narrator.judge_action(self.client, state, action, enemies, allies, reply.narrative)

        if not fight.get("result"):
            try:
                fight["result"] = play_fight(self.window, state, reply.state_changes, fight, judge,
                                             self.session.save)
            except FightInterrupted:
                self.restore(self.store.load_state())
                return
            fight["injured"] = fight["result"]["result"] == "defeat" or state.hp <= INJURY_HP * state.max_hp
            self.session.save()
        result = fight["result"]
        context = (context or self.session.context(fight["input"])).with_turn(
            f"[Current turn]\n{reply.narrative}\nCombat: {', '.join(result['log'])}")
        aftermath = self.narrate_aftermath(result["result"], fight, context)
        if not self.window.running:
            self.restore(self.store.load_state())
            return
        state.fight = None
        if changed := what_changed(fight["state_before"], state, fought=True):
            result["log"].append(f"Afterwards: {changed}")
        memory = reply.memory_proposals
        if aftermath:
            memory = MemoryProposals(**{name: getattr(memory, name) + getattr(aftermath.memory_proposals, name)
                                        for name in MemoryProposals.model_fields})
        reply.recap += " " + (aftermath and aftermath.recap or OUTCOMES[result["result"]])
        self.keep_turn(fight["input"], reply, fight["state_before"], combat=result,
                       aftermath=aftermath.narrative if aftermath else "", proposed=memory)

    def narrate_aftermath(self, result: str, fight: dict, context) -> LLMResponse | None:
        state, stakes, injured = self.state, fight["stakes"], fight["injured"]
        if result == "defeat":
            state.hp = max(1, state.max_hp // 5)
            if stakes == "lethal":
                state.request_advancement("wound")
            self.refresh()
        prompt = f"[{AFTERMATHS[result]}{BEATING if stakes == 'beating' else ''}{INJURED if injured else ''}]"
        reply = self.call(prompt, context=context, beat="losing a fight" if result == "defeat" else "after a fight",
                          deadline=time.monotonic() + config.TURN_WAIT_SECONDS)
        injury = None
        if reply:
            before, changes = state_to_dict(state), reply.state_changes
            if injured:
                injury, changes.condition = changes.condition, None
            try:
                self.land(reply, counts_as_turn=False)
            except ValueError:
                self.restore(before)
                self.window.discard_stream()
                self.window.say("system", "The narrator spent money you do not have, so that part was left out.")
                reply = None
        elif result == "defeat":
            self.window.say("combat", "Beaten down, you somehow get back up." if stakes == "beating"
                            else "Beaten down and bleeding, you somehow cling to life.")
        if injured:
            hurt = state.injure(stakes, injury.name if injury else "", injury.description if injury else "")
            if hurt:
                self.window.say("notice", hurt.name, label="New condition")
            self.refresh()
        return reply
