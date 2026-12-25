import re
from dataclasses import asdict, dataclass, field, fields

from game.identity import normalize_alias
from game.regions import enter_place

DEFAULT_SETTING = "medieval fantasy"
DEFAULT_TONE = "plain, grounded, and human"
OPPOSITE = {
    "north": "south", "east": "west", "northeast": "southwest", "northwest": "southeast",
    "up": "down", "in": "out", "inside": "outside", "left": "right",
}
OPPOSITE |= {back: there for there, back in OPPOSITE.items()}

WEAPON_VALUES = {"improvised": 6, "basic": 10, "fine": 14, "superior": 18}
ARMOR_VALUES = {"none": 0, "light": 2, "medium": 5, "heavy": 8}
BUFF_ROUNDS = 3
DEBUFFS = ("dot", "stun", "weaken")

ACTION_HOURS = {"none": 0.0, "short": 0.25, "medium": 1.0, "long": 4.0}
HOURS = ((5, "early morning"), (8, "morning"), (12, "midday"), (14, "afternoon"),
         (18, "evening"), (21, "night"), (0, "deep night"))
SEASONS = (("spring", 92), ("summer", 91), ("autumn", 91), ("winter", 91))
YEAR_DAYS = 365

QUESTS_PER_SKILL = 2
DAYS_TO_RECOVER = 4
DAYS_PER_VITALITY = 7
VITALITY = 5
ADVANCEMENT_WAITS_TURNS = 5
MAX_CAPABILITY_LEVEL = 5
LEVEL_COOLDOWN_TURNS = 12
MAX_OPEN_RUMORS = 12
KEEP_SETTLED_RUMORS = 10
MAX_CONDITIONS = 4
CONDITION_TOLL = 5
INJURY_DAYS = {"beating": 2, "lethal": 7}
MAX_TIES = 6
FORGET_FOCUS_TURNS = 2


def _grade(value: int, values: dict[str, int]) -> str:
    return next((grade for grade, top in values.items() if value <= top), list(values)[-1])


def _same(left: str, right: str) -> bool:
    return normalize_alias(left) == normalize_alias(right)


@dataclass
class StatusEffect:
    kind: str
    amount: int
    rounds_left: int
    label: str = ""

    @property
    def name(self) -> str:
        return self.label or self.kind


def effect_total(owner, kind: str) -> int:
    return sum(effect.amount for effect in owner.effects if effect.kind == kind)


def tick_effects(owner) -> int:
    bleed = effect_total(owner, "dot")
    owner.hp = max(0, owner.hp - bleed)
    for effect in owner.effects:
        effect.rounds_left -= 1
    owner.effects = [effect for effect in owner.effects if effect.rounds_left > 0]
    return bleed


@dataclass
class WeaponData:
    name: str
    damage_range: int
    description: str = ""

    @property
    def grade(self) -> str:
        return _grade(self.damage_range, WEAPON_VALUES)

    @property
    def label(self) -> str:
        return f"{self.name} ({self.grade} weapon)"


@dataclass
class ArmorData:
    name: str
    armor_value: int
    description: str = ""

    @property
    def grade(self) -> str:
        return _grade(self.armor_value, ARMOR_VALUES)

    @property
    def label(self) -> str:
        return self.name if self.grade == "none" else f"{self.name} ({self.grade} armor)"


@dataclass
class ConsumableData:
    name: str
    effect: str
    description: str = ""


@dataclass
class TrinketData:
    name: str
    description: str = ""
    text: str = ""


@dataclass
class QuestData:
    id: str
    title: str
    description: str
    status: str = "active"
    stages: list[str] = field(default_factory=list)


