from dataclasses import dataclass, field


# How many combat rounds a consumable buff lasts when applied.
DEFAULT_BUFF_ROUNDS = 3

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


@dataclass
class WeaponData:
    name: str
    damage_range: int
    description: str = ""


@dataclass
class ArmorData:
    name: str
    armor_value: int
    description: str = ""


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
    and temperament anchor consistency; facts holds promises/knowledge; location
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
    facts: list[str] = field(default_factory=list)
    # Relations to OTHER registered people, recorded from play only (both ends
    # must already exist - no webs invented wholesale). One-directional on
    # purpose: A owing B is not B owing A; retrieval shows both directions.
    # Each tie: {"other_id": str, "word": str, "note": str}.
    ties: list[dict] = field(default_factory=list)
    last_seen_turn: int = 0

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
class WorldFact:
    """A durable consequence of play. location scopes it to a place; None means
    it's a world-level fact surfaced everywhere."""
    text: str
    location: str | None = None
    turn: int = 0


@dataclass
class Advancement:
    """One permanent thing the player earned by playing. Not an XP grind — the engine
    grants these at milestones it can COUNT (quests finished, days survived, defeats
    lived through), and the narrator names them from what the player has actually been
    doing. Kinds:
      skill      — something they got better at ("Steady hands")
      reputation — how the world knows them ("Known in the Ashfall quarter")
      mark       — what it cost them: a scar, a limp, a fear ("Wary of deep water")
    They colour narration, ride on the character sheet, and travel between campaigns.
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
    """A slow-burning threat or opportunity the world runs BY ITSELF - the world
    tick's long game. Built only from what play has already created (emergent, never
    seeded), it advances in steps while the player is elsewhere, and every advance
    must plant one VISIBLE sign in the world as a world fact - which is the only way
    a front ever reaches the player. No prompt line, no ledger view, no banner: the
    player discovers a front by noticing the world changing, which is the point.
    At FRONT_CLIMAX steps it must come due or abate."""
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


@dataclass
class ThreadState:
    """A running instance of a procedure (a multi-step guidance file under
    prompts/procedures/). The procedure is the SHAPE (learning a skill, an
    investigation); a thread is one live instance of it in this campaign. The
    engine tracks only the mechanics — which steps are done, when it moved —
    and injects the current step's guidance each turn the player touches it.
    The judgment of whether a step finished comes from the manifest call; the
    guidance prose lives in the markdown, editable without touching code."""
    procedure_id: str
    done_stages: list[str] = field(default_factory=list)
    opened_turn: int = 0
    last_advanced_turn: int = 0
    last_engaged_turn: int = 0


@dataclass
class ArcSummary:
    """A SEALED stretch of the story — immutable campaign memory.

    The rolling `synopsis` has a fixed size budget, so folding turns into it forever
    means re-compressing the same text over and over: old detail thins out and
    eventually vanishes (a funnel that leaks). Instead, when the synopsis fills up it
    is sealed into one of these and never rewritten again, and a fresh synopsis starts
    from a short bridge. Sealed arcs stay searchable (recall / `/find`) and are listed
    for the narrator as an index, so the past is RETRIEVED rather than crushed.
    """
    title: str
    text: str
    turn_start: int = 0
    turn_end: int = 0
    day_start: int = 0
    day_end: int = 0


@dataclass
class PlayerCharacter:
    name: str
    background: str
    tone: str
    setting: str = ""  # the world/genre this story lives in; blank = grounded low fantasy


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
    # The world's slow weather (see Front). Advanced only by the world tick,
    # surfaced only through the facts its signs plant. Resolved fronts stay in
    # the list as history (they're few - the cap keeps it so).
    fronts: list[Front] = field(default_factory=list)
    # Talk heard and maybe chased (see Rumor). Open ones ride retrieval; resolved
    # history is trimmed.
    rumors: list[Rumor] = field(default_factory=list)
    effects: list[StatusEffect] = field(default_factory=list)
    visited_locations: list[str] = field(default_factory=list)
    npcs: dict[str, NPCRecord] = field(default_factory=dict)
    world_facts: list[WorldFact] = field(default_factory=list)
    location_types: dict[str, str] = field(default_factory=dict)
    location_graph: dict[str, dict[str, str]] = field(default_factory=dict)
    location_descriptions: dict[str, str] = field(default_factory=dict)  # place -> short gist
    synopsis: str = ""  # evolving "story so far" — durable campaign memory (LLM working memory)
    # Sealed stretches of story the synopsis has already grown past. Append-only —
    # once sealed an arc is never rewritten, so old detail stops being re-compressed.
    arcs: list[ArcSummary] = field(default_factory=list)
    arc_started_turn: int = 0  # turn the CURRENT (unsealed) synopsis stretch began at
    arc_started_day: int = 1   # day the current stretch began on
    journal: list[dict] = field(default_factory=list)  # player-facing diary chapters: {turn,title,text}
    last_chronicle_turn: int = 0  # turn the last journal chapter was triggered at
    last_world_tick_turn: int = 0  # turn the last offscreen world tick was triggered at
    last_consolidation_turn: int = 0  # turn the ledger-compaction job last ran
    session_turn: int = 0
    turns_in_location: int = 0  # consecutive turns spent in the current place
    # ── the turning year ──
    # The engine owns the calendar outright: season derives from the day counter,
    # and the model is never allowed to advance it (the TIME line it reads every
    # turn carries the season, so narrative weather/provisions track it instead).
    # Each campaign starts at a random point in the year (set at new game), so not
    # every story opens in spring. 0 on old saves = they simply started at spring.
    season_offset: int = 0
    # Season index at the last committed turn; -1 = not synced yet. The Director
    # fires ONE quiet "the season has turned" note when this trails the real
    # index, then commit_plan re-syncs it - never a banner, never an announcement.
    last_season_seen: int = -1
    # Turn the last ambient flavor note rode a prompt (the Director rations them
    # hard: one note, a cooldown, and dice - texture must stay scarce to be felt).
    last_flavor_turn: int = 0
    active_npc: str | None = None  # id of the NPC currently in focus
    npc_idle_turns: int = 0
    # ── the Director's state ──
    # Running multi-step threads (see ThreadState / game/director.py).
    threads: list[ThreadState] = field(default_factory=list)
    # Recent picks per content-table section ("character/wants" -> [...]), so the
    # same seed can't come up twice in a row. Bounded (director trims on record).
    table_history: dict[str, list[str]] = field(default_factory=dict)
    # Pacing counters, updated every turn from what actually changed. The engine
    # decides WHEN a pacing note fires from these; the note text is authored
    # markdown. turns_in_location above is the oldest of this family.
    turns_since_new_location: int = 0
    turns_since_new_npc: int = 0
    turns_since_quest_activity: int = 0
    smooth_turns: int = 0  # turns since anything pushed back (a hurt, a fight)
    # place -> last turn the player stood there; how the long-absence note knows
    # a return carries weight.
    location_last_seen: dict[str, int] = field(default_factory=dict)
    # table -> consecutive seeded uses; past the limit the next one is left to
    # the model free-form, so authored seeds stay a flavour, not a mold.
    seed_streaks: dict[str, int] = field(default_factory=dict)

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
        """Jump the clock *forward* to the start of a named time of day (waiting until
        morning, sleeping through to night). No-op for an unknown label."""
        target = self._LABEL_START_HOUR.get((label or "").strip().lower())
        if target is None:
            return
        delta = (target - self.time_of_day) % 24.0   # always move forward to next occurrence
        t = self.time_of_day + delta
        if t >= 24.0:
            self.day += 1   # slept/waited through midnight
        self.time_of_day = t % 24.0

    def apply_state_changes(self, changes):
        # Track how long the player's been parked in one place, so the loop-breaker
        # can fire when a scene starts to stagnate. A genuine move resets it.
        if changes.location and changes.location != self.location:
            self.turns_in_location = 1
        else:
            self.turns_in_location += 1
        # Pacing counters (see the Director). Each one answers "how long since the
        # world last did X", read by the engine to decide when a pacing note fires.
        # Computed up front, before the loops below mutate what they're measured
        # against (a new NPC id must be judged against the registry as it stood).
        self.turns_since_new_location = 0 if (changes.location and changes.location_is_new) \
            else self.turns_since_new_location + 1
        newly_met = any(u.id not in self.npcs for u in changes.npcs)
        self.turns_since_new_npc = 0 if newly_met else self.turns_since_new_npc + 1
        self.turns_since_quest_activity = 0 if (changes.quest_added or changes.quest_updated) \
            else self.turns_since_quest_activity + 1
        self.smooth_turns = 0 if (changes.hp_delta < 0 or changes.combat_triggered) \
            else self.smooth_turns + 1
        if changes.location:
            prev_location = self.location
            self.location = changes.location
            self.active_npc = None
            self.npc_idle_turns = 0
            if changes.location_is_new:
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
        for w in inv.weapons_add:
            weapon = WeaponData(name=w.name, damage_range=w.damage_range, description=w.description)
            self.weapons.append(weapon)
            # auto-equip if better than current
            if weapon.damage_range > self.equipped_weapon.damage_range:
                self.equipped_weapon = weapon
        self.weapons = [w for w in self.weapons if w.name not in inv.weapons_remove]

        for a in inv.armor_add:
            armor = ArmorData(name=a.name, armor_value=a.armor_value, description=a.description)
            self.armor.append(armor)
            if armor.armor_value > self.equipped_armor.armor_value:
                self.equipped_armor = armor
        self.armor = [a for a in self.armor if a.name not in inv.armor_remove]

        for c in inv.consumables_add:
            self.consumables.append(ConsumableData(name=c.name, effect=c.effect, description=c.description))
        self.consumables = [c for c in self.consumables if c.name not in inv.consumables_remove]

        for t in inv.trinkets_add:
            self.trinkets.append(TrinketData(name=t.name, description=t.description,
                                             text=getattr(t, "text", "") or ""))
        self.trinkets = [t for t in self.trinkets if t.name not in inv.trinkets_remove]

        # Add or update each NPC. The model refers to an NPC by a fixed id; we look
        # that id up (creating the record if it's new), fill in any fields it sent,
        # and add any new fact to keep. We stamp last_seen_turn on every NPC named
        # this turn.
        for upd in changes.npcs:
            rec = self.npcs.get(upd.id)
            if rec is None:
                rec = NPCRecord(id=upd.id, name=_clean_npc_name(upd.name, upd.id))
                self.npcs[upd.id] = rec
            clean_name = _clean_npc_name(upd.name, upd.id)
            if clean_name:
                rec.name = clean_name
            if upd.role:
                rec.role = upd.role
            if upd.location is not None:
                rec.location = upd.location
            if upd.description:
                rec.description = upd.description
            if upd.voice:
                rec.voice = upd.voice
            if upd.temperament:
                rec.temperament = upd.temperament.strip()
            if upd.disposition_delta:
                rec.disposition += upd.disposition_delta
            if upd.note and upd.note not in rec.facts:
                rec.facts.append(upd.note)
            # A tie between two KNOWN people. Both ends must already exist (the
            # emergent rule: relations are recorded from play, never asserted
            # into a web), no self-ties, and the same pair+word updates in place.
            tie_to = (upd.tie_to or "").strip()
            tie_word = (upd.tie_word or "").strip().lower()
            if (tie_to and tie_word and tie_to != upd.id and tie_to in self.npcs
                    and len(rec.ties) < 6):
                existing_tie = next((t for t in rec.ties
                                     if t["other_id"] == tie_to and t["word"] == tie_word),
                                    None)
                note = (upd.tie_note or "").strip()
                if existing_tie is None:
                    rec.ties.append({"other_id": tie_to, "word": tie_word, "note": note})
                elif note:
                    existing_tie["note"] = note
            rec.last_seen_turn = self.session_turn

        for wf in changes.world_facts_add:
            if not any(f.text == wf.text and f.location == wf.location for f in self.world_facts):
                self.world_facts.append(WorldFact(text=wf.text, location=wf.location, turn=self.session_turn))

        if changes.hp_delta:
            self.hp = max(0, min(self.max_hp, self.hp + changes.hp_delta))

        if changes.coin_delta:
            self.coin = max(0, (self.coin or 0) + changes.coin_delta)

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
        if changes.advance_days > 0:
            self.day += changes.advance_days
            target = self._LABEL_START_HOUR.get((changes.set_time_of_day or "").strip().lower())
            if target is not None:
                self.time_of_day = target
        # A named wait/rest target is authoritative; otherwise advance by the action's pace.
        elif getattr(changes, "set_time_of_day", None):
            self.set_time_to_label(changes.set_time_of_day)
        else:
            self.advance_time(changes.action_type)
        self.session_turn += 1
        if self.location and self.location != "unknown":
            self.location_last_seen[self.location] = self.session_turn

        present = [u.id for u in changes.npcs if u.present]
        if present:
            self.active_npc = present[-1]
            self.npc_idle_turns = 0
        elif self.active_npc:
            self.npc_idle_turns += 1
            if self.npc_idle_turns >= 2:
                self.active_npc = None
                self.npc_idle_turns = 0

        # Progression last: the turn's quests/days are settled by now, and a milestone
        # tripped here gets named on the NEXT turn (see pending_advancement).
        self.check_milestones()
        # Don't let a model that ignores the naming request nag forever — after a few
        # turns take the credit off the board rather than keep asking.
        if (self.pending_advancement
                and self.session_turn - self.pending_advancement_turn > 5):
            self.pending_advancement = None

    def apply_character_sheet(self, sheet: dict):
        """Start this state from an imported character sheet (a parsed dict from
        `logs.parse_character_sheet`): vitality, purse, and gear, honoring the
        sheet's equipped picks. Identity fields (name/background/tone) live on
        PlayerCharacter and are applied at creation, and nothing of the old
        world comes along — a new campaign starts clean."""
        if sheet.get("max_hp"):
            self.max_hp = self.hp = max(1, int(sheet["max_hp"]))
        if sheet.get("coin") is not None:
            self.coin = max(0, int(sheet["coin"]))
        self.weapons = [WeaponData(w["name"], max(1, int(w["damage_range"])),
                                   w.get("description", ""))
                        for w in sheet.get("weapons", [])]
        self.armor = [ArmorData(a["name"], max(0, int(a["armor_value"])),
                                a.get("description", ""))
                      for a in sheet.get("armor", [])]
        self.consumables = [ConsumableData(c["name"], c.get("effect", ""),
                                           c.get("description", ""))
                            for c in sheet.get("consumables", [])]
        self.trinkets = [TrinketData(t["name"], t.get("description", ""))
                         for t in sheet.get("trinkets", [])]
        # What they earned travels with them — the same reason gear and purse do. The
        # world is left behind; the character is not.
        for a in sheet.get("advancements", []):
            self.add_advancement(a.get("kind", ""), a.get("name", ""),
                                 a.get("description", ""))
        self.pending_advancement = None
        # What they learned to do travels too. Re-granting up to the sheet's level keeps
        # the engine's formula the only thing that sizes the reserve, so a hand-edited
        # sheet can't hand itself a bigger pool than its level earns.
        for c in sheet.get("capabilities", []):
            for _ in range(max(1, int(c.get("level", 1) or 1))):
                self.grant_capability(c.get("name", ""), c.get("description", ""),
                                      bool(c.get("drains", False)),
                                      honor_cooldown=False)

        def pick(items, wanted, best):
            for it in items:
                if wanted and it.name.lower() == (wanted or "").lower():
                    return it
            return max(items, key=best) if items else None

        w = pick(self.weapons, sheet.get("equipped_weapon"), lambda i: i.damage_range)
        if w:
            self.equipped_weapon = w
        a = pick(self.armor, sheet.get("equipped_armor"), lambda i: i.armor_value)
        if a:
            self.equipped_armor = a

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

    def relevant_world_facts(self, location: str, include_all_below: int = 30,
                             scoped_cap: int = 12) -> list[WorldFact]:
        """World facts to surface as ground truth, newest first. While the ledger
        is small (≤ include_all_below), return ALL of it — a fact tied to a place
        you've left is still true and the model must not contradict it. Only once
        the ledger grows large do we fall back to scoping (this location + global),
        capped at scoped_cap so the prompt never floods."""
        if len(self.world_facts) <= include_all_below:
            return list(reversed(self.world_facts))
        relevant = [f for f in self.world_facts if f.location is None or f.location == location]
        return list(reversed(relevant))[:scoped_cap]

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

    # Fronts: few, slow, and engine-paced - a front that moves every tick is just
    # a plot; one that moves every ten-plus turns is weather. All three numbers
    # are enforced in apply (the tick model is merely told them).
    MAX_FRONTS = 3               # live at once
    FRONT_COOLDOWN_TURNS = 10    # a front may move at most this often
    FRONT_CLIMAX = 4             # steps; at this many it must come due or abate

    def live_fronts(self) -> list["Front"]:
        return [f for f in self.fronts if not f.resolved]

    def find_front(self, front_id: str) -> "Front | None":
        key = (front_id or "").strip().lower()
        return next((f for f in self.fronts if f.id == key), None)

    # ── consolidation (ledger compaction) ──
    # Applied only when it genuinely shrinks the batch, or nothing changes: a
    # compaction that loses ground truth is worse than a long ledger.

    def apply_fact_consolidation(self, batch_size: int, merged: list) -> bool:
        """Replace the OLDEST batch_size world facts with the merged rewrite
        (each item carrying .text/.location). Refused unless the result is
        strictly smaller and non-empty. Merged lines keep the batch's oldest
        turn stamp - they are still the deep past."""
        if not merged or batch_size <= 0 or len(merged) >= batch_size \
                or len(self.world_facts) < batch_size:
            return False
        oldest_turn = self.world_facts[0].turn
        keep = self.world_facts[batch_size:]
        new = [WorldFact(text=(m.text or "").strip(),
                         location=(m.location or None), turn=oldest_turn)
               for m in merged if (m.text or "").strip()]
        if not new or len(new) >= batch_size:
            return False
        self.world_facts = new + keep
        return True

    def apply_npc_consolidation(self, npc_id: str, batch_size: int,
                                merged: list[str]) -> bool:
        """Same contract for one NPC's oldest notes."""
        rec = self.npcs.get(npc_id)
        merged = [m.strip() for m in merged if (m or "").strip()]
        if (rec is None or not merged or batch_size <= 0
                or len(merged) >= batch_size or len(rec.facts) < batch_size):
            return False
        rec.facts = merged + rec.facts[batch_size:]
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
    # The model judges the fiction and hands back a tier. These turn a tier into the
    # numbers, which stay the engine's. Tunable; measure before trusting.
    ADJ_BASE = {"minor": 3, "moderate": 6, "major": 10}
    ADJ_PER_LEVEL = 2          # a practised capability hits harder than a lucky stunt
    ADJ_ROUNDS = {"minor": 1, "moderate": 2, "major": 3}
    ADJ_VERDICT_SCALE = {"works": 1.0, "partial": 0.5, "fizzles": 0.0, "backfires": 1.0}
    # An enemy has to be genuinely losing before it can be talked into giving up, or a
    # good line would end any fight. Engine decides that from HP, not from the prose.
    SUBMIT_HP_FRACTION = 0.5

    def adjudicated_magnitude(self, intensity: str, verdict: str, level: int) -> int:
        """Tier + established capability level → damage. The one place a described
        action becomes a number, and the model never gets a say in it."""
        base = self.ADJ_BASE.get(intensity, self.ADJ_BASE["moderate"])
        raw = (base + self.ADJ_PER_LEVEL * max(0, level)) * self.ADJ_VERDICT_SCALE.get(verdict, 0.0)
        return max(0, int(raw))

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

    def _arcs_index_string(self) -> str:
        """A compact table of contents for the sealed past. The arcs' full text is NOT
        injected — retrieval surfaces the relevant one — so this stays cheap however
        long the campaign runs; it just tells the narrator what shape the past has.
        Past a dozen chapters even the index is capped: the deep past stays reachable
        through recall and /find, it just stops spending prompt every turn."""
        if not self.arcs:
            return ""
        shown = self.arcs[-12:]
        older = len(self.arcs) - len(shown)
        prefix = f"({older} older chapters, reachable by memory) | " if older else ""
        return prefix + " | ".join(
            f"{i}. {a.title} (turns {a.turn_start}-{a.turn_end}, days {a.day_start}-{a.day_end})"
            for i, a in enumerate(shown, older + 1)
        )

    def to_prompt_string(self) -> str:
        time_label = self._time_label()
        arcs_index = self._arcs_index_string()
        arcs_line = f"\nEARLIER CHAPTERS: {arcs_index}" if arcs_index else ""
        conditions_line = ""
        if self.conditions:
            conditions_line = ("\nRIDING ON THEM (conditions - true until ended; weave them "
                               "into the story, and set condition_ended the very turn one is "
                               f"spent, cured, or lifted): {self._conditions_string()}")
        threads_line = ""
        if self.threads:
            names = " | ".join(t.procedure_id.replace("-", " ") for t in self.threads)
            threads_line = ("\nOPEN THREADS (longer undertakings in progress — keep them "
                            f"alive in the world, step guidance arrives when one is touched): {names}")
        return f"""PLAYER: {self.player.name} | {self.player.background}
WORLD / SETTING: {self.player.setting or "default — grounded low-to-mid fantasy"}
LOCATION: {self.location}
ACTIVE NPC: {self._active_npc_name()}
TIME: {time_label} (day {self.day}, {self.season_label()})
WEATHER: {self.weather or "not established yet"}
HP: {self.hp}/{self.max_hp}
COIN: {self.coin if self.coin is not None else "not tracked yet — when money first matters, establish a fitting purse with coin_delta"}
EQUIPPED: {self.equipped_weapon.name} (1-{self.equipped_weapon.damage_range} dmg) | {self.equipped_armor.name} ({self.equipped_armor.armor_value} armor)
INVENTORY: {self._inventory_string()}
ACTIVE EFFECTS: {self._effects_string()}
EARNED (permanent — let these colour how they act and how people treat them): {self._advancements_string()}
CAN DO (established by the story; what they may credibly attempt, and anything not here they cannot): {self._capabilities_string()}
ACTIVE QUESTS: {self._quests_string()}
PLAYER'S CHOSEN TONE: {self.player.tone}
TURN: {self.session_turn}{conditions_line}{threads_line}{arcs_line}"""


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