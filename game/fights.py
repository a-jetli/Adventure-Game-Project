import time

from game.combat import run_combat
from game.engine import EngineState
from game.view import effect_label


class FightInterrupted(Exception):
    pass


def title_of(encounters) -> str:
    total = sum(group.count for group in encounters)
    return encounters[0].name if total == 1 else f"{total} against you"


class FightScreen:
    def __init__(self, window, fight: dict, judge, save):
        self.window, self.fight, self.save = window, fight, save
        self.judge = judge
        self.lines = [*fight.get("lines", ())]
        self.last_target = fight.get("last_target")

    def ask(self, kind: str, **fields):
        answer = self.window.ask(kind, **fields)
        if not self.window.running:
            raise FightInterrupted
        return answer

    def log(self, message: str, pause: bool = False) -> None:
        self.lines.append(message)
        self.window.say("combat", message)
        if pause:
            self.window.wait_for_text()

    def adjudicate(self, action: str, enemies, allies):
        shown = self.window.say("acted", action)
        judged = self.judge(action, enemies, allies)
        if judged:
            self.lines.append(["acted", action])
        else:
            self.window.send("remove", ids=[shown])
            self.window.send("toast", text="The narrator could not answer. You have not lost your turn.")
            self.window.send("restore", text=action)
        return judged

    def checkpoint(self, progress: dict) -> None:
        self.fight.update(progress, lines=[*self.lines])
        self.save()

    def after_player(self) -> None:
        self.window.wait_for_text()
        time.sleep(0.4)

    def update(self, state: EngineState, enemies, allies) -> None:
        self.window.send("fight", enemies=[
            {"id": foe.id, "name": foe.name, "hp": foe.hp, "max_hp": foe.max_hp, "intent": foe.intent,
             "status": foe.status, "traits": foe.traits, "effects": [effect.name for effect in foe.effects]}
            for foe in enemies], hp=state.hp, max_hp=state.max_hp,
            weapon=state.equipped_weapon.name,
            armor=state.equipped_armor.name, effects=state.effects_text(),
            allies=[{"name": ally.name, "grit": ally.grit} for ally in allies])

    def choose(self, state: EngineState, alive, odds: int) -> tuple[str, object]:
        items = [{"index": index, "name": item.name, "detail": effect_label(item.effect)}
                 for index, item in enumerate(state.consumables) if effect_label(item.effect)]
        answer = self.ask("fight", odds=odds, targets=[foe.id for foe in alive], items=items,
                          last_target=self.last_target) or {}
        do = answer.get("do")
        if do == "attack":
            target = next((foe for foe in alive if foe.id == answer.get("target")), alive[0])
            self.last_target = target.id
            return do, target
        if do == "act" and (text := (answer.get("text") or "").strip()):
            return do, text
        if do == "item" and any(item["index"] == answer.get("item") for item in items):
            return do, state.consumables[answer["item"]]
        return (do, None) if do in ("brace", "flee") else self.choose(state, alive, odds)


def play_fight(window, state: EngineState, changes, fight: dict, judge, save) -> dict:
    screen, resumed = FightScreen(window, fight, judge, save), "round" in fight
    encounters = changes.encounters
    allies = [state.npcs[name].label for name in dict.fromkeys(changes.allies)
              if name in state.npcs and state.npcs[name].location == state.location]
    window.send("fight_open", title=title_of(encounters), stakes=fight["stakes"], resumed=resumed)
    for line in screen.lines:
        window.say(*(line if isinstance(line, list) else ("combat", line)))
    try:
        return run_combat(state, encounters, screen, fight["stakes"], fight if resumed else None, allies)
    finally:
        state.effects.clear()
        window.send("fight_close")
