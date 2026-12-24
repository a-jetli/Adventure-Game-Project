import re
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from game.identity import stable_id_kind, normalize_alias


# Broad safety bounds, not combat balance. Revisit with the combat overhaul.
MAX_COMBAT_STAT = 10_000


class WeaponItem(BaseModel):
    name: str
    damage_range: int = Field(ge=1, le=MAX_COMBAT_STAT)
    description: str = ""


class ArmorItem(BaseModel):
    name: str
    armor_value: int = Field(ge=0, le=MAX_COMBAT_STAT)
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


class PurchaseProposal(BaseModel):
    cost: int = Field(ge=0)
    inventory: InventoryUpdate

    @model_validator(mode="after")
    def requires_received_items(self):
        if any(getattr(self.inventory, n) for n in InventoryUpdate.model_fields if n.endswith("_remove")):
            raise ValueError("a purchase cannot remove inventory")
        if not any(getattr(self.inventory, n) for n in InventoryUpdate.model_fields if n.endswith("_add")):
            raise ValueError("a purchase must include received items")
        return self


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
    id: str = Field(description="Reuse this person's existing engine NPC ID. Do not derive a new ID from their name or use a world-memory entity ID instead.")
    name: str | None = None
    aliases: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(default_factory=list, max_length=12)
    role: str | None = None  # archetype tag (merchant, guard, commoner, ...)
    location: str | None = None  # where they are / declared they'll be next
    disposition_delta: int = 0
    description: str | None = None  # set once, on first meeting
    voice: str | None = None  # set once, on first meeting
    temperament: str | None = None  # one word, inherent leaning; set once, on first meeting
    # A relation between THIS person and another KNOWN person, recorded when the
    # story establishes it: tie_to = the other's exact id, tie_word = one word for
    # the relation as this person holds it (rival, kin, debtor, patron, partner,
    # enemy, old-flame), tie_note = one line of the particulars. Both people must
    # already be registered; never invent a web wholesale. One tie per turn.
    tie_to: str | None = None
    tie_word: str | None = None
    tie_note: str | None = None
    present: bool = True  # are they in the scene this turn

    @field_validator("aliases")
    @classmethod
    def clean_aliases(cls, values):
        cleaned = {}
        for value in values:
            if not value.strip():
                raise ValueError("nickname must not be blank")
            cleaned.setdefault(normalize_alias(value), value.strip())
        return list(cleaned.values())


class EnemyDescriptor(BaseModel):
    """One GROUP of identical enemies. A fight can mix several groups, which is what
    makes target choice a real decision: pair a fragile heavy hitter with a durable
    slow one. difficulty is not decoration: it drives flee odds, how often this enemy
    winds up for a heavy blow, and how readily it breaks and runs."""
    enemy_type: str
    difficulty: Literal["trivial", "easy", "medium", "hard", "deadly"]
    count: int = Field(ge=1)  # The combat engine already caps the spawned total.
    hp: int = Field(ge=1, le=MAX_COMBAT_STAT)
    armor: int = Field(ge=0, le=MAX_COMBAT_STAT)
    damage_range: int = Field(ge=1, le=MAX_COMBAT_STAT)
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
    location: str | None = Field(default=None, description="Final named place the player physically reaches this turn. Required for movement, including move-and-talk and previously known places. Null only when they remain in the same place.")
    location_is_new: bool = False
    location_type: str | None = None  # archetype tag, set when location_is_new
    location_summary: str | None = None  # short gist of the place; tooltip + log header
    from_direction: str | None = None  # how the player travelled here from the last place
    inventory: InventoryUpdate = Field(default_factory=InventoryUpdate)
    purchases: list[PurchaseProposal] = Field(default_factory=list, max_length=8)
    npcs: list[NPCUpdate] = Field(default_factory=list)
    combat_triggered: bool = False
    # One entry per distinct KIND of enemy in the fight. Several entries = a mixed
    # group. Leave empty when combat_triggered is false.
    encounters: list[EnemyDescriptor] = Field(default_factory=list)
    action_type: Literal["none", "short", "medium", "long"] = "none"
    # Set ONLY when the action explicitly waits/rests/sleeps until a label or HH:MM
    # (e.g. "I wait until morning", "we make camp for the night"). Jumps the clock forward
    # to that time of day; otherwise leave null and let action_type advance time normally.
    set_time_of_day: Literal[
        "early morning", "morning", "midday", "afternoon", "evening", "night", "deep night"
    ] | Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")] | None = None
    # Whole DAYS that pass this turn, for waits/rests/travel longer than a single night
    # ("I wait a week" → 7; "455 hours" → 18). Leave 0 for anything inside one day —
    # action_type / set_time_of_day handle the clock. Pair it with set_time_of_day to
    # land on the right time of day at the far end of the jump.
    advance_days: int = Field(default=0, ge=0)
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


    @model_validator(mode="after")
    def purchase_payment_is_not_duplicated(self):
        if self.purchases and self.coin_delta:
            raise ValueError("purchase cost replaces coin_delta; do not charge twice")
        ordinary = {(n, item.name) for n in InventoryUpdate.model_fields if n.endswith("_add")
                    for item in getattr(self.inventory, n)}
        bought = {(n, item.name) for p in self.purchases for n in InventoryUpdate.model_fields
                  if n.endswith("_add") for item in getattr(p.inventory, n)}
        if ordinary & bought:
            raise ValueError("purchased items must not also appear in ordinary additions")
        return self


