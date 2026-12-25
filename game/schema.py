from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from game.identity import normalize_alias


def _compact(schema: dict) -> None:
    schema.pop("title", None)
    for field in schema.get("properties", {}).values():
        field.pop("title", None)
        field.pop("default", None)


class Model(BaseModel):
    model_config = ConfigDict(json_schema_extra=_compact)


def items(**limits):
    return Field(default_factory=list, **limits)


Name = Annotated[str, Field(min_length=1, max_length=160)]
Text = Annotated[str, Field(max_length=1000)]
ClockTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
QuestStatus = Literal["active", "completed", "failed"]


class WeaponItem(Model):
    name: str
    grade: Literal["improvised", "basic", "fine", "superior"]
    description: str = ""


class ArmorItem(Model):
    name: str
    grade: Literal["none", "light", "medium", "heavy"]
    description: str = ""


class ConsumableItem(Model):
    name: str
    effect: str
    description: str = ""


class TrinketItem(Model):
    name: str
    description: str = ""
    text: str = ""


def lost():
    return items(description="Exact names. List a name once for each one lost.")


class InventoryUpdate(Model):
    weapons_add: list[WeaponItem] = items()
    weapons_remove: list[str] = lost()
    armor_add: list[ArmorItem] = items()
    armor_remove: list[str] = lost()
    consumables_add: list[ConsumableItem] = items()
    consumables_remove: list[str] = lost()
    trinkets_add: list[TrinketItem] = items()
    trinkets_remove: list[str] = lost()

    @property
    def receives(self) -> bool:
        return bool(self.weapons_add or self.armor_add or self.consumables_add or self.trinkets_add)


class Quest(Model):
    id: str
    title: str
    description: str
    status: QuestStatus = "active"
    stages: list[str] = items()


class QuestUpdate(Model):
    id: str
    status: QuestStatus | None = None
    stage: str | None = None


class NPCUpdate(Model):
    id: str = Field(description="Reuse this person's existing engine NPC ID. Do not derive a new ID from their "
                                "name or use a world-memory entity ID instead.")
    name: str | None = None
    aliases: list[Name] = items(max_length=12)
    role: str | None = None
    location: str | None = None
    disposition_delta: int = 0
    description: str | None = None
    voice: str | None = None
    temperament: str | None = None
    tie_to: str | None = None
    tie_word: str | None = None
    tie_note: str | None = None
    present: bool = True

    @field_validator("aliases")
    @classmethod
    def clean_aliases(cls, values):
        return list({normalize_alias(value): value.strip() for value in reversed(values) if value.strip()}.values())[::-1]


class EnemyDescriptor(Model):
    name: str
    difficulty: Literal["trivial", "easy", "medium", "hard", "deadly"]
    count: int = Field(ge=1)
    traits: list[Literal["armored", "quick", "brutal", "tough", "skittish", "fearless"]] = items()

    @field_validator("traits")
    @classmethod
    def first_two_traits(cls, traits):
        return list(dict.fromkeys(traits))[:2]


class AdvancementItem(Model):
    kind: Literal["skill", "reputation", "mark"]
    name: str
    description: str = ""


class CapabilityGrant(Model):
    name: str
    description: str = ""
    drains: bool = False


class RumorHeard(Model):
    id: str
    text: str
    source: str = ""


class RumorResolved(Model):
    id: str
    verdict: Literal["true", "false"]
    note: str = ""


class ConditionGrant(Model):
    name: str
    description: str = ""
    single_use: bool = False
    saps: bool = False


class StateChanges(Model):
    location: str | None = Field(default=None, description=(
        "Final named place the player physically reaches this turn. Required for movement, including "
        "move-and-talk and previously known places. Null only when they remain in the same place."))
    location_type: str | None = None
    location_summary: str | None = None
    direction_travelled: str | None = Field(default=None, description=(
        "The way the player went to get to `location`: `north` if they walked north to reach it. One or two words, such "
        "as a compass point, up, down, in, out, or by ferry."))
    region: str | None = Field(default=None, description=(
        "Name of the wider area around `location`, such as a district, valley or deck whose people share customs. "
        "Set it in the opening and whenever the player enters a different one. Never a single building or room."))
    inventory: InventoryUpdate = Field(default_factory=InventoryUpdate)
    npcs: list[NPCUpdate] = items()
    combat_triggered: bool = False
    encounters: list[EnemyDescriptor] = items()
    combat_stakes: Literal["lethal", "beating"] = "lethal"
    allies: list[str] = Field(default_factory=list, max_length=3, description=(
        "NPC card ids of people here who step in on the player's side when combat_triggered is true."))
    action_type: Literal["none", "short", "medium", "long"] = "none"
    set_time_of_day: Literal["early morning", "morning", "midday", "afternoon", "evening", "night",
                             "deep night"] | ClockTime | None = None
    advance_days: int = Field(default=0, ge=0)
    hp_delta: int = 0
    coin_delta: int = 0
    weather: str | None = None
    quest_added: Quest | None = None
    quest_updated: QuestUpdate | None = None
    advancement: AdvancementItem | None = None
    capability: CapabilityGrant | None = None
    capability_used: str | None = None
    rumor_heard: RumorHeard | None = None
    rumor_resolved: RumorResolved | None = None
    condition: ConditionGrant | None = None
    condition_ended: str | None = None


