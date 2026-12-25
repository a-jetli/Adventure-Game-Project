import random
from dataclasses import asdict, dataclass, field

from .engine import EngineState, StatusEffect
from .schema import ActionAdjudication, EnemyDescriptor


# A fight is capped at this many bodies. Nothing stops the narrator asking for a dozen
# thugs, and a dozen thugs is a wall of text and a slog, not a fight.
MAX_ENEMIES = 6

DIFFICULTIES = ["trivial", "easy", "medium", "hard", "deadly"]

# ── the numbers. The narrator names a threat level, up to two traits, and gear grades;
# every number below is Python's. Tuned and checked by tests/combat.py, which runs this
# table through run_combat: re-run it after any change here.
# Per level: HP, chance to hit, damage range per hit.
ENEMY_STATS = {
    "trivial": (6, 0.55, (2, 5)),
    "easy": (12, 0.65, (5, 9)),
    "medium": (20, 0.70, (11, 17)),
    "hard": (28, 0.75, (18, 27)),
    "deadly": (42, 0.85, (34, 46)),   # a normal player wins about 8%: run or be clever
}
WEAPON_DAMAGE = {"improvised": (5, 9), "basic": (7, 11), "fine": (9, 13), "superior": (11, 16)}
ARMOR_STOPS = {"none": 0.0, "light": 0.15, "medium": 0.25, "heavy": 0.35}  # share of each hit
PLAYER_HIT = 0.85
WIND_UP = 1.8        # a telegraphed heavy
BRACED = 0.5         # share of a hit that still lands when braced
GUARDED = 0.5        # share of the player's hit that lands on a guarding enemy
GROUP_HP = 0.7       # each member of a group of 2+ folds faster, so crowds stay short
# In a beating nobody dies, and a losing foe looks for the exit this much sooner.
BEATING_BREAK_HP = 0.5
BEATING_BREAK_ODDS = 2
# Typed actions scale from the weapon's average hit, so better gear makes stunts hit harder.
ADJ_SCALE = {"minor": 0.5, "moderate": 1.0, "major": 1.5}
ADJ_PER_LEVEL = 2    # a practised capability hits harder than a lucky stunt
ADJ_VERDICT_SCALE = {"works": 1.0, "partial": 0.5, "fizzles": 0.0, "backfires": 1.0}

# Chance to get away, from the hardest thing still standing. Fleeing a rat should be
# nearly free; fleeing something deadly should be a real gamble you might not take.
_FLEE_BASE = {"trivial": 90, "easy": 80, "medium": 65, "hard": 50, "deadly": 35}

# Chance PER ROUND that a losing enemy breaks. These look tiny because they compound
# while an enemy sits below the threshold for several rounds.
_MORALE_BREAK = {"trivial": 15, "easy": 8, "medium": 4, "hard": 2, "deadly": 1}

# What an enemy does with its round. Dangerous things wind up more, and a deadly enemy
# telegraphing a heavy is the fight's best decision point.
_INTENT_WEIGHTS = {
    "trivial": {"attack": 80, "guard": 15, "wind_up": 5},
    "easy":    {"attack": 80, "guard": 15, "wind_up": 5},
    "medium":  {"attack": 70, "guard": 15, "wind_up": 15},
    "hard":    {"attack": 60, "guard": 15, "wind_up": 25},
    "deadly":  {"attack": 55, "guard": 15, "wind_up": 30},
}