TemporaryEntityID = Annotated[
    str,
    Field(pattern=r"^new:[a-z0-9][a-z0-9-]{0,63}$"),
]
BoundedText = Annotated[str, Field(min_length=1, max_length=1000)]
ENTITY_ID_KINDS = {"location", "person", "creature", "item", "faction"}
_TEMPORARY_ENTITY_ID = re.compile(r"^new:[a-z0-9][a-z0-9-]{0,63}$")


def _is_entity_reference(value: str) -> bool:
    return bool(_TEMPORARY_ENTITY_ID.fullmatch(value)) or stable_id_kind(value) in ENTITY_ID_KINDS


class EntityProposal(BaseModel):
    """A new world entity. The engine replaces temporary_id with a stable ID."""

    temporary_id: TemporaryEntityID
    kind: Literal["location", "person", "creature", "item", "faction"]
    name: Annotated[str, Field(min_length=1, max_length=160)]
    aliases: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(
        default_factory=list, max_length=12
    )
    parent_ref: Annotated[str, Field(max_length=80)] | None = None

    @field_validator("parent_ref")
    @classmethod
    def parent_must_be_an_entity_reference(cls, value: str | None) -> str | None:
        if value is not None and not _is_entity_reference(value):
            raise ValueError("parent_ref must be a stable or temporary entity ID")
        return value


class AliasProposal(BaseModel):
    """Add names learned for an existing entity without creating another entity."""

    entity_ref: Annotated[str, Field(min_length=1, max_length=80)]
    aliases: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(
        min_length=1, max_length=12
    )

    @field_validator("entity_ref")
    @classmethod
    def entity_must_be_a_reference(cls, value: str) -> str:
        if not _is_entity_reference(value):
            raise ValueError("entity_ref must be a stable or temporary entity ID")
        return value


class FactProposal(BaseModel):
    """Create a fact or change the lifecycle of an existing fact."""

    action: Literal["establish", "reveal", "dispute", "confirm", "end"] = "establish"
    fact_ref: Annotated[str, Field(max_length=80)] | None = None
    subject_ref: Annotated[str, Field(max_length=80)] | None = None
    text: Annotated[str, Field(max_length=1000)] = ""
    visibility: Literal["known", "hinted", "hidden"] = "known"
    due_day: int | None = Field(default=None, ge=1)
    due_time: Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")] | None = None
    expires_at_deadline: bool = False
    end_on_acquisition_ref: str | None = None

    @field_validator("subject_ref")
    @classmethod
    def subject_must_be_an_entity_reference(cls, value: str | None) -> str | None:
        if value is not None and not _is_entity_reference(value):
            raise ValueError("subject_ref must be a stable or temporary entity ID")
        return value

    @field_validator("fact_ref")
    @classmethod
    def fact_must_be_a_stable_id(cls, value: str | None) -> str | None:
        if value is not None and stable_id_kind(value) != "fact":
            raise ValueError("fact_ref must be a stable fact ID")
        return value

    @model_validator(mode="after")
    def action_has_the_right_fields(self):
        if (self.due_day is None) != (self.due_time is None):
            raise ValueError("a deadline needs both day and HH:MM")
        if self.expires_at_deadline and self.due_day is None:
            raise ValueError("expiration requires a deadline")
        if self.end_on_acquisition_ref is not None and not _is_entity_reference(self.end_on_acquisition_ref):
            raise ValueError("acquisition requires an entity reference")
        if self.action != "establish" and (self.due_day is not None or self.expires_at_deadline or self.end_on_acquisition_ref is not None):
            raise ValueError("lifecycle rules belong to a newly established fact")
        if self.action == "establish":
            if self.fact_ref is not None:
                raise ValueError("a new fact cannot already have a stable fact ID")
            if self.subject_ref is None or not self.text.strip():
                raise ValueError("a new fact needs a subject and text")
        else:
            if self.fact_ref is None:
                raise ValueError(f"{self.action} needs a stable fact ID")
            if self.subject_ref is not None:
                raise ValueError(
                    f"{self.action} gets its subject from the existing fact"
                )
            if self.action != "dispute" and self.text.strip():
                raise ValueError(f"{self.action} does not accept replacement text")
        return self


