from dataclasses import dataclass, field

from game.identity import normalize_alias
from game.regions import enter_place


# How many combat rounds a consumable buff lasts when applied.
DEFAULT_BUFF_ROUNDS = 3
DEFAULT_SETTING = "medieval fantasy"
DEFAULT_TONE = "plain, grounded, and human"

# Reverse directions, used to record the return edge in the location graph.
OPPOSITE_DIRECTION = {
    "north": "south", "south": "north", "east": "west", "west": "east",
    "northeast": "southwest", "southwest": "northeast",
    "northwest": "southeast", "southeast": "northwest",
    "up": "down", "down": "up", "in": "out", "out": "in",
    "inside": "outside", "outside": "inside", "left": "right", "right": "left",
}


@dataclass
class StatusEffect:
    """Something riding on a combatant for a few rounds, good or bad. The engine only
    understands `kind` (the mechanic); `label` is the word the fiction chose for it, so
    the same mechanic reads as "burning", "bleeding", "static-locked" or "concussed"
    depending on the world. Model names it, engine runs it.

    Kinds the engine knows how to run:
      damage  - +amount to damage dealt   (a buff; consumables make these)
      armor   - +amount to armor          (a buff)
      dot     - lose `amount` HP at the end of each round
      stun    - skips its action entirely
      weaken  - deals `amount` less damage
    """
    kind: str
    amount: int
    rounds_left: int
    label: str = ""      # the fiction's word for it; "" falls back to the kind

    @property
    def name(self) -> str:
        return self.label or self.kind


# Effects the engine can actually run. Anything else is refused rather than silently
# carried around doing nothing.
EFFECT_KINDS = ("damage", "armor", "dot", "stun", "weaken")
# Debuffs read on an enemy roster; buffs are shown on the player's own line.
DEBUFF_KINDS = ("dot", "stun", "weaken")


# The narrator grades gear in words; saves keep the number each grade stands for. Each
# number is also the top of the band an old save's free-form number falls into.
WEAPON_VALUES = {"improvised": 6, "basic": 10, "fine": 14, "superior": 18}
ARMOR_VALUES = {"none": 0, "light": 2, "medium": 5, "heavy": 8}


def _grade(value: int, values: dict[str, int]) -> str:
    return next((g for g, top in values.items() if value <= top), list(values)[-1])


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
    text: str = ""  # written body, for documents; "" = an ordinary trinket


@dataclass
class QuestData:
    id: str
    title: str
    description: str
    status: str = "active"
    stages: list[str] = field(default_factory=list)


@dataclass
class NPCRecord:
    """A durable, structured record of a single NPC. The id is the stable
    identity (a slug); everything else can change over time. description, voice,
    and temperament anchor consistency; narrative facts live in campaign memory; location
    is the engine's last knowledge of where they are (or said they'd be).
    temperament is what they inherently are; disposition is how they take to the
    player."""
    id: str
    name: str
    role: str = ""
    location: str | None = None
    disposition: int = 0
    description: str = ""
    voice: str = ""
    temperament: str = ""
    # Relations to OTHER registered people, recorded from play only (both ends
    # must already exist - no webs invented wholesale). One-directional on
    # purpose: A owing B is not B owing A; retrieval shows both directions.
    # Each tie: {"other_id": str, "word": str, "note": str}.
    ties: list[dict] = field(default_factory=list)
    last_seen_turn: int = 0
    aliases: list[str] = field(default_factory=list)
    # The looks the player has already read about. Resending them every turn makes
    # the narrator repeat them.
    shown_description: str = ""

    @property
    def label(self) -> str:
        """A human-readable handle: the real name if known, else the id with its
        hyphens spaced out — so a still-unnamed NPC shows 'ledger keeper apron
        man', never the raw 'ledger-keeper-apron-man' slug."""
        return self.name or self.id.replace("-", " ")


def _clean_npc_name(name: str | None, npc_id: str) -> str:
    """A real display name, or "" when the model handed back the id slug instead
    of a name (a recurring small-model slip). A genuine name carries a capital or
    a space; an id slug is lowercase-and-hyphenated, or just the id verbatim."""
    n = (name or "").strip()
    if not n or n == npc_id:
        return ""
    if n == n.lower() and "-" in n:
        return ""
    return n




@dataclass
class Advancement:
    """One permanent thing the player earned by playing. Not an XP grind — the engine
    grants these at milestones it can COUNT (quests finished, days survived, defeats
    lived through), and the narrator names them from what the player has actually been
    doing. Kinds:
      skill      — something they got better at ("Steady hands")
      reputation — how the world knows them ("Known in the Ashfall quarter")
      mark       — what it cost them: a scar, a limp, a fear ("Wary of deep water")
    They inform narration and appear on the character sheet.
    """
    kind: str  # "skill" | "reputation" | "mark"
    name: str
    description: str = ""
    earned_turn: int = 0
    earned_day: int = 0


@dataclass
class Capability:
    """Something the character can DO that they did not start out able to do, gated by
    fiction and earned through the world.

    Deliberately genre-agnostic: magic is not special, it is one flavour of this. The
    same record serves netrunning and augments, clockwork tinkering, celestial
    navigation, hotwiring a car, forging papers, field surgery, literacy, lockpicking, a
    contact inside a faction. The engine tracks only the name, the level, and an optional
    reserve; the narrator names it and skins it to the setting. A campaign where nothing
    in the fiction establishes any capability simply never has one.

    The split, as everywhere: the model judges the FICTION (has this been established?
    does using it cost something?), the engine owns the NUMBERS (level, pool size).

    `drains` is that fiction judgment: does using this spend something the character has
    to rest to get back? A hedge-witch's workings do; being able to read does not. Only a
    draining capability gets a pool, and `max_charges` is an engine formula off the
    level, never a number the model picks.
    """
    name: str
    level: int = 1
    description: str = ""
    drains: bool = False
    charges: int = 0
    max_charges: int = 0
    earned_turn: int = 0
    earned_day: int = 0
    last_raised_turn: int = 0  # gates how often a level can rise (engine's number)