@dataclass
class Enemy:
    """One body in the fight. `intent` is what it will do in THIS round's enemy phase.
    It locks at the top of the round and is always honored, because a telegraph the
    player can't trust is worse than no telegraph at all. `status` is how it left the
    fight."""
    id: str
    name: str
    hp: int
    max_hp: int
    difficulty: str = "medium"
    traits: tuple = ()
    intent: str = "attack"      # attack | guard | wind_up
    status: str = ""            # "" (fighting) | down | fled | surrendered
    effects: list = field(default_factory=list)   # StatusEffect, from adjudicated actions

    @property
    def fighting(self) -> bool:
        return self.hp > 0 and not self.status

    @property
    def stunned(self) -> bool:
        return any(e.kind == "stun" for e in self.effects)

    @property
    def weakened(self) -> int:
        return sum(e.amount for e in self.effects if e.kind == "weaken")

    def tick_effects(self) -> int:
        """Age this enemy's effects a round, drop the expired, return HP lost to
        damage-over-time. Mirrors EngineState.tick_effects; same rules both ways."""
        bleed = sum(e.amount for e in self.effects if e.kind == "dot")
        if bleed:
            self.hp = max(0, self.hp - bleed)
        for e in self.effects:
            e.rounds_left -= 1
        self.effects = [e for e in self.effects if e.rounds_left > 0]
        return bleed


# ── combat prose: vary the lines and scale them to how hard a blow landed ──────
# Math is unchanged; these only pick how a hit is described.

def _hit_tier(damage: int, target_max_hp: int) -> str:
    frac = damage / max(1, target_max_hp)
    if frac < 0.12:
        return "glancing"
    if frac < 0.30:
        return "solid"
    return "brutal"


# Flavor lines are kept weapon- and setting-agnostic on purpose: the same pools read
# right whether the player is swinging a sword, firing a pipe-rifle, or throwing a
# punch. The LLM handles the weapon-specific color in the trigger and aftermath beats;
# these just narrate the dice with momentum, so they must not assume blades or armor.
_PLAYER_HIT = {
    "glancing": ["You catch {name} a glancing hit", "You graze {name}", "You clip {name}"],
    "solid": ["You land a solid hit on {name}", "You hit {name} square", "You drive {name} back a step"],
    "brutal": ["You hammer {name} with everything you have", "You hit {name} dead-on", "You crack {name} hard enough to stagger them"],
}
_ENEMY_HIT = {
    "glancing": ["{name} grazes you", "{name} clips you", "{name} catches you a glancing hit"],
    "solid": ["{name} catches you square", "{name} drives a hit home", "{name} lands a hard one"],
    "brutal": ["{name} smashes into you", "{name} rocks you to the heels", "{name} hits you like a falling beam"],
}
_PLAYER_MISS = ["{name} slips aside and you come up short.", "You miss {name} clean.", "Your hit goes wide of {name}."]
_ENEMY_MISS = ["{name} comes at you and misses.", "You ride {name}'s hit and it glances off.", "{name} swings on you wide."]
_KILL = ["{name} drops and stays down.", "{name} folds and doesn't rise.", "{name} goes down hard."]
_KNOCKOUT = ["{name} goes down, out cold.", "{name} hits the floor and stays there, out cold.",
             "{name} folds, out of it."]
_DROPPED = {
    "lethal": "The blow drops you. The ground comes up, and the noise of the fight goes far away.",
    "beating": "The blow puts you on the ground, and this time you stay there.",
}
_PLAYER_DOWN = {"lethal": "player defeated", "beating": "player knocked down"}
_BLED_OUT = {
    "lethal": "It's the wound that finishes it, not the blow. The ground comes up.",
    "beating": "Your legs go, and you stay down.",
}

# The telegraph. These are the most important lines in the file: they are the player's
# only warning, and the engine has already committed to honoring them.
_WIND_UP = [
    "{name} hauls back for something big.",
    "{name} plants their feet and winds up. This one will hurt.",
    "{name} draws back slow, loading up everything they have.",
]
_GUARD_UP = ["{name} sets up behind a guard.", "{name} covers up and waits you out."]
_GUARDED = ["{name} takes it on a raised guard", "{name} turns most of it aside"]
_BRACE = ["You set your feet and cover up.", "You tuck in and take the angle.", "You brace for it."]
_SURRENDER = [
    "{name} throws down and puts both hands up.",
    "{name} drops to their knees, done with it.",
    "{name} gives it up. Hands open, no fight left.",
]
_ENEMY_FLEES = ["{name} breaks and runs.", "{name} turns and bolts.", "{name} has had enough and goes."]
_ROUT = [
    "Nothing left in front of you that wants to fight.",
    "The fight goes out of them all at once, and then they're gone.",
]


