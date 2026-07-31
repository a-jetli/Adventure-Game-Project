from pydantic import BaseModel, Field
from typing import Literal


class WeaponItem(BaseModel):
    name: str
    damage_range: int
    description: str = ""


class ArmorItem(BaseModel):
    name: str
    armor_value: int
    description: str = ""


class ConsumableItem(BaseModel):
    name: str
    effect: str  # "heal_20", "buff_damage_5", etc — engine interprets
    description: str = ""


class TrinketItem(BaseModel):
    name: str
    description: str = ""
    # For WRITING the world hands the player (a letter, a notice, a bill, sealed
    # orders): the full written body, composed in the world's own voice and hand.
    # Once written it is ground truth - the player rereads it any time (/read).
    text: str = ""


class InventoryUpdate(BaseModel):
    weapons_add: list[WeaponItem] = Field(default_factory=list)
    weapons_remove: list[str] = Field(default_factory=list)
    armor_add: list[ArmorItem] = Field(default_factory=list)
    armor_remove: list[str] = Field(default_factory=list)
    consumables_add: list[ConsumableItem] = Field(default_factory=list)
    consumables_remove: list[str] = Field(default_factory=list)
    trinkets_add: list[TrinketItem] = Field(default_factory=list)
    trinkets_remove: list[str] = Field(default_factory=list)


class Quest(BaseModel):
    id: str
    title: str
    description: str
    status: Literal["active", "completed", "failed"] = "active"
    stages: list[str] = Field(default_factory=list)


class QuestUpdate(BaseModel):
    id: str
    status: Literal["active", "completed", "failed"] | None = None
    stage: str | None = None


class NPCUpdate(BaseModel):
    id: str  # stable slug — REUSE the existing id if this NPC already exists
    name: str | None = None
    role: str | None = None  # archetype tag (merchant, guard, commoner, ...)
    location: str | None = None  # where they are / declared they'll be next
    disposition_delta: int = 0
    description: str | None = None  # set once, on first meeting
    voice: str | None = None  # set once, on first meeting
    temperament: str | None = None  # one word, inherent leaning; set once, on first meeting
    note: str | None = None  # a durable fact to append (promise, knowledge)
    # A relation between THIS person and another KNOWN person, recorded when the
    # story establishes it: tie_to = the other's exact id, tie_word = one word for
    # the relation as this person holds it (rival, kin, debtor, patron, partner,
    # enemy, old-flame), tie_note = one line of the particulars. Both people must
    # already be registered; never invent a web wholesale. One tie per turn.
    tie_to: str | None = None
    tie_word: str | None = None
    tie_note: str | None = None
    present: bool = True  # are they in the scene this turn


class WorldFactItem(BaseModel):
    text: str
    location: str | None = None  # null = global / world-level fact


class EnemyDescriptor(BaseModel):
    """One GROUP of identical enemies. A fight can mix several groups, which is what
    makes target choice a real decision: pair a fragile heavy hitter with a durable
    slow one. difficulty is not decoration: it drives flee odds, how often this enemy
    winds up for a heavy blow, and how readily it breaks and runs."""
    enemy_type: str
    difficulty: Literal["trivial", "easy", "medium", "hard", "deadly"]
    count: int
    hp: int
    armor: int
    damage_range: int
    # What the player reads on the panel. Give each group a distinct one in a mixed
    # fight ("bandit archer" vs "bandit brute"); falls back to enemy_type.
    name: str | None = None


class AdvancementItem(BaseModel):
    """Names something the player has EARNED. Only ever set this when the engine asks
    for it (it says so in the state block) — never award one unprompted."""
    kind: Literal["skill", "reputation", "mark"]
    name: str          # short and concrete: "Steady hands", "Known on the docks"
    description: str = ""  # one line on how they came by it


class ActionAdjudication(BaseModel):
    """The verdict on one freeform thing a player described doing in a fight: a spell, a
    stunt, a threat, a trick. You are the judge of the FICTION only.

    You never set a number. Not damage, not duration, not a level. You say how well it
    worked and how big it was; the engine turns that into numbers it owns. This is not a
    formality: a number from you would be overridden anyway.
    """
    # Did it work? `fizzles` = nothing happens (untrained, impossible, or the world just
    # doesn't allow it here). `backfires` = it happens TO THE PLAYER instead.
    verdict: Literal["works", "partial", "fizzles", "backfires"]
    # How big, in the fiction's terms. The engine scales this by established capability.
    intensity: Literal["minor", "moderate", "major"]
    # The established capability this draws on, EXACTLY as engine state's CAN DO line
    # names it, or null for something anyone could try (kicking a brazier, a bluff).
    # Naming one the character hasn't established makes the attempt fizzle: the engine
    # checks, so don't invent one to be generous.
    capability_used: str | None = None
    # Which enemy it lands on, by the exact id from the roster. Null for something that
    # hits no one in particular.
    target_id: str | None = None
    # What it leaves on the target beyond damage. "none" for a plain hit.
    #   dot    - it keeps hurting them (burning, bleeding, corroding, leaking)
    #   stun   - they lose their next action (concussed, blinded, systems locked)
    #   weaken - they fight worse (frightened, hobbled, dazzled)
    #   submit - they give up the fight. Only lands on someone already losing; the
    #            engine downgrades it otherwise, so use it freely when it fits.
    effect_kind: Literal["none", "dot", "stun", "weaken", "submit"] = "none"
    # The world's own word for that effect ("burning", "static-locked", "hamstrung").
    # One or two words. The engine runs the mechanic; this is what the player reads.
    effect_label: str = ""
    # One or two sentences narrating what actually happened, in the story's voice. This
    # is printed to the player verbatim, so write it as prose, not as a ruling.
    narration: str