@dataclass
class Rumor:
    """Talk the player has heard and might chase - explicitly NOT truth. Born from
    play (overheard, warned, gossiped - the narrator records it, never a table),
    carried as heard with the teller's slant intact, and resolved only when play
    genuinely tests it: some prove true, some false, some twisted. That fallibility
    is the whole feature - a rumor that is always true is just a fact with steps."""
    id: str
    text: str            # the claim, as heard
    source: str = ""     # who or where it was heard
    heard_turn: int = 0
    status: str = "open"  # open | true | false
    note: str = ""       # how it actually fell out, once resolved


@dataclass
class Front:
    """Previous campaign records retained for save compatibility and recall."""
    id: str
    title: str
    agenda: str = ""          # what it is moving toward if nobody stops it
    clock: int = 0            # steps taken so far
    signs: list[str] = field(default_factory=list)  # the visible trace, one per step
    created_turn: int = 0
    last_advanced_turn: int = 0
    resolved: bool = False


@dataclass
class Condition:
    """Something lasting the fiction has hung on the character that is not gear,
    not a learned capability, and not permanent (permanent is an Advancement): a
    blessing with one use in it, a curse, a fever, a debt-mark, a brand until
    cleansed. Genre-agnostic by the usual split: the model names it and says what
    it means (`description` is prose the narrator reads back every turn); the
    engine owns its lifecycle and the only number involved - a `saps` condition
    takes a fixed toll off max HP while it rides, restored when it ends.

    `single_use` = it is spent by using it once (the blessing that opens one
    door); the model reports the spending via StateChanges.condition_ended and
    the engine clears it. Conditions never travel between campaigns - they are
    current-state, not identity."""
    name: str
    description: str = ""
    single_use: bool = False
    saps: bool = False
    earned_turn: int = 0
    earned_day: int = 0
    heals_day: int | None = None  # an injury: the engine ends it on this day




@dataclass
class PlayerCharacter:
    name: str
    background: str
    tone: str
    setting: str = ""
    notes: str = ""  # Campaign preferences, not established world facts.