def _line(pool, name: str) -> str:
    return random.choice(pool).format(name=name)


def _down(name: str, stakes: str) -> str:
    """The log entry for someone out of the fight. A beating kills nobody."""
    return f"{name} {'knocked out' if stakes == 'beating' else 'defeated'}"


# ── the dials, applied ────────────────────────────────────────────────────────

def _rank(difficulty: str) -> int:
    """Index into DIFFICULTIES, tolerating anything unexpected as 'medium'."""
    try:
        return DIFFICULTIES.index(difficulty)
    except ValueError:
        return 2


def flee_odds(alive: list[Enemy]) -> int:
    """Percent chance to get away, from the hardest thing still standing, minus a
    little for every extra body that could cut you off."""
    if not alive:
        return 95
    hardest = DIFFICULTIES[max(_rank(e.difficulty) for e in alive)]
    return max(10, min(95, _FLEE_BASE[hardest] - 5 * (len(alive) - 1)))


def _pick_intent(e: Enemy) -> str:
    w = _INTENT_WEIGHTS.get(e.difficulty, _INTENT_WEIGHTS["medium"])
    return random.choices(list(w), weights=list(w.values()))[0]


def _breaks(e: Enemy, enemies: list[Enemy], round_no: int, stakes: str = "lethal") -> bool:
    """Does this enemy's nerve go? Gated hard on purpose: never in the opening round,
    and never while it's healthy and the fight is even. Losing a fight you were
    winning to a lucky morale roll is the opposite of fun."""
    if round_no < 2 or "fearless" in e.traits:
        return False
    out = sum(1 for x in enemies if x.status)
    losing_badly = out * 2 > len(enemies)
    beating = stakes == "beating"
    if not (e.hp < (BEATING_BREAK_HP if beating else 0.3) * e.max_hp
            or out * 2 >= len(enemies)):
        return False
    chance = (_MORALE_BREAK.get(e.difficulty, 4) * (3 if "skittish" in e.traits else 1)
              * (BEATING_BREAK_ODDS if beating else 1) + (10 if losing_badly else 0))
    return random.randint(1, 100) <= chance


def build_enemies(encounters: list[EnemyDescriptor]) -> list[Enemy]:
    """Flatten the narrator's groups into individual bodies, capped at MAX_ENEMIES.
    A group only numbers its members when there's more than one of them, so a lone
    brute is 'bandit brute', not 'bandit brute 1'."""
    enemies: list[Enemy] = []
    for gi, g in enumerate(encounters):
        base = (g.name or g.enemy_type or "enemy").strip()
        count = max(1, g.count)
        hp = ENEMY_STATS[g.difficulty][0] * (1.4 if "tough" in g.traits else 1.0)
        hp *= GROUP_HP if count > 1 else 1.0
        for i in range(count):
            if len(enemies) >= MAX_ENEMIES:
                return enemies
            member_hp = max(1, round(hp * random.uniform(0.9, 1.1)))
            enemies.append(Enemy(
                id=f"e{gi}-{i}",
                name=f"{base} {i + 1}" if count > 1 else base,
                hp=member_hp, max_hp=member_hp,
                difficulty=g.difficulty, traits=tuple(g.traits),
            ))
    return enemies


def _weapon_mean(state: EngineState) -> float:
    lo, hi = WEAPON_DAMAGE[state.equipped_weapon.grade]
    return (lo + hi) / 2


_FIZZLE = [
    "Nothing answers.",
    "It doesn't take.",
    "Whatever you reached for, it isn't there.",
]
_SPENT = ["You reach for it and find nothing left to spend.",
          "You've nothing left in you for that today."]


