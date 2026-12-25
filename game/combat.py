import random
from dataclasses import asdict, dataclass, field

from game.engine import EngineState, StatusEffect, effect_total, tick_effects

MAX_ENEMIES = 6
DIFFICULTIES = ["trivial", "easy", "medium", "hard", "deadly"]
ENEMY_STATS = {
    "trivial": (6, 0.55, (2, 5)),
    "easy": (12, 0.65, (5, 9)),
    "medium": (20, 0.70, (11, 17)),
    "hard": (28, 0.75, (18, 27)),
    "deadly": (42, 0.85, (34, 46)),
}
WEAPON_DAMAGE = {"improvised": (5, 9), "basic": (7, 11), "fine": (9, 13), "superior": (11, 16)}
ARMOR_STOPS = {"none": 0.0, "light": 0.15, "medium": 0.25, "heavy": 0.35}
PLAYER_HIT = 0.85
QUICK_DODGE = 0.15
ARMORED_TAKES = 0.7
WIND_UP = 1.8
BRACED = 0.5
GUARDED = 0.5
GROUP_HP = 0.7
TOUGH_HP = 1.4
BRUTAL_DAMAGE, BRUTAL_MISS = 1.3, 0.1
BREAK_HP = {"lethal": 0.3, "beating": 0.5}
BREAK_ODDS = {"trivial": 15, "easy": 8, "medium": 4, "hard": 2, "deadly": 1}
SURRENDER_HP = 0.15
FLEE_ODDS = {"trivial": 90, "easy": 80, "medium": 65, "hard": 50, "deadly": 35}
INTENTS = {"trivial": (80, 15, 5), "easy": (80, 15, 5), "medium": (70, 15, 15),
           "hard": (60, 15, 25), "deadly": (55, 15, 30)}
INTENSITY = {"minor": (0.5, 1), "moderate": (1.0, 2), "major": (1.5, 3)}
VERDICTS = {"works": 1.0, "partial": 0.5, "backfires": 1.0}
DAMAGE_PER_LEVEL = 2
TALKED_DOWN_HP = 0.5
ALLY_GRIT = 3
ALLY_HIT = 0.6
ALLY_DAMAGE = (3, 7)
DRAWN_TO_ALLY = 0.25

PLAYER_HITS = {
    "glancing": ["You catch {name} a glancing hit", "You graze {name}", "You clip {name}"],
    "solid": ["You land a solid hit on {name}", "You hit {name} square", "You drive {name} back a step"],
    "brutal": ["You hammer {name} with everything you have", "You hit {name} dead-on", "You crack {name} hard enough to stagger them"],
}
ENEMY_HITS = {
    "glancing": ["{name} grazes you", "{name} clips you", "{name} catches you a glancing hit"],
    "solid": ["{name} catches you square", "{name} drives a hit home", "{name} lands a hard one"],
    "brutal": ["{name} smashes into you", "{name} rocks you to the heels", "{name} hits you like a falling beam"],
}
PLAYER_MISSES = ["{name} slips aside and you come up short.", "You miss {name} clean.", "Your hit goes wide of {name}."]
ENEMY_MISSES = ["{name} comes at you and misses.", "You ride {name}'s hit and it glances off.", "{name} swings on you wide."]
KILLS = ["{name} drops and stays down.", "{name} folds and doesn't rise.", "{name} goes down hard."]
KNOCKOUTS = ["{name} goes down, out cold.", "{name} hits the floor and stays there, out cold.",
             "{name} folds, out of it."]
DROPPED = {
    "lethal": "The blow drops you. The ground comes up, and the noise of the fight goes far away.",
    "beating": "The blow puts you on the ground, and this time you stay there.",
}
PLAYER_DOWN = {"lethal": "player defeated", "beating": "player knocked down"}
BLED_OUT = {
    "lethal": "It's the wound that finishes it, not the blow. The ground comes up.",
    "beating": "Your legs go, and you stay down.",
}