class HookProposal(BaseModel):
    """Open a hook or change one already identified by a stable hook ID."""

    action: Literal["open", "reinforce", "resolve", "abandon"]
    hook_ref: Annotated[str, Field(max_length=80)] | None = None
    title: Annotated[str, Field(max_length=200)] = ""
    summary: Annotated[str, Field(max_length=1000)] = ""
    anchor_ref: Annotated[str, Field(max_length=80)] | None = None
    priority: Annotated[int, Field(ge=0, le=100)] | None = None

    @field_validator("anchor_ref")
    @classmethod
    def anchor_must_be_an_entity_reference(cls, value: str | None) -> str | None:
        if value is not None and not _is_entity_reference(value):
            raise ValueError("anchor_ref must be a stable or temporary entity ID")
        return value

    @model_validator(mode="after")
    def action_has_the_right_reference(self):
        if self.action == "open":
            if self.hook_ref is not None:
                raise ValueError("a new hook cannot already have a stable hook ID")
            if not self.title.strip():
                raise ValueError("a new hook needs a title")
        elif stable_id_kind(self.hook_ref or "") != "hook":
            raise ValueError("an existing hook action needs a stable hook ID")
        return self


class RelationProposal(BaseModel):
    """Create or change one directed relationship between two entities."""

    action: Literal["establish", "dispute", "end"]
    subject_ref: Annotated[str, Field(min_length=1, max_length=80)]
    relation: Annotated[str, Field(min_length=1, max_length=100)]
    object_ref: Annotated[str, Field(min_length=1, max_length=80)]
    note: Annotated[str, Field(max_length=1000)] = ""

    @field_validator("subject_ref", "object_ref")
    @classmethod
    def endpoints_must_be_entity_references(cls, value: str) -> str:
        if not _is_entity_reference(value):
            raise ValueError("relationship endpoints must be stable or temporary entity IDs")
        return value

    @model_validator(mode="after")
    def endpoints_must_differ(self):
        if self.subject_ref == self.object_ref:
            raise ValueError("a relationship cannot point to the same entity")
        return self


class NarratorMemoryProposals(BaseModel):
    """Typed memory changes proposed by one narrator response."""

    new_entities: list[EntityProposal] = Field(default_factory=list, max_length=12)
    aliases: list[AliasProposal] = Field(default_factory=list, max_length=12)
    facts: list[FactProposal] = Field(default_factory=list, max_length=24)
    hooks: list[HookProposal] = Field(default_factory=list, max_length=12)
    relations: list[RelationProposal] = Field(default_factory=list, max_length=12)


class MemoryRequest(BaseModel):
    """One bounded request for campaign memory before final narration."""

    queries: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=4
    )
    entity_ids: list[str] = Field(default_factory=list, max_length=8)
    event_ids: list[str] = Field(default_factory=list, max_length=8)
    arc_ids: list[str] = Field(default_factory=list, max_length=4)
    source_turn_ids: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list, max_length=12
    )
    include_source_excerpts: bool = False
    reason: Annotated[str, Field(max_length=300)] = ""

    @field_validator("entity_ids")
    @classmethod
    def requested_entities_use_stable_ids(cls, values: list[str]) -> list[str]:
        if any(stable_id_kind(value) not in ENTITY_ID_KINDS for value in values):
            raise ValueError("entity_ids must contain stable entity IDs")
        return values

    @field_validator("event_ids")
    @classmethod
    def requested_events_use_stable_ids(cls, values: list[str]) -> list[str]:
        if any(stable_id_kind(value) != "event" for value in values):
            raise ValueError("event_ids must contain stable event IDs")
        return values

    @field_validator("arc_ids")
    @classmethod
    def requested_arcs_use_stable_ids(cls, values: list[str]) -> list[str]:
        if any(stable_id_kind(value) != "arc" for value in values):
            raise ValueError("arc_ids must contain stable arc IDs")
        return values

    @model_validator(mode="after")
    def request_has_a_target(self):
        if not any((
            self.queries, self.entity_ids, self.event_ids, self.arc_ids,
            self.source_turn_ids,
        )):
            raise ValueError("a memory request needs at least one target")
        return self


class LLMResponse(BaseModel):
    mode: Literal["narrate", "request_memory"]
    narrative: str = ""
    state_changes: StateChanges = Field(default_factory=StateChanges)
    memory_proposals: NarratorMemoryProposals = Field(
        default_factory=NarratorMemoryProposals
    )
    context_request: MemoryRequest | None = None

    @model_validator(mode="after")
    def mode_matches_payload(self):
        if self.mode == "request_memory":
            if self.context_request is None:
                raise ValueError("request_memory mode needs context_request")
            if self.narrative.strip():
                raise ValueError("request_memory mode cannot include narration")
            if self.state_changes != StateChanges():
                raise ValueError("request_memory mode cannot change state")
            if self.memory_proposals != NarratorMemoryProposals():
                raise ValueError("request_memory mode cannot propose memory changes")
        else:
            if self.context_request is not None:
                raise ValueError("narrate mode cannot include context_request")
            if not self.narrative.strip():
                raise ValueError("narrate mode needs player-facing narration")
        return self