class CapabilityGrant(BaseModel):
    """Something the character has just LEARNED to do, because the fiction showed them
    learning it. Genre-agnostic by design: netrunning, clockwork tinkering, celestial
    navigation, hotwiring, forgery, field surgery, lockpicking, a hedge-witch's workings.
    Set this ONLY when the story earned it (see CAPABILITIES in the system prompt), never
    because the player said they can do something.

    You name it and judge whether it costs something. You never set a level or a number:
    the engine owns those, and re-sending an existing name raises it by one."""
    name: str          # short, concrete, in the world's own words ("ice-breaking")
    description: str = ""   # one line on how they came by it
    # Does using this spend something they must REST to get back? A caster's workings or
    # a deck's ICE-breakers, yes. Being able to read, or pick a lock, no.
    drains: bool = False


class RumorHeard(BaseModel):
    """Talk with legs the player just heard - a warning, gossip, a tale that points
    somewhere. Record only what a player might chase, never every line of chat.
    Keep the claim AS HEARD, teller's slant intact: rumors are not facts, and some
    should prove false, half-true, or twisted when play tests them."""
    id: str            # short kebab id (dock-fees-doubling)
    text: str          # the claim as heard, slant and all
    source: str = ""   # who or where it was heard


class RumorResolved(BaseModel):
    """Set ONLY the turn play genuinely tests a heard rumor - the player checked,
    the event arrived, the liar was caught. Never resolve one untested, and stay
    consistent with everything established."""
    id: str
    verdict: Literal["true", "false"]
    note: str = ""     # one line: what the truth actually was


class ConditionGrant(BaseModel):
    """Something lasting the fiction just hung on the character - not gear, not a
    learned capability, and not permanent (permanent is an advancement): a blessing
    with one use in it, a curse, a fever, a debt-mark, a brand until cleansed. Set it
    only when the story genuinely put it there. The engine carries it back to you in
    state every turn until you end it; you never track it yourself."""
    name: str          # short, in the world's own words ("Weeper's blessing")
    description: str = ""  # one line on what it means / does, read back every turn
    # True when it is SPENT by using it once (the blessing that opens one door).
    single_use: bool = False
    # True when it weakens the body while it rides (a fever, a festering wound).
    # The engine handles the toll; you never set a number.
    saps: bool = False