def apply_adjudication(state: EngineState, adj: ActionAdjudication, enemies: list,
                       last_target_id: str | None = None,
                       stakes: str = "lethal") -> tuple[str, list[str]]:
    """Turn a judged action into engine facts. Returns (narration, log_entries).

    Every guardrail lives here, not in the prompt, because a prompt is a request and
    this is a rule:
      - a capability the character hasn't established CANNOT work, whatever the model
        said, so the verdict is overridden to a fizzle;
      - a draining capability with an empty reserve fizzles too;
      - magnitude comes from the weapon grade and intensity, duration from the
        intensity, never from the model;
      - `submit` only lands on an enemy already losing, else it degrades to `weaken`.
    """
    if adj.effect_kind == "yield":
        # Giving up is the player's call, not something a verdict can refuse.
        return (adj.narration or "You give up the fight."), ["player yielded"]
    log: list[str] = []
    verdict = adj.verdict
    level = 0

    # The gate. The model can name any capability it likes; only the fiction's record
    # decides whether it answers.
    if adj.capability_used:
        cap = state.find_capability(adj.capability_used)
        if cap is None:
            return _line(_FIZZLE, ""), ["attempted something they haven't learned"]
        level = cap.level
        if cap.drains and not state.spend_charge(cap.name):
            return _line(_SPENT, ""), [f"{cap.name}: nothing left to spend"]

    if verdict == "fizzles":
        return (adj.narration or _line(_FIZZLE, "")), ["a freeform action fizzled"]

    target = next((e for e in enemies if e.id == adj.target_id and e.fighting), None)
    if target is None:
        target = next((e for e in enemies if e.id == last_target_id and e.fighting), None)
    if target is None:
        target = next((e for e in enemies if e.fighting), None)

    magnitude = int((_weapon_mean(state) * ADJ_SCALE.get(adj.intensity, 1.0)
                     + ADJ_PER_LEVEL * max(0, level)) * ADJ_VERDICT_SCALE.get(verdict, 0.0))
    rounds = state.ADJ_ROUNDS.get(adj.intensity, 2)
    label = (adj.effect_label or "").strip()

    # A backfire turns the whole thing around on the player. Same numbers, new victim.
    if verdict == "backfires":
        if magnitude:
            state.hp = max(0, state.hp - magnitude)
        if adj.effect_kind in ("dot", "stun", "weaken"):
            state.add_effect(adj.effect_kind, max(1, magnitude // 2), rounds, label)
        log.append(f"a freeform action backfired for {magnitude}")
        return (adj.narration or "It turns on you."), log

    if target is None:
        return (adj.narration or _line(_FIZZLE, "")), ["a freeform action hit nothing"]

    if magnitude:
        target.hp = max(0, target.hp - magnitude)
        log.append(f"{target.name} took {magnitude} from a freeform action")

    kind = adj.effect_kind
    if kind == "submit":
        # Talk-down / intimidate. Only real once they're actually losing; otherwise the
        # nerve wobbles instead of breaking, so a good line can't end a fresh fight.
        if target.hp <= state.SUBMIT_HP_FRACTION * target.max_hp:
            target.status = "surrendered"
            log.append(f"{target.name} surrendered")
        else:
            target.effects.append(StatusEffect("weaken", 2, rounds, label or "shaken"))
            log.append(f"{target.name} was shaken but held")
    elif kind in ("dot", "stun", "weaken"):
        amount = 1 if kind == "stun" else max(1, magnitude // 2)
        target.effects.append(StatusEffect(kind, amount, rounds, label))
        log.append(f"{target.name}: {label or kind} ({rounds} rounds)")

    if target.hp <= 0 and not target.status:
        target.status = "down"
        log.append(_down(target.name, stakes))

    return (adj.narration or "It lands."), log


class CombatInterface:
    def show_intro(self):
        pass

    def log(self, message: str, animate: bool = False):
        pass

    def on_player_action_complete(self):
        pass

    def update(self, state: EngineState, enemies: list[Enemy]):
        """Redraw the tactical panel: rosters, HP, locked intents."""
        pass

    def checkpoint(self, progress: dict):
        """The round's intents are locked and shown: a safe point to save the fight."""
        pass

    def choose_action(self, state: EngineState, alive: list[Enemy], odds: int) -> str:
        # Returns "attack", "brace", "act" (the freeform box), "item", or "flee"
        pass

    def choose_target(self, alive: list[Enemy]) -> Enemy | None:
        # None goes back to the choice of action.
        pass

    def choose_item(self, state: EngineState) -> int | None:
        # Returns index in state.consumables, or None
        pass

    def get_action_text(self) -> str:
        """The freeform 'describe what you do' box. "" cancels."""
        return ""

    def adjudicate(self, state: EngineState, action_text: str,
                   enemies: list) -> ActionAdjudication | None:
        """Judge a described action. THE ONE PLACE COMBAT REACHES THE MODEL. Returns
        None on failure, which the caller treats as a fizzle so a dead API can never
        eat the player's round silently."""
        return None


def _restore_enemies(saved: list[dict]) -> list[Enemy]:
    return [Enemy(**{**e, "traits": tuple(e["traits"]),
                     "effects": [StatusEffect(**x) for x in e["effects"]]}) for e in saved]


def run_combat(state: EngineState, encounters: list[EnemyDescriptor],
               interface: CombatInterface, stakes: str = "lethal",
               saved: dict | None = None) -> dict:
    """One fight, start to finish, on the calling thread. No LLM, no async: the
    interface blocks when it needs a decision.

    The round is: lock every enemy's intent and show it → the player acts on that
    information → the enemy phase honors exactly what was telegraphed → nerve checks.
    Killing an enemy during the player phase cancels whatever it had planned, which is
    the whole point of showing the telegraph first.

    `saved` is a checkpoint from an earlier run: the fight resumes at that round with
    its intents already locked and shown."""
    if saved:
        enemies = _restore_enemies(saved["enemies"])
        combat_log: list[str] = list(saved["log"])
        round_no, last_target_id = saved["round"], saved.get("last_target")
    else:
        enemies = build_enemies(encounters or [])
        combat_log, round_no, last_target_id = [], 0, None
    if not enemies:
        return {"result": "victory", "log": combat_log, "enemies_defeated": [],
                "enemies_fled": [], "enemies_surrendered": [], "stakes": stakes}
    kill_pool = _KNOCKOUT if stakes == "beating" else _KILL

    result = "ongoing"
    resuming = bool(saved)

    interface.show_intro()

    while result == "ongoing":
        alive = [e for e in enemies if e.fighting]
        if not alive:
            result = "victory"
            break
        fresh, resuming = not resuming, False

        # ── telegraph: lock what each enemy will do, then say the dangerous parts
        # out loud. This is the only warning the player gets, so it must be honored.
        if fresh:
            round_no += 1
            for e in alive:
                e.intent = _pick_intent(e)
        interface.update(state, enemies)
        if fresh:
            for e in alive:
                if e.intent == "wind_up":
                    interface.log(_line(_WIND_UP, e.name))
                elif e.intent == "guard":
                    interface.log(_line(_GUARD_UP, e.name))
            interface.checkpoint({"enemies": [asdict(e) for e in enemies], "round": round_no,
                                  "log": list(combat_log), "last_target": last_target_id})

        odds = flee_odds(alive)
        braced = False

        # The player's decision. Backing out of the item menu re-asks WITHOUT
        # re-rolling intents. The round has already been telegraphed, and changing
        # it under the player because they opened a menu would make the telegraph a
        # lie. Only a real action ends the decision.
        acted = False
        while not acted:
            acted = True
            choice = interface.choose_action(state, alive, odds)

            if choice == "attack":
                # One enemy left? Don't make them confirm what they obviously meant.
                target = alive[0] if len(alive) == 1 else interface.choose_target(alive)
                if target is None:
                    acted = False
                    continue
                last_target_id = target.id
                hit = PLAYER_HIT - (0.15 if "quick" in target.traits else 0)
                if random.random() < hit:
                    damage = random.randint(*WEAPON_DAMAGE[state.equipped_weapon.grade])
                    damage += state.damage_buff
                    if "armored" in target.traits:
                        damage *= 0.7
                    guarded = target.intent == "guard"
                    if guarded:
                        damage *= GUARDED
                    damage = max(1, round(damage))
                    target.hp = max(0, target.hp - damage)
                    lead = _line(_PLAYER_HIT[_hit_tier(damage, target.max_hp)], target.name)
                    note = f" {_line(_GUARDED, target.name)}." if guarded else ""
                    interface.log(f"{lead} for {damage} damage.{note}")
                else:
                    interface.log(_line(_PLAYER_MISS, target.name))

                if target.hp <= 0:
                    target.status = "down"
                    interface.log(_line(kill_pool, target.name), animate=True)
                    combat_log.append(_down(target.name, stakes))

            elif choice == "brace":
                # Costs you the round. Worth it against a telegraphed heavy, a waste
                # otherwise. That's the decision.
                braced = True
                interface.log(_line(_BRACE, ""))

            elif choice == "act":
                # The freeform action: the only path here that costs an API call, which
                # is why the plain buttons above stay instant.
                text = (interface.get_action_text() or "").strip()
                if not text:
                    acted = False
                    continue
                adj = interface.adjudicate(state, text, [e for e in enemies if e.fighting])
                if adj is None:
                    # A failed call must not silently eat the round.
                    interface.log("The moment slips away from you.")
                else:
                    narration, entries = apply_adjudication(
                        state, adj, enemies, last_target_id, stakes)
                    interface.log(narration, animate=True)
                    combat_log.extend(entries)
                    if "player yielded" in entries:
                        result = "yielded"
                    for e in enemies:
                        if e.status == "down" and _down(e.name, stakes) in entries:
                            interface.log(_line(kill_pool, e.name), animate=True)
                        elif e.status == "surrendered" and f"{e.name} surrendered" in entries:
                            interface.log(_line(_SURRENDER, e.name), animate=True)

            elif choice == "item":
                if not state.consumables:
                    interface.log("No consumables to use.")
                    acted = False
                    continue

                pick = interface.choose_item(state)
                if pick is None:
                    acted = False
                    continue

                chosen = state.consumables[pick]
                effect_result = state.apply_consumable_effect(chosen)
                if effect_result is not None:
                    interface.log(effect_result)
                else:
                    # Narrative-only item used mid-fight. The adjudicator exists now, but
                    # this path deliberately doesn't call it: items are engine-resolved
                    # and instant, and anything creative belongs in the freeform box. So
                    # fall back to its description rather than a dead "no effect".
                    msg = f"You use {chosen.name}."
                    if chosen.description:
                        msg += f" {chosen.description}"
                    interface.log(msg)
                state.consumables.remove(chosen)
                combat_log.append(f"used {chosen.name}")

            elif choice == "flee":
                if random.randint(1, 100) <= odds:
                    interface.log(_line([
                        "You break off and put distance between you.",
                        "You disengage and fall back before they can close.",
                        "You turn and go, and they let you.",
                    ], ""), animate=True)
                    combat_log.append("player fled")
                    result = "fled"
                else:
                    interface.log(_line([
                        "You try to break away, but there's no opening yet.",
                        "You move to run and a blade cuts you off.",
                        "They press in before you can turn — no way clear.",
                    ], ""), animate=True)

        if result != "ongoing":
            break

        interface.update(state, enemies)
        interface.on_player_action_complete()

        # ── enemy phase: honor the telegraph exactly.
        if result == "ongoing":
            for e in enemies:
                if not e.fighting or e.intent == "guard":
                    continue  # a guarding enemy spent its round covering up
                if e.stunned:
                    # A stun is worth a whole round, so it has to be visible or the
                    # player can't tell their stunt did anything.
                    interface.log(f"{e.name} is in no shape to act.")
                    continue
                _, hit, damage_range = ENEMY_STATS[e.difficulty]
                brutal = "brutal" in e.traits
                if random.random() >= hit - (0.1 if brutal else 0):
                    interface.log(_line(_ENEMY_MISS, e.name))
                    continue
                damage = random.randint(*damage_range) * (1.3 if brutal else 1)
                damage *= WIND_UP if e.intent == "wind_up" else 1
                damage = (damage - e.weakened) * (1 - ARMOR_STOPS[state.equipped_armor.grade])
                damage -= state.armor_buff
                if braced:
                    damage *= BRACED
                damage = max(1, round(damage))
                state.hp = max(0, state.hp - damage)
                lead = _line(_ENEMY_HIT[_hit_tier(damage, state.max_hp)], e.name)
                interface.log(f"{lead} for {damage} damage.{' (braced)' if braced else ''}")

                if state.hp <= 0:
                    interface.log(_DROPPED[stakes], animate=True)
                    combat_log.append(_PLAYER_DOWN[stakes])
                    result = "defeat"
                    break

        # ── what's still burning/bleeding on them, and on you. Ticked before the nerve
        # check so an enemy the fire finishes is dead, not deciding whether to run.
        if result == "ongoing":
            for e in enemies:
                if not e.fighting:
                    continue
                bleed = e.tick_effects()
                if bleed:
                    interface.log(f"{e.name} takes {bleed} from what's still on them.")
                if e.hp <= 0:
                    e.status = "down"
                    interface.log(_line(kill_pool, e.name), animate=True)
                    combat_log.append(_down(e.name, stakes))
            bleed = state.tick_effects()
            if bleed:
                interface.log(f"You take {bleed} from what's still on you.")
            if state.hp <= 0:
                interface.log(_BLED_OUT[stakes], animate=True)
                combat_log.append(_PLAYER_DOWN[stakes])
                result = "defeat"

        # ── nerve: does anyone still up decide this isn't worth dying for?
        if result == "ongoing":
            for e in enemies:
                if not e.fighting or not _breaks(e, enemies, round_no, stakes):
                    continue
                if e.hp < 0.15 * e.max_hp:
                    e.status = "surrendered"
                    interface.log(_line(_SURRENDER, e.name), animate=True)
                else:
                    e.status = "fled"
                    interface.log(_line(_ENEMY_FLEES, e.name), animate=True)
                combat_log.append(f"{e.name} {e.status}")

        if result == "ongoing" and not any(e.fighting for e in enemies):
            # Killed at least one of them? That's a win. Nobody died and they all
            # broke? That's a rout, a different kind of ending, and the aftermath
            # should know the difference.
            if any(e.status == "down" for e in enemies):
                interface.log(_line([
                    "The last of them goes down, and the noise drains out of the place.",
                    "It's over. You're still standing, breathing hard.",
                    "Quiet comes back. Nothing left moving but you.",
                ], ""), animate=True)
                result = "victory"
                combat_log.append(_down("all enemies", stakes))
            else:
                interface.log(_line(_ROUT, ""), animate=True)
                result = "routed"
                combat_log.append("enemies routed")

        interface.update(state, enemies)

    return {
        "result": result,
        "log": combat_log,
        "enemies_defeated": [e.name for e in enemies if e.status == "down"],
        "enemies_fled": [e.name for e in enemies if e.status == "fled"],
        "enemies_surrendered": [e.name for e in enemies if e.status == "surrendered"],
        "stakes": stakes,
    }