WINDS_UP = [
    "{name} hauls back for something big.",
    "{name} plants their feet and winds up. This one will hurt.",
    "{name} draws back slow, loading up everything they have.",
]
GUARDS_UP = ["{name} sets up behind a guard.", "{name} covers up and waits you out."]
TAKEN_ON_GUARD = ["{name} takes it on a raised guard", "{name} turns most of it aside"]
BRACES = ["You set your feet and cover up.", "You tuck in and take the angle.", "You brace for it."]
SURRENDERS = [
    "{name} throws down and puts both hands up.",
    "{name} drops to their knees, done with it.",
    "{name} gives it up. Hands open, no fight left.",
]
FLEES = ["{name} breaks and runs.", "{name} turns and bolts.", "{name} has had enough and goes."]
ROUTS = [
    "Nothing left in front of you that wants to fight.",
    "The fight goes out of them all at once, and then they're gone.",
]
FIZZLES = ["Nothing answers.", "It doesn't take.", "Whatever you reached for, it isn't there."]
SPENT = ["You reach for it and find nothing left to spend.", "You've nothing left in you for that today."]
GETS_AWAY = [
    "You break off and put distance between you.",
    "You disengage and fall back before they can close.",
    "You turn and go, and they let you.",
]
CUT_OFF = [
    "You try to break away, but there's no opening yet.",
    "You move to run and they cut you off.",
    "They press in before you can turn. No way clear.",
]
ALLY_HITS = ["{ally} gets a hit in on {name}", "{ally} comes at {name} from the side", "{ally} drives {name} back"]
ALLY_HURT = ["{name} turns on {ally} and hurts them.", "{ally} takes a hit from {name}.", "{name} catches {ally} hard."]
ALLY_OUT = ["{ally} can't go on and falls back.", "{ally} drops out of it, hurt."]
WINS = [
    "The last of them goes down, and the noise drains out of the place.",
    "It's over. You're still standing, breathing hard.",
    "Quiet comes back. Nothing left moving but you.",
]


@dataclass
class Enemy:
    id: str
    name: str
    hp: int
    max_hp: int
    difficulty: str = "medium"
    traits: tuple = ()
    intent: str = "attack"
    status: str = ""
    effects: list = field(default_factory=list)

    @property
    def fighting(self) -> bool:
        return self.hp > 0 and not self.status


@dataclass
class Ally:
    name: str
    grit: int = ALLY_GRIT


def _line(pool, name: str = "", ally: str = "") -> str:
    return random.choice(pool).format(name=name, ally=ally)


def _hit_line(pools, name: str, damage: int, max_hp: int) -> str:
    share = damage / max_hp
    return _line(pools["glancing" if share < 0.12 else "solid" if share < 0.30 else "brutal"], name)


def flee_odds(alive: list[Enemy]) -> int:
    hardest = max(alive, key=lambda foe: DIFFICULTIES.index(foe.difficulty))
    return max(10, FLEE_ODDS[hardest.difficulty] - 5 * (len(alive) - 1))


def build_enemies(encounters) -> list[Enemy]:
    enemies = []
    for number, group in enumerate(encounters):
        health = (ENEMY_STATS[group.difficulty][0] * (TOUGH_HP if "tough" in group.traits else 1)
                  * (GROUP_HP if group.count > 1 else 1))
        for member in range(group.count)[:MAX_ENEMIES - len(enemies)]:
            hp = max(1, round(health * random.uniform(0.9, 1.1)))
            enemies.append(Enemy(f"e{number}-{member}", f"{group.name} {member + 1}" if group.count > 1 else group.name,
                                 hp, hp, group.difficulty, tuple(group.traits)))
    return enemies


def _restore_enemy(saved: dict) -> Enemy:
    return Enemy(**{**saved, "traits": tuple(saved["traits"]),
                    "effects": [StatusEffect(**effect) for effect in saved["effects"]]})