@dataclass
class NPCRecord:
    id: str
    name: str
    role: str = ""
    location: str | None = None
    disposition: int = 0
    description: str = ""
    voice: str = ""
    temperament: str = ""
    ties: list[dict] = field(default_factory=list)
    last_seen_turn: int = 0
    aliases: list[str] = field(default_factory=list)
    shown_description: str = ""

    @property
    def label(self) -> str:
        return self.name or self.id.replace("-", " ")

    @property
    def names(self) -> set[str]:
        return {normalize_alias(name) for name in (self.name, *self.aliases)} - {""}


@dataclass
class Advancement:
    kind: str
    name: str
    description: str = ""


@dataclass
class Capability:
    name: str
    level: int = 1
    description: str = ""
    drains: bool = False
    charges: int = 0
    last_raised_turn: int = 0

    @property
    def max_charges(self) -> int:
        return self.level if self.drains else 0


@dataclass
class Rumor:
    id: str
    text: str
    source: str = ""
    status: str = "open"
    note: str = ""
    region: str = ""


@dataclass
class Condition:
    name: str
    description: str = ""
    single_use: bool = False
    saps: bool = False
    heals_day: int | None = None

    @property
    def tags(self) -> str:
        return ", ".join(tag for tag, on in (("one use", self.single_use), ("saps", self.saps)) if on)


@dataclass
class PlayerCharacter:
    name: str
    background: str
    tone: str
    setting: str = ""
    notes: str = ""


def _named(items, name: str):
    return next((item for item in items if _same(item.name, name or "")), None)


def _without(items, names) -> list:
    left = [*items]
    for name in names:
        if item := _named(left, name):
            left.remove(item)
    return left


def _real_name(name: str | None, npc_id: str) -> str:
    name = (name or "").strip()
    return "" if name == npc_id or name == name.lower() and "-" in name else name