@dataclass
class EngineState:
    player: PlayerCharacter
    location: str = "unknown"
    time_of_day: float = 8.0
    day: int = 1  # in-world calendar day; advances when the clock wraps midnight
    weather: str = ""  # last weather the narrator established; "" = not established
    # The purse, in the world's own currency; engine is the authority. None means
    # "not tracked yet" (a pre-money save, or a hand-written character sheet with
    # no Purse line) — the prompt then asks the model to establish it once.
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
    # Permanent things earned by playing (see Advancement). Append-only.
    advancements: list[Advancement] = field(default_factory=list)
    # When the engine decides something was earned it records WHY here and the next
    # turn asks the narrator to name it; cleared once named. "deed" | "wound" | None.
    pending_advancement: str | None = None
    pending_advancement_turn: int = 0   # so a silent model can't leave it pending forever
    advance_marker_quests: int = 0      # completed-quest count at the last skill grant
    advance_marker_day: int = 1         # day at the last vitality grant
    # Things the character learned to DO (see Capability). Levels raise in place.
    capabilities: list[Capability] = field(default_factory=list)
    charge_marker_day: int = 1          # day the reserves were last topped up
    # Lasting-but-not-permanent things riding on the character (see Condition).
    conditions: list[Condition] = field(default_factory=list)
    # A fight still being played: the turn that started it and its last saved round,
    # so a closed or crashed game resumes it (see driver._play_fight).
    fight: dict | None = None
    # The world's slow weather (see Front). Front proposals are currently deferred;
    # signs will surface through ordinary world facts if reintroduced. Resolved fronts stay in
    # the list as history (they're few - the cap keeps it so).
    fronts: list[Front] = field(default_factory=list)
    # Talk heard and maybe chased (see Rumor). Open ones ride retrieval; resolved
    # history is trimmed.
    rumors: list[Rumor] = field(default_factory=list)
    effects: list[StatusEffect] = field(default_factory=list)
    visited_locations: list[str] = field(default_factory=list)
    npcs: dict[str, NPCRecord] = field(default_factory=dict)
    location_types: dict[str, str] = field(default_factory=dict)
    location_graph: dict[str, dict[str, str]] = field(default_factory=dict)
    location_descriptions: dict[str, str] = field(default_factory=dict)  # place -> short gist
    # Region seeds (see game/regions.py): name -> seed in the order drawn, and place -> name.
    world_seed: int = 0
    regions: dict[str, dict] = field(default_factory=dict)
    place_region: dict[str, str] = field(default_factory=dict)
    session_turn: int = 0
    # When True this is a "logged save": the driver appends a full per-turn trace to
    # data/diagnostics/traces/<slot>.md. A debug aid, off by default,
    # toggled in-game with /log; persisted so reopening the save resumes logging. Never
    # affects gameplay or the prompt.
    logging_on: bool = False
    # ── the turning year ──
    # The engine owns the calendar outright: season derives from the day counter,
    # and the model is never allowed to advance it (the TIME line it reads every
    # turn carries the season, so narrative weather/provisions track it instead).
    # Each campaign starts at a random point in the year (set at new game), so not
    # every story opens in spring. 0 on old saves = they simply started at spring.
    season_offset: int = 0
    active_npc: str | None = None  # id of the NPC currently in focus
    npc_idle_turns: int = 0

    def advance_time(self, action_type: str):
        increments = {
            "none": 0.0,
            "short": 0.25,
            "medium": 1.0,
            "long": 4.0,
        }
        t = self.time_of_day + increments.get(action_type, 0.0)
        if t >= 24.0:
            self.day += int(t // 24.0)
        self.time_of_day = t % 24.0

    # Start hour of each time-of-day band (mirror of `_time_label`'s boundaries), so the
    # narrator can jump the clock to a named time when the player waits/rests/sleeps.
    _LABEL_START_HOUR = {
        "early morning": 5.0, "morning": 8.0, "midday": 12.0, "afternoon": 14.0,
        "evening": 18.0, "night": 21.0, "deep night": 0.0,
    }

    def set_time_to_label(self, label: str):
        """Jump forward to a time label or HH:MM. Unknown values leave it unchanged."""
        target = self._time_target_hour(label)
        if target is None:
            return
        delta = (target - self.time_of_day) % 24.0   # always move forward to next occurrence
        t = self.time_of_day + delta
        if t >= 24.0:
            self.day += 1   # slept/waited through midnight
        self.time_of_day = t % 24.0

    def _time_target_hour(self, label: str | None) -> float | None:
        value = (label or "").strip().lower()
        if len(value) == 5 and value[2] == ":" and value[:2].isdigit() and value[3:].isdigit():
            hour, minute = int(value[:2]), int(value[3:])
            if hour < 24 and minute < 60:
                return hour + minute / 60
        return self._LABEL_START_HOUR.get(value)

    def apply_state_changes(self, changes, counts_as_turn: bool = True):
        purchase_cost = sum(p.cost for p in changes.purchases)
        if changes.purchases and changes.coin_delta:
            raise ValueError("purchase cost replaces coin_delta; do not charge twice")
        if purchase_cost > (self.coin or 0):
            raise ValueError("insufficient funds for purchase")
        moved_from: str | None = None
        if changes.location:
            prev_location = self.location
            enter_place(self, changes.location, changes.region)
            self.location = changes.location
            if normalize_alias(prev_location) != normalize_alias(changes.location):
                moved_from = normalize_alias(prev_location)
            self.active_npc = None
            self.npc_idle_turns = 0
            if changes.location not in self.visited_locations:
                self.visited_locations.append(changes.location)
            if changes.location_type:
                self.location_types[changes.location] = changes.location_type
            # Record the path travelled so geography stays consistent on return.
            if (changes.from_direction and prev_location
                    and prev_location not in ("", "unknown")
                    and prev_location != changes.location):
                d = changes.from_direction.strip().lower()
                self.location_graph.setdefault(prev_location, {})[d] = changes.location
                opp = OPPOSITE_DIRECTION.get(d)
                if opp:
                    self.location_graph.setdefault(changes.location, {})[opp] = prev_location

        # A short gist of the current place — set on arrival, updatable later if
        # the place materially changes. Powers the location detail (hover tooltip
        # in pygame, Inspect card in Textual).
        if changes.location_summary and self.location and self.location != "unknown":
            self.location_descriptions[self.location] = changes.location_summary.strip()

        # inventory updates
        inv = changes.inventory
        if changes.purchases:
            inv = inv.model_copy(update={
                n: getattr(inv, n) + [item for p in changes.purchases for item in getattr(p.inventory, n)]
                for n in type(inv).model_fields
            })
        for w in inv.weapons_add:
            weapon = WeaponData(name=w.name, damage_range=WEAPON_VALUES[w.grade],
                                description=w.description)
            self.weapons.append(weapon)
            # auto-equip if better than current
            if weapon.damage_range > self.equipped_weapon.damage_range:
                self.equipped_weapon = weapon
        self.weapons = [w for w in self.weapons if w.name not in inv.weapons_remove]

        for a in inv.armor_add:
            armor = ArmorData(name=a.name, armor_value=ARMOR_VALUES[a.grade],
                              description=a.description)
            self.armor.append(armor)
            if armor.armor_value > self.equipped_armor.armor_value:
                self.equipped_armor = armor
        self.armor = [a for a in self.armor if a.name not in inv.armor_remove]

        for c in inv.consumables_add:
            self.consumables.append(ConsumableData(name=c.name, effect=c.effect, description=c.description))
        self.consumables = [c for c in self.consumables if c.name not in inv.consumables_remove]

        # Removal and addition of the same name replaces an item, such as an edited
        # notebook. Remove the old version first, not the newly written one.
        replaced = set(inv.trinkets_remove) | {t.name for t in inv.trinkets_add}
        self.trinkets = [t for t in self.trinkets if t.name not in replaced]
        for t in inv.trinkets_add:
            self.trinkets.append(TrinketData(name=t.name, description=t.description,
                                             text=getattr(t, "text", "") or ""))

        # Add or update each NPC. The model refers to an NPC by a fixed id; we look
        # that id up (creating the record if it's new), fill in any fields it sent,
        # and stamp last_seen_turn only for physically present encounters.
        turn_number = self.session_turn + (1 if counts_as_turn else 0)
        present_npcs: list[str] = []
        for upd in changes.npcs:
            clean_name = _clean_npc_name(upd.name, upd.id)
            rec = self.npcs.get(upd.id)
            if rec is None:
                lookup_keys = (
                    {normalize_alias(clean_name)}
                    if clean_name
                    else {k for k in (normalize_alias(upd.id), normalize_alias(upd.id.replace("-", " "))) if k}
                )
                if lookup_keys:
                    matching = [
                        npc for npc in self.npcs.values()
                        if lookup_keys & {
                            k for k in (normalize_alias(npc.name), *(normalize_alias(a) for a in npc.aliases))
                            if k
                        }
                    ]
                    if len(matching) > 1:
                        raise ValueError("NPC name is ambiguous; reuse its existing ID")
                    if matching:
                        rec = matching[0]
            if rec is None:
                rec = NPCRecord(id=upd.id, name=clean_name)
                self.npcs[upd.id] = rec
            if clean_name and normalize_alias(clean_name) not in {normalize_alias(a) for a in rec.aliases}:
                rec.name = clean_name
            for alias in upd.aliases:
                if any(npc.id != rec.id and normalize_alias(alias) in
                       {normalize_alias(npc.name), *(normalize_alias(a) for a in npc.aliases)}
                       for npc in self.npcs.values()):
                    raise ValueError("nickname already identifies another person")
                if normalize_alias(alias) not in {normalize_alias(rec.name), *(normalize_alias(a) for a in rec.aliases)}:
                    rec.aliases.append(alias.strip())
            if upd.role:
                rec.role = upd.role
            if upd.location is not None:
                rec.location = upd.location
            elif upd.present and normalize_alias(self.location) not in ("", "unknown") and (
                normalize_alias(rec.location or "") in ("", "unknown")
                or (moved_from is not None and normalize_alias(rec.location or "") == moved_from)
            ):
                rec.location = self.location
            if upd.description:
                # The narrator writes this on the turn it describes them.
                rec.description = rec.shown_description = upd.description
            if upd.voice:
                rec.voice = upd.voice
            if upd.temperament:
                rec.temperament = upd.temperament.strip()
            if upd.disposition_delta:
                rec.disposition += upd.disposition_delta
            # A tie between two KNOWN people. Both ends must already exist (the
            # emergent rule: relations are recorded from play, never asserted
            # into a web), no self-ties, and the same pair+word updates in place.
            tie_to = (upd.tie_to or "").strip()
            tie_word = (upd.tie_word or "").strip().lower()
            if (tie_to and tie_word and tie_to != rec.id and tie_to in self.npcs
                    and len(rec.ties) < 6):
                existing_tie = next((t for t in rec.ties
                                     if t["other_id"] == tie_to and t["word"] == tie_word),
                                    None)
                note = (upd.tie_note or "").strip()
                if existing_tie is None:
                    rec.ties.append({"other_id": tie_to, "word": tie_word, "note": note})
                elif note:
                    existing_tie["note"] = note
            if upd.present:
                rec.last_seen_turn = turn_number
                present_npcs.append(rec.id)



        if changes.hp_delta:
            self.hp = max(0, min(self.max_hp, self.hp + changes.hp_delta))

        if changes.coin_delta or purchase_cost:
            self.coin = max(0, (self.coin or 0) + changes.coin_delta - purchase_cost)

        if changes.weather:
            self.weather = changes.weather.strip()
        elif changes.set_time_of_day or changes.action_type == "long" or changes.advance_days > 0:
            # A big time jump moves the sky on. If the model didn't set fresh
            # weather across it, forget the old value so the World card can't
            # contradict the prose; the narrator re-establishes it when it matters.
            self.weather = ""

        if changes.quest_added:
            q = changes.quest_added
            if not any(existing.id == q.id for existing in self.quests):
                self.quests.append(QuestData(
                    id=q.id, title=q.title, description=q.description,
                    status=q.status, stages=list(q.stages),
                ))

        if changes.quest_updated:
            upd = changes.quest_updated
            for q in self.quests:
                if q.id == upd.id:
                    if upd.stage:
                        q.stages.append(upd.stage)
                    if upd.status is not None:
                        q.status = upd.status
                    break

        # The narrator naming something the engine already decided was earned.
        if changes.advancement is not None:
            adv = changes.advancement
            self.add_advancement(adv.kind, adv.name, adv.description)

        # Something the fiction taught them. Unlike an advancement the engine can't
        # count its way to this one (no counter can see a week with a teacher), so the
        # model proposes it and the prompt carries the gate; the engine still owns every
        # number, and one field means at most one grant per turn.
        if changes.capability is not None:
            cap = changes.capability
            self.grant_capability(cap.name, cap.description, cap.drains)

        # Rumors: talk recorded when heard, closed only when play tests it.
        if changes.rumor_heard is not None:
            self.add_rumor(changes.rumor_heard.id, changes.rumor_heard.text,
                           changes.rumor_heard.source)
        if changes.rumor_resolved is not None:
            self.resolve_rumor(changes.rumor_resolved.id, changes.rumor_resolved.verdict,
                               changes.rumor_resolved.note)

        # Conditions: the fiction hanging something lasting on the character, or
        # resolving it. Model judges the story; engine owns lifecycle and the toll.
        if changes.condition is not None:
            self.add_condition(changes.condition.name, changes.condition.description,
                               changes.condition.single_use, changes.condition.saps)
        if changes.condition_ended:
            self.end_condition(changes.condition_ended)

        # Using a capability OUTSIDE a fight. There's no adjudicator here and there
        # doesn't need to be: the narrator already decided what burning the sleeping
        # camp did. The engine only does the bookkeeping, or the reserve would never
        # empty except in combat and a caster could work all day for free.
        if changes.capability_used:
            self.spend_charge(changes.capability_used)

        # Whole days elapsed on a long wait/rest/journey. Without this the day counter
        # could only ever tick one midnight per turn, so "wait 455 hours" left the engine
        # on day 2 while the prose already said day 21. advance_days is authoritative and
        # exact — it already covers the whole days, so set_time_of_day here only positions
        # the clock (no extra midnight wrap to double-count a day).
        if counts_as_turn:
            if changes.advance_days > 0:
                self.day += changes.advance_days
                target = self._time_target_hour(changes.set_time_of_day)
                if target is not None:
                    self.time_of_day = target
            elif getattr(changes, "set_time_of_day", None):
                self.set_time_to_label(changes.set_time_of_day)
            else:
                self.advance_time(changes.action_type)
            self.session_turn += 1

        if present_npcs:
            self.active_npc = present_npcs[-1]
            self.npc_idle_turns = 0
        elif self.active_npc:
            self.npc_idle_turns += 1
            if self.npc_idle_turns >= 2:
                self.active_npc = None
                self.npc_idle_turns = 0

        # Progression last: the turn's quests/days are settled by now, and a milestone
        # tripped here gets named on the NEXT turn (see pending_advancement).
        if counts_as_turn:
            self.check_milestones()
            if (self.pending_advancement
                    and self.session_turn - self.pending_advancement_turn > 5):
                self.pending_advancement = None

    # ── consumable effects / buffs ─────────────────────────────────────────────

    @property
    def damage_buff(self) -> int:
        return sum(b.amount for b in self.effects if b.kind == "damage")

    @property
    def armor_buff(self) -> int:
        return sum(b.amount for b in self.effects if b.kind == "armor")

    def buff_label(self, kind: str) -> str:
        """Compact inline tag for a stat's active buffs, e.g. ' [+3, 2 rounds]'.
        Empty string when no buff of that kind is active."""
        relevant = [b for b in self.effects if b.kind == kind]
        if not relevant:
            return ""
        total = sum(b.amount for b in relevant)
        rounds = max(b.rounds_left for b in relevant)
        unit = "round" if rounds == 1 else "rounds"
        return f" [+{total}, {rounds} {unit}]"

    def apply_consumable_effect(self, item) -> str | None:
        """Resolve a consumable's mechanical effect, mutating state. Returns a
        result message if the effect was mechanical, or None if the effect is
        purely narrative (caller should defer to the narrator). Does not remove
        the item from inventory — the caller decides that."""
        effect = item.effect or ""

        def amount_after(prefix: str) -> int:
            try:
                return int(effect[len(prefix):])
            except (ValueError, TypeError):
                return 0

        if effect.startswith("heal_"):
            before = self.hp
            self.hp = min(self.max_hp, self.hp + amount_after("heal_"))
            return f"You use {item.name}. Restored {self.hp - before} HP."

        for prefix in ("harm_", "damage_"):
            if effect.startswith(prefix):
                before = self.hp
                self.hp = max(0, self.hp - amount_after(prefix))
                return f"You use {item.name}. Lost {before - self.hp} HP."

        if effect.startswith("maxhp_"):
            amount = amount_after("maxhp_")
            self.max_hp += amount
            self.hp += amount
            return f"You use {item.name}. Maximum HP increased by {amount}."

        if effect.startswith("buff_damage_"):
            amount = amount_after("buff_damage_")
            self.effects.append(StatusEffect("damage", amount, DEFAULT_BUFF_ROUNDS))
            return f"You use {item.name}. +{amount} damage for {DEFAULT_BUFF_ROUNDS} rounds."

        if effect.startswith("buff_armor_"):
            amount = amount_after("buff_armor_")
            self.effects.append(StatusEffect("armor", amount, DEFAULT_BUFF_ROUNDS))
            return f"You use {item.name}. +{amount} armor for {DEFAULT_BUFF_ROUNDS} rounds."

        return None

    def tick_effects(self):
        """Age everything riding on the player by one combat round, drop what expired,
        and return the HP lost to damage-over-time this round (0 if none)."""
        bleed = sum(e.amount for e in self.effects if e.kind == "dot")
        if bleed:
            self.hp = max(0, self.hp - bleed)
        for e in self.effects:
            e.rounds_left -= 1
        self.effects = [e for e in self.effects if e.rounds_left > 0]
        return bleed

    @property
    def stunned(self) -> bool:
        return any(e.kind == "stun" for e in self.effects)

    @property
    def weakened(self) -> int:
        return sum(e.amount for e in self.effects if e.kind == "weaken")

    def _effects_string(self) -> str:
        if not self.effects:
            return "none"
        return ", ".join(f"{e.name} ({e.rounds_left} rounds)" if e.kind in DEBUFF_KINDS
                         else f"+{e.amount} {e.kind} ({e.rounds_left} rounds)"
                         for e in self.effects)

    def _inventory_string(self) -> str:
        parts = []
        if self.weapons:
            parts.append(f"Weapons: {', '.join(w.name for w in self.weapons)}")
        if self.armor:
            parts.append(f"Armor: {', '.join(a.name for a in self.armor)}")
        if self.consumables:
            parts.append(f"Consumables: {', '.join(f'{c.name} ({c.effect})' for c in self.consumables)}")
        if self.trinkets:
            parts.append(f"Trinkets: {', '.join(t.name for t in self.trinkets)}")
        return " | ".join(parts) if parts else "nothing"

    def npcs_at(self, location: str) -> list[NPCRecord]:
        """NPCs the engine believes are at (or headed to) a location."""
        return [r for r in self.npcs.values() if r.location and r.location == location]


    def connections_from(self, location: str) -> dict[str, str]:
        """Known directional links out of a location ({direction: place})."""
        return self.location_graph.get(location, {})

    def _active_npc_name(self) -> str:
        if self.active_npc and self.active_npc in self.npcs:
            return self.npcs[self.active_npc].label
        return "none"

    def _quests_string(self) -> str:
        active = [q for q in self.quests if q.status == "active"]
        if not active:
            return "none"
        parts = []
        for q in active:
            s = f"[{q.id}] {q.title}: {q.description}"
            if q.stages:
                s += f" (progress: {q.stages[-1]})"
            parts.append(s)
        return " | ".join(parts)

    # ── progression ────────────────────────────────────────────────────────────
    # Cadence. Deliberately slow and small: weeks of play should show a curve you can
    # feel, without turning into a grind or a stat build.
    QUESTS_PER_SKILL = 2   # every 2 finished quests → a named skill or standing
    DAYS_PER_VITALITY = 7  # every 7 days survived → tougher
    VITALITY_BUMP = 5

    def request_advancement(self, reason: str) -> None:
        """Mark that something was earned and needs naming. First one wins until it's
        named — we never queue these up, so a bad run can't dump five at once."""
        if not self.pending_advancement:
            self.pending_advancement = reason
            self.pending_advancement_turn = self.session_turn

    def check_milestones(self) -> None:
        """Engine-side progression triggers. The engine decides WHEN (countable and
        reliable — it can't be talked into it); the narrator decides WHAT it's called.
        Called once per turn after state changes are applied."""
        # Deeds → a skill or a standing, named next turn.
        done = sum(1 for q in self.quests if q.status == "completed")
        if done >= self.advance_marker_quests + self.QUESTS_PER_SKILL:
            self.advance_marker_quests = done
            self.request_advancement("deed")
        # Endurance → vitality. Silent: it needs no name, and the `while` keeps it
        # exact across a multi-day jump (advance_days) instead of granting just one.
        while self.day >= self.advance_marker_day + self.DAYS_PER_VITALITY:
            self.advance_marker_day += self.DAYS_PER_VITALITY
            self.max_hp += self.VITALITY_BUMP
            self.hp = min(self.max_hp, self.hp + self.VITALITY_BUMP)
        # A turned day refills what rest restores.
        self.refresh_charges()
        for c in [c for c in self.conditions if c.heals_day and self.day >= c.heals_day]:
            self.end_condition(c.name)

    def add_advancement(self, kind: str, name: str, description: str = "") -> bool:
        """Record a named advancement and clear the pending request. Ignores kinds we
        don't know and duplicates of something already earned."""
        kind = (kind or "").strip().lower()
        name = (name or "").strip()
        if kind not in ("skill", "reputation", "mark") or not name:
            return False
        if any(a.name.lower() == name.lower() for a in self.advancements):
            self.pending_advancement = None
            return False
        self.advancements.append(Advancement(
            kind=kind, name=name, description=(description or "").strip(),
            earned_turn=self.session_turn, earned_day=self.day,
        ))
        self.pending_advancement = None
        return True

    # A capability tops out here. Small on purpose: this is a story about what you can
    # plausibly do, not a stat build with a ceiling to grind toward.
    MAX_CAPABILITY_LEVEL = 5
    # A level rises at most this often. Without it, one apprenticeship arc mints
    # level 4 in a sitting: a keen model re-sends the grant every good practice
    # scene, and each re-send is a level. The prompt asks for restraint; this is
    # the rule (a guardrail only in a prompt is a suggestion).
    LEVEL_RAISE_COOLDOWN_TURNS = 12

    @staticmethod
    def _pool_for(level: int, drains: bool) -> int:
        """How big a reserve a capability of this level gets. An ENGINE formula: the
        model says whether using it costs something, never how much."""
        return max(0, level) if drains else 0

    def find_capability(self, name: str) -> Capability | None:
        key = (name or "").strip().lower()
        return next((c for c in self.capabilities if c.name.lower() == key), None)

    def grant_capability(self, name: str, description: str = "",
                         drains: bool = False, honor_cooldown: bool = True) -> bool:
        """Establish a capability, or raise one the character already has by a level.

        Never duplicates: the same name twice is the story deepening, not a second
        thing. Refuses an empty name, and a raise inside the cooldown window (a
        model that re-sends the grant every good practice scene would otherwise
        hit the ceiling in one arc). Sheet imports bypass the cooldown - they are
        restoring an earned level, not earning one. Returns False when nothing
        changed, so a caller can tell a real grant from a no-op."""
        name = (name or "").strip()
        if not name:
            return False
        existing = self.find_capability(name)
        if existing is None:
            cap = Capability(
                name=name, level=1, description=(description or "").strip(),
                drains=bool(drains), earned_turn=self.session_turn, earned_day=self.day,
                last_raised_turn=self.session_turn,
            )
            cap.max_charges = self._pool_for(cap.level, cap.drains)
            cap.charges = cap.max_charges
            self.capabilities.append(cap)
            return True
        if existing.level >= self.MAX_CAPABILITY_LEVEL:
            return False
        if (honor_cooldown and self.session_turn - existing.last_raised_turn
                < self.LEVEL_RAISE_COOLDOWN_TURNS):
            return False
        existing.level += 1
        existing.last_raised_turn = self.session_turn
        # A later grant can establish that it costs something even if the first didn't
        # (the fiction found the price); it never quietly takes that back.
        existing.drains = existing.drains or bool(drains)
        if description and not existing.description:
            existing.description = description.strip()
        gained = self._pool_for(existing.level, existing.drains) - existing.max_charges
        existing.max_charges = self._pool_for(existing.level, existing.drains)
        existing.charges = min(existing.max_charges, existing.charges + max(0, gained))
        return True

    # Rumors: enough open at once to feel like a living grapevine, few enough
    # that each can matter. Resolved ones are history and get trimmed.
    MAX_OPEN_RUMORS = 12
    KEEP_RESOLVED_RUMORS = 10

    def open_rumors(self) -> list["Rumor"]:
        return [r for r in self.rumors if r.status == "open"]

    def add_rumor(self, rumor_id: str, text: str, source: str = "") -> bool:
        """Record talk the player heard. Refuses empties, duplicates (same id or
        same claim), and anything past the open cap - the grapevine is finite."""
        rid = (rumor_id or "").strip().lower()
        text = (text or "").strip()
        if not rid or not text or len(self.open_rumors()) >= self.MAX_OPEN_RUMORS:
            return False
        if any(r.id == rid or r.text == text for r in self.rumors):
            return False
        self.rumors.append(Rumor(id=rid, text=text, source=(source or "").strip(),
                                 heard_turn=self.session_turn))
        return True

    def resolve_rumor(self, rumor_id: str, verdict: str, note: str = "") -> bool:
        """Close a rumor the way play decided it. Unknown ids and bad verdicts are
        no-ops; resolved history is trimmed so the ledger can't grow forever."""
        rid = (rumor_id or "").strip().lower()
        if verdict not in ("true", "false"):
            return False
        rumor = next((r for r in self.rumors if r.id == rid and r.status == "open"), None)
        if rumor is None:
            return False
        rumor.status = verdict
        rumor.note = (note or "").strip()
        resolved = [r for r in self.rumors if r.status != "open"]
        for stale in resolved[:-self.KEEP_RESOLVED_RUMORS]:
            self.rumors.remove(stale)
        return True

    # Conditions are meant to be FEW and felt - a laundry list of five ailments
    # reads as bookkeeping, not story - and the cap also stops a looping model
    # from stacking them. The sap is one engine formula, mirrored exactly on end.
    MAX_CONDITIONS = 4
    CONDITION_SAP = 5

    def find_condition(self, name: str) -> Condition | None:
        key = (name or "").strip().lower()
        return next((c for c in self.conditions if c.name.lower() == key), None)

    def add_condition(self, name: str, description: str = "",
                      single_use: bool = False, saps: bool = False) -> bool:
        """Hang a condition on the character. Refuses an empty name, a duplicate
        (the same name again is the story restating it, not a second curse), and
        anything past the cap. A `saps` condition takes its toll immediately;
        the toll is returned when it ends, never lost."""
        name = (name or "").strip()
        if not name or self.find_condition(name) or len(self.conditions) >= self.MAX_CONDITIONS:
            return False
        self.conditions.append(Condition(
            name=name, description=(description or "").strip(),
            single_use=bool(single_use), saps=bool(saps),
            earned_turn=self.session_turn, earned_day=self.day,
        ))
        if saps:
            self.max_hp = max(1, self.max_hp - self.CONDITION_SAP)
            self.hp = max(1, min(self.hp, self.max_hp))
        return True

    def end_condition(self, name: str) -> Condition | None:
        """Spend or lift a condition by name (the model reports WHEN via
        condition_ended; this does the bookkeeping). Unknown names are a no-op.
        Returns the ended condition so the caller can banner it."""
        cond = self.find_condition(name)
        if cond is None:
            return None
        self.conditions.remove(cond)
        if cond.saps:
            self.max_hp += self.CONDITION_SAP
            self.hp = min(self.max_hp, self.hp + self.CONDITION_SAP)
        return cond

    INJURY_DAYS = {"beating": 2, "lethal": 7}

    def injure(self, stakes: str, name: str = "", description: str = "") -> Condition | None:
        """Hang a fight's injury on the character. The engine decides when and for how
        long; the narrator only names it. The same injury again restarts its clock."""
        name = (name or "").strip() or ("Bruised" if stakes == "beating" else "Wounded")
        heals = self.day + self.INJURY_DAYS.get(stakes, 7)
        if not self.find_condition(name):
            self.add_condition(name, description, saps=True)
        cond = self.find_condition(name)
        if cond is not None:
            cond.heals_day = max(cond.heals_day or 0, heals)
        return cond

    def _conditions_string(self) -> str:
        parts = []
        for c in self.conditions:
            tags = [t for t, on in (("one use", c.single_use), ("saps", c.saps)) if on]
            bit = c.name + (f" [{', '.join(tags)}]" if tags else "")
            if c.description:
                bit += f" - {c.description}"
            parts.append(bit)
        return " | ".join(parts)

    def refresh_charges(self) -> None:
        """Top every reserve back up once the day has turned. Keyed on the engine's own
        day counter, so it needs no trust in the model and already covers both a night's
        sleep and a multi-day `advance_days` jump."""
        if self.day == self.charge_marker_day:
            return
        self.charge_marker_day = self.day
        for c in self.capabilities:
            c.charges = c.max_charges

    # ── adjudicated actions (the freeform half of combat) ─────────────────────
    # The model judges the fiction and hands back a tier; combat.py turns it into damage.
    ADJ_ROUNDS = {"minor": 1, "moderate": 2, "major": 3}
    # An enemy has to be genuinely losing before it can be talked into giving up, or a
    # good line would end any fight. Engine decides that from HP, not from the prose.
    SUBMIT_HP_FRACTION = 0.5

    def spend_charge(self, name: str) -> bool:
        """Spend one use of a draining capability. False when it isn't established, has
        no reserve, or is empty. The caller decides what an empty reserve means; in
        combat it fizzles, and in prose the narrator is told what's left."""
        cap = self.find_capability(name)
        if cap is None or not cap.drains:
            return False
        if cap.charges <= 0:
            return False
        cap.charges -= 1
        return True

    def add_effect(self, kind: str, amount: int, rounds: int, label: str = "") -> bool:
        """Put a status effect on the player. Unknown kinds are refused rather than
        carried around doing nothing."""
        if kind not in EFFECT_KINDS or rounds <= 0:
            return False
        self.effects.append(StatusEffect(kind=kind, amount=max(0, amount),
                                         rounds_left=rounds, label=(label or "").strip()))
        return True

    def _capabilities_string(self) -> str:
        if not self.capabilities:
            return "none established"
        parts = []
        for c in self.capabilities:
            bit = f"{c.name} (level {c.level}/{self.MAX_CAPABILITY_LEVEL}"
            if c.drains:
                bit += f", {c.charges}/{c.max_charges} left today"
            parts.append(bit + ")")
        return " | ".join(parts)

    def _advancements_string(self) -> str:
        if not self.advancements:
            return "none yet"
        parts = []
        for kind, label in (("skill", "Skills"), ("reputation", "Reputation"), ("mark", "Marks")):
            got = [a.name for a in self.advancements if a.kind == kind]
            if got:
                shown = got[-6:]  # the sheet keeps all; the per-turn line stays bounded
                extra = f" (+{len(got) - len(shown)} older)" if len(got) > 6 else ""
                parts.append(f"{label}: {', '.join(shown)}{extra}")
        return " | ".join(parts) or "none yet"

    def _standing_string(self) -> str:
        """How the gear fares at full HP, in the encounter words. Thresholds come from
        the seeded simulation in tests/combat.py."""
        score = (list(WEAPON_VALUES).index(self.equipped_weapon.grade)
                 + list(ARMOR_VALUES).index(self.equipped_armor.grade))
        if score < 2:
            return "at full HP, medium is safe, hard is a real risk, deadly means run or be clever"
        if score < 4:
            return "at full HP, hard is usually won, deadly means run or be clever"
        if score < 6:
            return "at full HP, hard is safe, deadly is a gamble"
        return "at full HP, deadly is about an even fight"

    def to_prompt_string(self) -> str:
        time_label = self._time_label()
        clock_minutes = round(self.time_of_day * 60) % (24 * 60)
        conditions_line = ""
        if self.conditions:
            conditions_line = ("\nRIDING ON THEM (conditions - true until ended; weave them "
                               "into the story, and set condition_ended the very turn one is "
                               f"spent, cured, or lifted): {self._conditions_string()}")
        return f"""PLAYER: {self.player.name} | {self.player.background}
WORLD / SETTING: {self.player.setting or DEFAULT_SETTING}
LOCATION: {self.location}
ACTIVE NPC: {self._active_npc_name()}
TIME: {clock_minutes // 60:02d}:{clock_minutes % 60:02d}, {time_label} (day {self.day}, {self.season_label()})
WEATHER: {self.weather or "not established yet"}
HP: {self.hp}/{self.max_hp}
COIN: {self.coin if self.coin is not None else "not tracked yet — when money first matters, establish a fitting purse with coin_delta"}
EQUIPPED: {self.equipped_weapon.label} | armor: {self.equipped_armor.label}
STANDING: {self._standing_string()}
INVENTORY: {self._inventory_string()}
ACTIVE EFFECTS: {self._effects_string()}
EARNED (permanent — let these colour how they act and how people treat them): {self._advancements_string()}
CAN DO (registered special capabilities; ordinary actions need no entry): {self._capabilities_string()}
ACTIVE QUESTS: {self._quests_string()}
PLAYER'S CHOSEN TONE: {self.player.tone or DEFAULT_TONE}
CAMPAIGN NOTES: {self.player.notes or "none"}
TURN: {self.session_turn}{conditions_line}"""


    # A 365-day year in four seasons (spring gets the leap-ish extra day). Real-year
    # pacing works because multi-day passage is already first-class: rests, long
    # travel, a week of lessons, and `advance_days` all move the calendar in jumps.
    SEASONS = ("spring", "summer", "autumn", "winter")
    SEASON_LENGTHS = (92, 91, 91, 91)
    YEAR_DAYS = 365

    def _year_day(self) -> int:
        return (self.day - 1 + self.season_offset) % self.YEAR_DAYS

    def season_index(self) -> int:
        d = self._year_day()
        for i, length in enumerate(self.SEASON_LENGTHS):
            if d < length:
                return i
            d -= length
        return 0

    def season_label(self) -> str:
        """The season as prose would say it: "early spring", "autumn", "late winter"."""
        d = self._year_day()
        for i, length in enumerate(self.SEASON_LENGTHS):
            if d < length:
                name = self.SEASONS[i]
                if d < length // 4:
                    return f"early {name}"
                if d >= length - length // 4:
                    return f"late {name}"
                return name
            d -= length
        return self.SEASONS[0]

    def _time_label(self) -> str:
        h = self.time_of_day
        if 5 <= h < 8:   return "early morning"
        if 8 <= h < 12:  return "morning"
        if 12 <= h < 14: return "midday"
        if 14 <= h < 18: return "afternoon"
        if 18 <= h < 21: return "evening"
        if 21 <= h < 24: return "night"
        return "deep night"