class EntityProposal(Model):
    temporary_id: Annotated[str, Field(pattern=r"^new:[a-z0-9][a-z0-9-]{0,63}$")]
    kind: Literal["location", "person", "creature", "item", "faction"]
    name: Name
    aliases: list[Name] = items(max_length=12)
    parent_ref: str | None = None


class AliasProposal(Model):
    entity_ref: str
    aliases: list[Name] = Field(min_length=1, max_length=12)


class RuleEffect(Model):
    kind: str = Field(json_schema_extra={"enum": [
        "end_fact", "reveal_fact", "establish_fact", "lapse_thread", "end_relation"]})
    ref: str = ""
    text: str = ""
    object_ref: str = ""


class FactRule(Model):
    when: str = Field(json_schema_extra={"enum": ["deadline", "acquired", "fact_ended", "thread_closed", "player_at"]})
    ref: str = ""
    day: int = 0
    time: str = ""
    then: list[RuleEffect] = Field(max_length=3)


class FactProposal(Model):
    action: Literal["establish", "reveal", "dispute", "confirm", "end"] = "establish"
    fact_ref: str | None = None
    subject_ref: str | None = None
    text: Text = ""
    visibility: Literal["known", "hidden"] = "known"
    due_day: int | None = Field(default=None, ge=1)
    due_time: ClockTime | None = None
    consequences: list[FactRule] = items(max_length=2)


class HookProposal(Model):
    action: Literal["open", "reinforce", "resolve", "abandon"]
    hook_ref: str | None = None
    title: Annotated[str, Field(max_length=200)] = ""
    summary: Text = ""
    anchor_ref: str | None = None


class RelationProposal(Model):
    action: Literal["establish", "dispute", "end"]
    subject_ref: str
    relation: Annotated[str, Field(min_length=1, max_length=100)]
    object_ref: str
    note: Text = ""


class MemoryProposals(Model):
    new_entities: list[EntityProposal] = items(max_length=12)
    aliases: list[AliasProposal] = items(max_length=12)
    facts: list[FactProposal] = items(max_length=24)
    hooks: list[HookProposal] = items(max_length=12)
    relations: list[RelationProposal] = items(max_length=12)


class MemoryRequest(Model):
    queries: list[Annotated[str, Field(min_length=1, max_length=200)]] = items(max_length=4)
    entity_ids: list[str] = items(max_length=8)
    source_turn_ids: list[Annotated[int, Field(ge=1)]] = items(max_length=12)
    include_source_excerpts: bool = False


class LLMResponse(Model):
    mode: Literal["narrate", "request_memory"]
    narrative: str = ""
    recap: str = Field(default="", description=(
        "One plain past-tense sentence for the player's journal, under 25 words. Only what the player saw or did "
        "this turn; never anything hidden from them. Empty for request_memory."))
    state_changes: StateChanges = Field(default_factory=StateChanges)
    memory_proposals: MemoryProposals = Field(default_factory=MemoryProposals)
    context_request: MemoryRequest | None = None

    @model_validator(mode="after")
    def mode_matches_payload(self):
        if self.mode == "request_memory" and self.context_request is None:
            raise ValueError("request_memory mode needs context_request")
        if self.mode == "narrate" and not self.narrative.strip():
            raise ValueError("narrate mode needs player-facing narration")
        return self


class ActionAdjudication(Model):
    verdict: Literal["works", "partial", "fizzles", "backfires"]
    intensity: Literal["minor", "moderate", "major"]
    capability_used: str | None = None
    target_id: str | None = None
    effect_kind: Literal["none", "dot", "stun", "weaken", "submit", "yield"] = "none"
    effect_label: str = ""
    narration: str