class StateChanges(BaseModel):
    location: str | None = None
    location_is_new: bool = False
    location_type: str | None = None  # archetype tag, set when location_is_new
    location_summary: str | None = None  # short gist of the place; tooltip + log header
    from_direction: str | None = None  # how the player travelled here from the last place
    inventory: InventoryUpdate = Field(default_factory=InventoryUpdate)
    npcs: list[NPCUpdate] = Field(default_factory=list)
    new_log_needed: bool = False
    combat_triggered: bool = False
    # One entry per distinct KIND of enemy in the fight. Several entries = a mixed
    # group. Leave empty when combat_triggered is false.
    encounters: list[EnemyDescriptor] = Field(default_factory=list)
    action_type: Literal["none", "short", "medium", "long"] = "none"
    # Set ONLY when the action explicitly waits/rests/sleeps until a named time of day
    # (e.g. "I wait until morning", "we make camp for the night"). Jumps the clock forward
    # to that time of day; otherwise leave null and let action_type advance time normally.
    set_time_of_day: Literal[
        "early morning", "morning", "midday", "afternoon", "evening", "night", "deep night"
    ] | None = None
    # Whole DAYS that pass this turn, for waits/rests/travel longer than a single night
    # ("I wait a week" → 7; "455 hours" → 18). Leave 0 for anything inside one day —
    # action_type / set_time_of_day handle the clock. Pair it with set_time_of_day to
    # land on the right time of day at the far end of the jump.
    advance_days: int = 0
    hp_delta: int = 0
    # Money changing hands THIS turn (positive = the player gains). Set it only when
    # coin actually moves — payment, loot, a purse lifted, a toll. 0 otherwise.
    coin_delta: int = 0
    # Current weather as a short plain phrase ("grey drizzle", "high dry heat").
    # Set on arrival somewhere it can be felt, when time jumps, or when it genuinely
    # changes; otherwise leave null (the engine remembers the last value).
    weather: str | None = None
    quest_added: Quest | None = None
    quest_updated: QuestUpdate | None = None
    # Set ONLY when the engine state block says an advancement is owed — it tells you
    # whether it came from a deed or a wound. Name it from what the player has actually
    # been doing. Null every other turn.
    advancement: AdvancementItem | None = None
    # Set ONLY on the turn the fiction actually taught them something (see CAPABILITIES).
    # Null every other turn. Re-send the same name to deepen it a level.
    capability: CapabilityGrant | None = None
    # Talk the player heard this turn worth chasing (see RumorHeard) / a heard rumor
    # play just proved out (see RumorResolved). Null on ordinary turns.
    rumor_heard: RumorHeard | None = None
    rumor_resolved: RumorResolved | None = None
    # Set ONLY on the turn the fiction hangs something lasting-but-not-permanent on
    # the character (see ConditionGrant). Null every other turn.
    condition: ConditionGrant | None = None
    # The exact name of a condition from the RIDING ON THEM state line, the very turn
    # it is spent (a one-use boon used), cured, or lifted. Null otherwise. Never end
    # one silently in prose without setting this.
    condition_ended: str | None = None
    # The established capability the player DREW ON this turn, exactly as CAN DO names
    # it, when they used it outside a fight. Burning a sleeping camp, reading a warded
    # page, jacking a lock open: you narrate the outcome, and this tells the engine to
    # spend one use from their reserve. Null when they used nothing, or when it doesn't
    # drain. Never set it for something they don't have.
    capability_used: str | None = None
    world_facts_add: list[WorldFactItem] = Field(default_factory=list)


class LLMResponse(BaseModel):
    narrative: str
    state_changes: StateChanges


class DirectorManifest(BaseModel):
    """The thread ledger's judgment for one turn, made BEFORE the narrator
    writes. You only judge the fiction; the engine owns every pointer move and
    validates every id — an id it doesn't know is simply ignored."""
    # The ONE running thread this turn engages, or the ONE offered shape the
    # player is clearly starting, by exact id. Null when the turn is about
    # something else — most turns are.
    thread: str | None = None
    # Step ids whose done-when condition the story has now CLEARLY met, judged
    # from what already happened — never from what the player merely announces.
    # Usually empty or one id.
    completed_stages: list[str] = Field(default_factory=list)
    # True only when the player has plainly walked away from the engaged thread
    # or the fiction has killed it (its dies-when line).
    abandoned: bool = False


class WorldDevelopment(BaseModel):
    """One small thing that shifted in the world offscreen, between scenes. Only
    ever advances things that already exist — see the world-director prompt."""
    summary: str  # one-line description of what changed
    world_fact: str | None = None  # a durable consequence to record
    world_fact_location: str | None = None  # place it's tied to (null = global)
    npc_id: str | None = None  # an EXISTING npc this concerns (reuse exact id)
    npc_new_location: str | None = None  # where that npc moved to
    npc_note: str | None = None  # a durable fact to append to that npc
    quest_id: str | None = None  # an EXISTING active quest to nudge
    quest_stage: str | None = None  # present-tense progress line for it


class FrontMove(BaseModel):
    """At most ONE move of the world's slow weather per tick. A front is a threat or
    opportunity with its own agenda, built only from what play has already created.
    The engine enforces the pace (a front moves at most every several turns), the cap
    on live fronts, and the climax; you judge the fiction."""
    action: Literal["open", "advance", "resolve"]
    # kebab id: a NEW one when opening; the EXACT existing one otherwise.
    front_id: str
    title: str = ""     # open only: a short name for the thing in motion
    agenda: str = ""    # open only: what it is moving toward if nobody stops it
    # advance/resolve: the VISIBLE trace this step leaves in the world - something a
    # person standing there could notice (a posted notice, a face gone missing,
    # prices moved, guards doubled). Recorded as a world fact; required to advance.
    sign: str = ""
    sign_location: str | None = None  # place the sign is tied to (null = world-level)


class FactMerge(BaseModel):
    """The compacted rewrite of a ledger's oldest stretch. Fewer lines than you
    were given, nothing invented, no name/place/debt/consequence lost."""
    merged: list[WorldFactItem] = Field(default_factory=list)


class WorldTick(BaseModel):
    developments: list[WorldDevelopment] = Field(default_factory=list)
    # One front move this tick, or null. Most ticks are null.
    front: FrontMove | None = None