@dataclass
class EngineState:
    player: PlayerCharacter
    location: str = "unknown"
    time_of_day: float = 8.0
    day: int = 1
    weather: str = ""
    coin: int | None = None
    hp: int = 100
    max_hp: int = 100
    weapons: list[WeaponData] = field(default_factory=list)
    armor: list[ArmorData] = field(default_factory=list)
    consumables: list[ConsumableData] = field(default_factory=list)
    trinkets: list[TrinketData] = field(default_factory=list)
    equipped_weapon: WeaponData = field(default_factory=lambda: WeaponData("fists", 6))
    equipped_armor: ArmorData = field(default_factory=lambda: ArmorData("none", 0))
    quests: list[QuestData] = field(default_factory=list)
    advancements: list[Advancement] = field(default_factory=list)
    pending_advancement: str | None = None
    pending_advancement_turn: int = 0
    advance_marker_quests: int = 0
    advance_marker_day: int = 1
    capabilities: list[Capability] = field(default_factory=list)
    charge_marker_day: int = 1
    conditions: list[Condition] = field(default_factory=list)
    fight: dict | None = None
    rumors: list[Rumor] = field(default_factory=list)
    effects: list[StatusEffect] = field(default_factory=list)
    visited_locations: list[str] = field(default_factory=list)
    npcs: dict[str, NPCRecord] = field(default_factory=dict)
    location_types: dict[str, str] = field(default_factory=dict)
    location_graph: dict[str, dict[str, str]] = field(default_factory=dict)
    location_descriptions: dict[str, str] = field(default_factory=dict)
    world_seed: int = 0
    regions: dict[str, dict] = field(default_factory=dict)
    place_region: dict[str, str] = field(default_factory=dict)
    session_turn: int = 0
    season_offset: int = 0
    active_npc: str | None = None
    npc_idle_turns: int = 0

    def apply_state_changes(self, changes, counts_as_turn: bool = True) -> None:
        if changes.inventory.receives and changes.coin_delta < 0 and (self.coin or 0) + changes.coin_delta < 0:
            raise ValueError("not enough money for that purchase")
        left = self._move(changes) if changes.location else None
        if changes.location_summary and self.location != "unknown":
            self.location_descriptions[self.location] = changes.location_summary.strip()
        self._update_inventory(changes.inventory)
        turn = self.session_turn + counts_as_turn
        present = [self._update_person(update, turn, left) for update in changes.npcs]
        self._update_focus([npc_id for npc_id in present if npc_id])

        self.hp = max(0, min(self.max_hp, self.hp + changes.hp_delta))
        if changes.coin_delta:
            self.coin = max(0, (self.coin or 0) + changes.coin_delta)
        if changes.weather:
            self.weather = changes.weather.strip()
        elif changes.set_time_of_day or changes.action_type == "long" or changes.advance_days:
            self.weather = ""

        self._update_quests(changes)
        if changes.advancement and self.pending_advancement:
            self.add_advancement(changes.advancement)
        if changes.capability:
            self.grant_capability(changes.capability)
        if changes.rumor_heard:
            self._hear_rumor(changes.rumor_heard)
        if changes.rumor_resolved:
            self._settle_rumor(changes.rumor_resolved)
        if changes.condition:
            grant = changes.condition
            self.add_condition(grant.name, grant.description, grant.single_use, grant.saps)
        if changes.condition_ended:
            self.end_condition(changes.condition_ended)
        if changes.capability_used:
            self.spend_charge(changes.capability_used)
        if counts_as_turn:
            self._pass_time(changes)
            self.session_turn += 1
            self._check_milestones()

    def _known_spelling(self, place: str) -> str:
        known = (*self.visited_locations, *self.location_graph, *self.location_descriptions)
        return next((name for name in known if _same(name, place)), place.strip())

    def _move(self, changes) -> str:
        left, here = self.location, self._known_spelling(changes.location)
        enter_place(self, here, changes.region)
        self.location, self.active_npc, self.npc_idle_turns = here, None, 0
        if here not in self.visited_locations:
            self.visited_locations.append(here)
        if changes.location_type:
            self.location_types[here] = changes.location_type
        way = (changes.direction_travelled or "").strip().lower()
        ways_on, ways_back = (self.location_graph.get(place, {}) for place in (left, here))
        if way and left not in ("", "unknown", here) and here not in ways_on.values() and left not in ways_back.values():
            self.location_graph.setdefault(left, {})[way] = here
            self.location_graph.setdefault(here, {}).setdefault(OPPOSITE.get(way, way), left)
        return left

    def _update_inventory(self, change) -> None:
        for item in change.weapons_add:
            weapon = WeaponData(item.name, WEAPON_VALUES[item.grade], item.description)
            self.weapons.append(weapon)
            if weapon.damage_range > self.equipped_weapon.damage_range:
                self.equipped_weapon = weapon
        for item in change.armor_add:
            armor = ArmorData(item.name, ARMOR_VALUES[item.grade], item.description)
            self.armor.append(armor)
            if armor.armor_value > self.equipped_armor.armor_value:
                self.equipped_armor = armor
        self.consumables += [ConsumableData(item.name, item.effect, item.description)
                             for item in change.consumables_add]
        self.weapons = _without(self.weapons, change.weapons_remove)
        self.armor = _without(self.armor, change.armor_remove)
        self.consumables = _without(self.consumables, change.consumables_remove)
        self.trinkets = [item for item in _without(self.trinkets, change.trinkets_remove)
                         if not _named(change.trinkets_add, item.name)] + [
            TrinketData(item.name, item.description, item.text) for item in change.trinkets_add]
        if any(_same(self.equipped_weapon.name, name) for name in change.weapons_remove):
            self.equipped_weapon = max(self.weapons, key=lambda item: (item == self.equipped_weapon, item.damage_range),
                                       default=WeaponData("fists", 6))
        if any(_same(self.equipped_armor.name, name) for name in change.armor_remove):
            self.equipped_armor = max(self.armor, key=lambda item: (item == self.equipped_armor, item.armor_value),
                                      default=ArmorData("none", 0))

    def _update_person(self, update, turn: int, left: str | None) -> str | None:
        name = _real_name(update.name, update.id)
        person = self.npcs.get(update.id) or self._find_person(name, update.id)
        if person is None:
            person = self.npcs[update.id] = NPCRecord(update.id, name)
        elif name and normalize_alias(name) not in {normalize_alias(alias) for alias in person.aliases}:
            person.name = name
        for alias in update.aliases:
            if not any(normalize_alias(alias) in other.names for other in self.npcs.values()):
                person.aliases.append(alias.strip())
        if update.location is not None:
            person.location = self._known_spelling(update.location)
        elif update.present and self.location != "unknown" and (
                normalize_alias(person.location or "") in ("", "unknown")
                or left is not None and _same(person.location, left)):
            person.location = self.location
        person.role = update.role or person.role
        person.voice = update.voice or person.voice
        person.temperament = (update.temperament or "").strip() or person.temperament
        person.disposition += update.disposition_delta
        if update.description:
            person.description = person.shown_description = update.description
        self._add_tie(person, update)
        if not update.present:
            return None
        person.last_seen_turn = turn
        return person.id

    def _find_person(self, name: str, npc_id: str) -> NPCRecord | None:
        wanted = {normalize_alias(name)} if name else {
            normalize_alias(npc_id), normalize_alias(npc_id.replace("-", " "))}
        matches = [person for person in self.npcs.values() if wanted & person.names]
        return max(matches, key=lambda person: (person.id == self.active_npc, person.last_seen_turn), default=None)

    def _add_tie(self, person: NPCRecord, update) -> None:
        other_id, word = (update.tie_to or "").strip(), (update.tie_word or "").strip().lower()
        note = (update.tie_note or "").strip()
        if not word or other_id == person.id or other_id not in self.npcs:
            return
        tie = next((tie for tie in person.ties if tie["other_id"] == other_id and tie["word"] == word), None)
        if tie:
            tie["note"] = note or tie["note"]
        elif len(person.ties) < MAX_TIES:
            person.ties.append({"other_id": other_id, "word": word, "note": note})

    def _update_focus(self, present: list[str]) -> None:
        if present:
            self.active_npc, self.npc_idle_turns = present[-1], 0
        elif self.active_npc:
            self.npc_idle_turns += 1
            if self.npc_idle_turns >= FORGET_FOCUS_TURNS:
                self.active_npc, self.npc_idle_turns = None, 0

    def _update_quests(self, changes) -> None:
        added, updated = changes.quest_added, changes.quest_updated
        if added and not any(quest.id == added.id for quest in self.quests):
            self.quests.append(QuestData(**added.model_dump()))
        quest = updated and next((quest for quest in self.quests if quest.id == updated.id), None)
        if quest:
            if updated.stage:
                quest.stages.append(updated.stage)
            quest.status = updated.status or quest.status

    def _pass_time(self, changes) -> None:
        began = self.day
        self._move_clock(changes)
        self.hp = min(self.max_hp, self.hp + (self.day - began) * self.max_hp // DAYS_TO_RECOVER)

    def _move_clock(self, changes) -> None:
        target = self._hour_named(changes.set_time_of_day)
        if changes.advance_days:
            self.day += changes.advance_days
            self.time_of_day = self.time_of_day if target is None else target
            return
        if target is not None and not self.session_turn:
            self.time_of_day = target
            return
        passed = ACTION_HOURS[changes.action_type] if changes.set_time_of_day is None else (
            0 if target is None else (target - self.time_of_day) % 24)
        self.day += int((self.time_of_day + passed) // 24)
        self.time_of_day = (self.time_of_day + passed) % 24

    @staticmethod
    def _hour_named(label: str | None) -> float | None:
        if label and ":" in label:
            hour, minute = label.split(":")
            return int(hour) + int(minute) / 60
        return next((float(hour) for hour, name in HOURS if name == label), None)

    def _check_milestones(self) -> None:
        finished = sum(quest.status == "completed" for quest in self.quests)
        if finished >= self.advance_marker_quests + QUESTS_PER_SKILL:
            self.advance_marker_quests = finished
            self.request_advancement("deed")
        if self.day >= self.advance_marker_day + DAYS_PER_VITALITY:
            self.advance_marker_day = self.day
            self.max_hp += VITALITY
            self.hp = min(self.max_hp, self.hp + VITALITY)
        if self.day != self.charge_marker_day:
            self.charge_marker_day = self.day
            for capability in self.capabilities:
                capability.charges = capability.max_charges
        for condition in [*self.conditions]:
            if condition.heals_day and self.day >= condition.heals_day:
                self.end_condition(condition.name)
        if self.session_turn - self.pending_advancement_turn > ADVANCEMENT_WAITS_TURNS:
            self.pending_advancement = None

    def request_advancement(self, reason: str) -> None:
        if not self.pending_advancement:
            self.pending_advancement, self.pending_advancement_turn = reason, self.session_turn

    def add_advancement(self, item) -> None:
        name = item.name.strip()
        if not name:
            return
        self.pending_advancement = None
        if not _named(self.advancements, name):
            self.advancements.append(Advancement(item.kind, name, item.description.strip()))

    def find_capability(self, name: str) -> Capability | None:
        return _named(self.capabilities, name)

    def grant_capability(self, grant) -> None:
        name, description = grant.name.strip(), grant.description.strip()
        known = self.find_capability(name)
        if known is None:
            if name:
                known = Capability(name, 1, description, grant.drains, last_raised_turn=self.session_turn)
                known.charges = known.max_charges
                self.capabilities.append(known)
            return
        if (known.level >= MAX_CAPABILITY_LEVEL
                or self.session_turn - known.last_raised_turn < LEVEL_COOLDOWN_TURNS):
            return
        had = known.max_charges
        known.level += 1
        known.last_raised_turn = self.session_turn
        known.drains = known.drains or grant.drains
        known.description = known.description or description
        known.charges += known.max_charges - had

    def spend_charge(self, name: str) -> bool:
        capability = self.find_capability(name)
        if capability is None or not capability.drains or capability.charges <= 0:
            return False
        capability.charges -= 1
        return True

    def open_rumors(self) -> list[Rumor]:
        return [rumor for rumor in self.rumors if rumor.status == "open"]

    def local_rumors(self) -> list[Rumor]:
        region = self.place_region.get(self.location, "")
        names = [region, *(place for place, where in self.place_region.items() if where == region)] if region else []
        about_here = re.compile(r"\b(" + "|".join(map(re.escape, names)) + r")\b", re.I) if names else None
        return [rumor for rumor in self.open_rumors() if rumor.region in ("", region)
                or about_here and about_here.search(rumor.text)]

    def _hear_rumor(self, heard) -> None:
        rumor = Rumor(heard.id.strip().lower(), heard.text.strip(), heard.source.strip(),
                      region=self.place_region.get(self.location, ""))
        if (rumor.id and rumor.text and len(self.local_rumors()) < MAX_OPEN_RUMORS
                and not any(rumor.id == known.id or rumor.text == known.text for known in self.rumors)):
            self.rumors.append(rumor)

    def _settle_rumor(self, settled) -> None:
        rumor = next((rumor for rumor in self.open_rumors() if rumor.id == settled.id.strip().lower()), None)
        if rumor:
            rumor.status, rumor.note = settled.verdict, settled.note.strip()
            closed = [rumor for rumor in self.rumors if rumor.status != "open"]
            for old in closed[:-KEEP_SETTLED_RUMORS]:
                self.rumors.remove(old)

    def find_condition(self, name: str) -> Condition | None:
        return _named(self.conditions, name)

    def add_condition(self, name: str, description: str = "", single_use: bool = False, saps: bool = False) -> None:
        name = name.strip()
        if not name or self.find_condition(name) or len(self.conditions) >= MAX_CONDITIONS:
            return
        self.conditions.append(Condition(name, description.strip(), single_use, saps))
        if saps:
            self.max_hp = max(1, self.max_hp - CONDITION_TOLL)
            self.hp = max(1, min(self.hp, self.max_hp))

    def end_condition(self, name: str) -> None:
        condition = self.find_condition(name)
        if condition:
            self.conditions.remove(condition)
            if condition.saps:
                self.max_hp += CONDITION_TOLL
                self.hp = min(self.max_hp, self.hp + CONDITION_TOLL)

    def injure(self, stakes: str, name: str = "", description: str = "") -> Condition | None:
        name = name.strip() or ("Bruised" if stakes == "beating" else "Wounded")
        self.add_condition(name, description, saps=True)
        injury = self.find_condition(name)
        if injury:
            injury.heals_day = max(injury.heals_day or 0, self.day + INJURY_DAYS[stakes])
        return injury

    def use_consumable(self, item: ConsumableData) -> str | None:
        kind, _, amount = item.effect.rpartition("_")
        amount = int(amount) if amount.isdigit() else 0
        if kind == "heal":
            before, self.hp = self.hp, min(self.max_hp, self.hp + amount)
            return f"You use {item.name}. Restored {self.hp - before} HP."
        if kind == "harm":
            before, self.hp = self.hp, max(0, self.hp - amount)
            return f"You use {item.name}. Lost {before - self.hp} HP."
        if kind == "maxhp":
            self.max_hp += amount
            self.hp += amount
            return f"You use {item.name}. Maximum HP increased by {amount}."
        if kind in ("buff_damage", "buff_armor"):
            stat = kind.removeprefix("buff_")
            self.effects.append(StatusEffect(stat, amount, BUFF_ROUNDS))
            return f"You use {item.name}. +{amount} {stat} for {BUFF_ROUNDS} rounds."
        return None

    def effects_text(self) -> str:
        return ", ".join(f"{e.name} ({e.rounds_left} rounds)" if e.kind in DEBUFFS
                         else f"+{e.amount} {e.kind} ({e.rounds_left} rounds)" for e in self.effects)

    def people_here(self) -> list[NPCRecord]:
        return [person for person in self.npcs.values() if person.location == self.location]

    def exits(self) -> dict[str, str]:
        return self.location_graph.get(self.location, {})

    def time_label(self) -> str:
        return next((name for hour, name in reversed(HOURS[:-1]) if self.time_of_day >= hour), HOURS[-1][1])

    def season_label(self) -> str:
        day = (self.day - 1 + self.season_offset) % YEAR_DAYS
        for name, length in SEASONS:
            if day < length:
                part = "early " if day < length // 4 else "late " if day >= length - length // 4 else ""
                return part + name
            day -= length

    def capabilities_text(self) -> str:
        return " | ".join(f"{c.name} (level {c.level}/{MAX_CAPABILITY_LEVEL}"
                          + (f", {c.charges}/{c.max_charges} left today)" if c.drains else ")")
                          for c in self.capabilities) or "none established"

    def _advancements_text(self) -> str:
        parts = []
        for kind, label in (("skill", "Skills"), ("reputation", "Reputation"), ("mark", "Marks")):
            names = [item.name for item in self.advancements if item.kind == kind]
            if names:
                older = f" (+{len(names) - 6} older)" if len(names) > 6 else ""
                parts.append(f"{label}: {', '.join(names[-6:])}{older}")
        return " | ".join(parts) or "none yet"

    def _standing_text(self) -> str:
        score = (list(WEAPON_VALUES).index(self.equipped_weapon.grade)
                 + list(ARMOR_VALUES).index(self.equipped_armor.grade))
        if score < 2:
            return "at full HP, medium is safe, hard is a real risk, deadly means run or be clever"
        if score < 4:
            return "at full HP, hard is usually won, deadly means run or be clever"
        if score < 6:
            return "at full HP, hard is safe, deadly is a gamble"
        return "at full HP, deadly is about an even fight"

    def _inventory_text(self) -> str:
        groups = (("Weapons", [item.name for item in self.weapons]), ("Armor", [item.name for item in self.armor]),
                  ("Consumables", [f"{item.name} ({item.effect})" for item in self.consumables]),
                  ("Trinkets", [item.name for item in self.trinkets]))
        return " | ".join(f"{label}: {', '.join(names)}" for label, names in groups if names) or "nothing"

    def _quests_text(self) -> str:
        return " | ".join(f"[{q.id}] {q.title}: {q.description}" + (f" (progress: {q.stages[-1]})" if q.stages else "")
                          for q in self.quests if q.status == "active") or "none"

    def _conditions_text(self) -> str:
        return " | ".join(c.name + (f" [{c.tags}]" if c.tags else "") + (f" - {c.description}" if c.description else "")
                          for c in self.conditions)

    def carried_text(self) -> str:
        lines = [f"EQUIPPED: {self.equipped_weapon.label} | armor: {self.equipped_armor.label}",
                 f"INVENTORY: {self._inventory_text()}",
                 f"ACTIVE EFFECTS: {self.effects_text() or 'none'}",
                 f"EARNED (permanent — let these colour how they act and how people treat them): {self._advancements_text()}"]
        if self.conditions:
            lines.append("RIDING ON THEM (conditions - true until ended; weave them into the story, and set "
                         f"condition_ended the very turn one is spent, cured, or lifted): {self._conditions_text()}")
        return "\n".join(lines)

    def prompt_text(self) -> str:
        minutes = round(self.time_of_day * 60) % (24 * 60)
        focus = self.npcs[self.active_npc].label if self.active_npc in self.npcs else "none"
        coin = self.coin if self.coin is not None else (
            "not tracked yet — when money first matters, establish a fitting purse with coin_delta")
        lines = [
            f"PLAYER: {self.player.name} | {self.player.background}",
            f"LOCATION: {self.location}",
            f"ACTIVE NPC: {focus}",
            f"TIME: {minutes // 60:02d}:{minutes % 60:02d}, {self.time_label()} (day {self.day}, {self.season_label()})",
            f"WEATHER: {self.weather or 'not established yet'}",
            f"HP: {self.hp}/{self.max_hp}",
            f"COIN: {coin}",
            self.carried_text(),
            f"STANDING: {self._standing_text()}",
            f"CAN DO (registered special capabilities; ordinary actions need no entry): {self.capabilities_text()}",
            f"ACTIVE QUESTS: {self._quests_text()}",
            f"TURN: {self.session_turn}",
        ]
        return "\n".join(lines)


RECORDS = {"weapons": WeaponData, "armor": ArmorData, "consumables": ConsumableData, "trinkets": TrinketData,
           "quests": QuestData, "advancements": Advancement, "capabilities": Capability, "conditions": Condition,
           "rumors": Rumor, "effects": StatusEffect}


def _build(cls, data: dict):
    known = {item.name for item in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in known})


def state_to_dict(state: EngineState) -> dict:
    return asdict(state)


def state_from_dict(data: dict) -> EngineState:
    data = {**data, "player": _build(PlayerCharacter, data["player"]),
            "npcs": {npc_id: _build(NPCRecord, record) for npc_id, record in data["npcs"].items()},
            "equipped_weapon": _build(WeaponData, data["equipped_weapon"]),
            "equipped_armor": _build(ArmorData, data["equipped_armor"])}
    for key, cls in RECORDS.items():
        data[key] = [_build(cls, record) for record in data[key]]
    state = _build(EngineState, data)
    state.equipped_weapon = next((w for w in state.weapons if w == state.equipped_weapon), state.equipped_weapon)
    state.equipped_armor = next((a for a in state.armor if a == state.equipped_armor), state.equipped_armor)
    return state