class Fight:
    def __init__(self, state: EngineState, screen, stakes: str, enemies: list[Enemy], round_number: int = 0, log=(),
                 allies=()):
        self.state, self.screen, self.stakes, self.enemies, self.allies = state, screen, stakes, enemies, [*allies]
        self.round, self.record, self.result = round_number, [*log], ""

    @property
    def alive(self) -> list[Enemy]:
        return [foe for foe in self.enemies if foe.fighting]

    @property
    def standing(self) -> list[Ally]:
        return [ally for ally in self.allies if ally.grit > 0]

    def run(self, resumed: bool) -> dict:
        while not self.result:
            if not resumed:
                self.telegraph()
            resumed = False
            self.screen.update(self.state, self.enemies, self.allies)
            braced = self.player_turn()
            self.screen.update(self.state, self.enemies, self.allies)
            if not self.result:
                self.screen.after_player()
                self.allies_turn()
                self.enemy_turn(braced)
            if not self.result:
                self.wounds_tell()
            if not self.result:
                self.nerve()
            if not self.result and not self.alive:
                self.win()
            self.screen.update(self.state, self.enemies, self.allies)
        return {"result": self.result, "log": self.record}

    def telegraph(self) -> None:
        self.round += 1
        for foe in self.alive:
            foe.intent = random.choices(("attack", "guard", "wind_up"), INTENTS[foe.difficulty])[0]
            if foe.intent != "attack":
                self.screen.log(_line(WINDS_UP if foe.intent == "wind_up" else GUARDS_UP, foe.name))
        self.screen.checkpoint({"enemies": [asdict(foe) for foe in self.enemies], "allies": [asdict(ally) for ally in self.allies],
                                "round": self.round,
                                "log": [*self.record], "last_target": self.screen.last_target})

    def player_turn(self) -> bool:
        if effect_total(self.state, "stun"):
            self.screen.log("You can't find your feet in time to do anything.")
            return False
        odds = flee_odds(self.alive)
        do, what = self.screen.choose(self.state, self.alive, odds)
        judged = None
        while do == "act" and not (judged := self.screen.adjudicate(what, self.alive, self.standing)):
            do, what = self.screen.choose(self.state, self.alive, odds)
        if do == "attack":
            self.attack(what)
        elif do == "act":
            self.act(judged)
        elif do == "item":
            self.state.consumables.remove(what)
            self.screen.log(self.state.use_consumable(what))
            self.record.append(f"used {what.name}")
        elif do == "flee" and random.randint(1, 100) <= odds:
            self.screen.log(_line(GETS_AWAY), pause=True)
            self.finish("fled", "player fled")
        elif do == "flee":
            self.screen.log(_line(CUT_OFF), pause=True)
        else:
            self.screen.log(_line(BRACES))
        return do == "brace"

    def attack(self, target: Enemy) -> None:
        state = self.state
        if random.random() >= PLAYER_HIT - (QUICK_DODGE if "quick" in target.traits else 0):
            self.screen.log(_line(PLAYER_MISSES, target.name))
            return
        guarded = target.intent == "guard"
        damage = (random.randint(*WEAPON_DAMAGE[state.equipped_weapon.grade]) + effect_total(state, "damage")
                  - effect_total(state, "weaken"))
        damage *= (ARMORED_TAKES if "armored" in target.traits else 1) * (GUARDED if guarded else 1)
        damage = max(1, round(damage))
        target.hp = max(0, target.hp - damage)
        note = f" {_line(TAKEN_ON_GUARD, target.name)}." if guarded else ""
        self.screen.log(f"{_hit_line(PLAYER_HITS, target.name, damage, target.max_hp)} for {damage} damage.{note}")
        self.check_down(target)

    def check_down(self, foe: Enemy) -> None:
        if foe.hp <= 0 and not foe.status:
            foe.status = "down"
            self.screen.log(_line(KNOCKOUTS if self.stakes == "beating" else KILLS, foe.name), pause=True)
            self.record.append(f"{foe.name} {'knocked out' if self.stakes == 'beating' else 'defeated'}")

    def act(self, judged) -> None:
        if judged.effect_kind == "yield":
            self.screen.log(judged.narration or "You give up the fight.", pause=True)
            self.finish("yielded", "player yielded")
        else:
            self.apply(judged)

    def apply(self, judged) -> None:
        state, level = self.state, 0
        if judged.capability_used:
            capability = state.find_capability(judged.capability_used)
            if capability is None:
                self.screen.log(_line(FIZZLES))
                self.record.append("attempted something they haven't learned")
                return
            if capability.drains and not state.spend_charge(capability.name):
                self.screen.log(_line(SPENT))
                self.record.append(f"{capability.name}: nothing left to spend")
                return
            level = capability.level
        self.screen.log(judged.narration or _line(FIZZLES), pause=True)
        if judged.verdict == "fizzles":
            self.record.append("a freeform action fizzled")
            return

        scale, rounds = INTENSITY[judged.intensity]
        average = sum(WEAPON_DAMAGE[state.equipped_weapon.grade]) / 2
        force = int((average * scale + DAMAGE_PER_LEVEL * level) * VERDICTS[judged.verdict])
        kind, label = judged.effect_kind, judged.effect_label.strip()
        lasting = StatusEffect(kind, max(1, force // 2), rounds, label) if kind in ("dot", "stun", "weaken") else None
        if judged.verdict == "backfires":
            state.hp = max(0, state.hp - force)
            if lasting:
                lasting.rounds_left += 1
                state.effects.append(lasting)
            self.record.append(f"a freeform action backfired for {force}")
            self.check_player()
            return

        target = next((foe for wanted in (judged.target_id, self.screen.last_target) for foe in self.alive
                       if foe.id == wanted), self.alive[0])
        target.hp = max(0, target.hp - force)
        self.record.append(f"{target.name} took {force} from a freeform action")
        if kind == "submit" and target.hp <= TALKED_DOWN_HP * target.max_hp:
            self.give_up(target)
        elif kind == "submit":
            target.effects.append(StatusEffect("weaken", 2, rounds, label or "shaken"))
            self.record.append(f"{target.name} was shaken but held")
        elif lasting:
            target.effects.append(lasting)
            self.record.append(f"{target.name}: {label or kind} ({rounds} rounds)")
        self.check_down(target)

    def give_up(self, foe: Enemy) -> None:
        foe.status = "surrendered"
        self.screen.log(_line(SURRENDERS, foe.name), pause=True)
        self.record.append(f"{foe.name} surrendered")

    def check_player(self, lines=DROPPED) -> None:
        if self.state.hp <= 0:
            self.screen.log(lines[self.stakes], pause=True)
            self.finish("defeat", PLAYER_DOWN[self.stakes])

    def allies_turn(self) -> None:
        for ally in self.standing:
            if self.alive and random.random() < ALLY_HIT:
                target = random.choice(self.alive)
                damage = random.randint(*ALLY_DAMAGE)
                target.hp = max(0, target.hp - damage)
                self.screen.log(f"{_line(ALLY_HITS, target.name, ally.name)} for {damage} damage.")
                self.check_down(target)

    def hurt_ally(self, ally: Ally, foe: Enemy) -> None:
        ally.grit -= 2 if foe.intent == "wind_up" else 1
        self.screen.log(_line(ALLY_HURT, foe.name, ally.name))
        if ally.grit <= 0:
            self.screen.log(_line(ALLY_OUT, ally=ally.name), pause=True)
            self.record.append(f"{ally.name} was hurt and fell back")

    def enemy_turn(self, braced: bool) -> None:
        for foe in self.alive:
            if foe.intent == "guard":
                continue
            if effect_total(foe, "stun"):
                self.screen.log(f"{foe.name} is in no shape to act.")
                continue
            _, hit, damage_range = ENEMY_STATS[foe.difficulty]
            brutal = "brutal" in foe.traits
            if random.random() >= hit - (BRUTAL_MISS if brutal else 0):
                self.screen.log(_line(ENEMY_MISSES, foe.name))
                continue
            if self.standing and random.random() < DRAWN_TO_ALLY * len(self.standing):
                self.hurt_ally(random.choice(self.standing), foe)
                continue
            damage = random.randint(*damage_range) * (BRUTAL_DAMAGE if brutal else 1)
            damage *= WIND_UP if foe.intent == "wind_up" else 1
            damage = (damage - effect_total(foe, "weaken")) * (1 - ARMOR_STOPS[self.state.equipped_armor.grade])
            damage = max(1, round((damage - effect_total(self.state, "armor")) * (BRACED if braced else 1)))
            self.state.hp = max(0, self.state.hp - damage)
            self.screen.log(f"{_hit_line(ENEMY_HITS, foe.name, damage, self.state.max_hp)} for {damage} damage."
                            f"{' (braced)' if braced else ''}")
            self.check_player()
            if self.result:
                return

    def wounds_tell(self) -> None:
        for foe in self.alive:
            if bleed := tick_effects(foe):
                self.screen.log(f"{foe.name} takes {bleed} from what's still on them.")
            self.check_down(foe)
        if bleed := tick_effects(self.state):
            self.screen.log(f"You take {bleed} from what's still on you.")
        self.check_player(BLED_OUT)

    def nerve(self) -> None:
        for foe in self.alive:
            if not self.breaks(foe):
                continue
            if foe.hp < SURRENDER_HP * foe.max_hp:
                self.give_up(foe)
            else:
                foe.status = "fled"
                self.screen.log(_line(FLEES, foe.name), pause=True)
                self.record.append(f"{foe.name} fled")

    def breaks(self, foe: Enemy) -> bool:
        out = sum(bool(other.status) for other in self.enemies) * 2
        if self.round < 2 or "fearless" in foe.traits or not (
                foe.hp < BREAK_HP[self.stakes] * foe.max_hp or out >= len(self.enemies)):
            return False
        chance = (BREAK_ODDS[foe.difficulty] * (3 if "skittish" in foe.traits else 1)
                  * (2 if self.stakes == "beating" else 1) + (10 if out > len(self.enemies) else 0))
        return random.randint(1, 100) <= chance

    def win(self) -> None:
        if any(foe.status == "down" for foe in self.enemies):
            self.screen.log(_line(WINS), pause=True)
            self.finish("victory", f"all enemies {'knocked out' if self.stakes == 'beating' else 'defeated'}")
        else:
            self.screen.log(_line(ROUTS), pause=True)
            self.finish("routed", "enemies routed")

    def finish(self, result: str, entry: str) -> None:
        self.result = result
        self.record.append(entry)


def run_combat(state: EngineState, encounters, screen, stakes: str = "lethal", saved: dict | None = None,
               allies=()) -> dict:
    if saved:
        fight = Fight(state, screen, stakes, [_restore_enemy(foe) for foe in saved["enemies"]],
                      saved["round"], saved["log"], [Ally(**ally) for ally in saved.get("allies", ())])
    else:
        fight = Fight(state, screen, stakes, build_enemies(encounters), allies=[Ally(name) for name in allies])
    return fight.run(resumed=bool(saved))
