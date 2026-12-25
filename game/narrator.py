import json
import re

from game import calls, config
from game.engine import DEFAULT_SETTING, DEFAULT_TONE, EngineState, NPCRecord
from game.identity import normalize_alias
from game.regions import region_prompt
from game.relevance import terms
from game.schema import ActionAdjudication, LLMResponse
from game.session import CampaignContext

LONGEST_INPUT = 20_000
LOOKS_AGAIN_AFTER_TURNS = 25
CARDS_FOR = 8
_LOOKS_CLOSELY = re.compile(
    r"\b(look(s|ing)? (at|over|closely)|study|studies|examine|inspect|describe|looks? like)\b", re.I)
_READS = re.compile(r"\b(read|notice|card|letter|document|memo|notebook|writing|written)\b", re.I)
_HEADING = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+")
_EMPHASIS = re.compile(r"(\*{1,2}|_{1,2})(\S.*?\S|\S)\1")
_DASH = re.compile(r"\s*(?:—|–|--)\s*")

OPENING = (
    "Begin the game in the saved campaign setting, tone, and starting situation. Write the opening scene. "
    "Set location, location_type, location_summary and region, and give the player any starting gear (inventory) "
    "and coin (coin_delta) their background reasonably implies.")
LOOK_UP = (
    "MEMORY RULE:\nThe oldest turns above are shortened to one line each. Choose mode `request_memory` when a detail "
    "missing from them could change this turn, rather than guessing or steering around the gap. Ask with the exact "
    "entity IDs, or put a shortened turn's number in `source_turn_ids` for its full text; use short search queries "
    "only when no ID fits. Leave narrative empty and make no state changes. Otherwise choose `narrate` and set "
    "context_request to null. A record cannot tell you an unplayed future outcome; develop that from the situation.")
NO_LOOK_UP = "Everything on record is above. Choose mode `narrate` and set context_request to null."
CLOSING = """Continue the scene in the saved campaign setting and tone.
Address the whole player input, including its separate actions and questions.
Give substantial scenes room for description, character, and useful developments.
Leave the player's speech and decisions to them. Choose an ending that fits this scene.
Before finalizing state_changes, check the player's physical destination. If this turn takes them into another
room or place, set location to that final named place, even when dialogue is the main focus. Use the known room
name when movement reaches a person whose room is recorded."""
TOO_COSTLY = (
    "MONEY: Your last reply to this input took more than the player has, so it was thrown away. They have exactly {coin}. "
    "A seller or creditor holds firm: show the refusal, or credit, barter or work they would accept, and hand over "
    "nothing unpaid. A loss such as theft takes at most {coin}.")
READING = (
    "For reading or quoting, use the WRITTEN DOCUMENT blocks above. They hold the complete saved text. Do not "
    "reconstruct writing from previous narration or add missing dates. If earlier prose claimed words absent from the "
    "saved text, correct that claim. Preserve the saved wording when an exact reading is requested.")
EARNED = {
    "deed": "EARNED SOMETHING: their deeds have added up to a lasting change. Set `advancement` this turn: kind 'skill' "
            "for something they've genuinely gotten better at, or 'reputation' for how people have started to know "
            "them. Draw it from what THIS player has actually been doing, not a generic perk; keep the name short and "
            "concrete ('Steady hands', 'Known on the docks'). Let it show in the prose without announcing it as a "
            "reward or naming any game mechanic.",
    "wound": "IT COST THEM: they were beaten and lived. Set `advancement` this turn with kind 'mark': a lasting scar, "
             "ache, limp, or fear they carry out of it. Short and concrete ('Wary of deep water', 'A shoulder that "
             "aches in cold'). Work it into the prose as something they notice, never as a reward or a stat.",
}


def tidy_prose(text: str) -> str:
    text = _EMPHASIS.sub(r"\2", _HEADING.sub("", text))
    return re.sub(r"[ \t]{2,}", " ", _DASH.sub(" — ", text))


def rules() -> str:
    return config.prompt("system_prompt.md")


def _system(rules_text: str, player) -> str:
    preferences = {"setting": player.setting or DEFAULT_SETTING, "tone": player.tone or DEFAULT_TONE,
                   "additional_notes": player.notes}
    return f"{rules_text}\n\nCAMPAIGN PREFERENCES\n{json.dumps(preferences, ensure_ascii=False)}"


def _mentioned(person: NPCRecord, player_input: str) -> bool:
    text = normalize_alias(player_input)
    if any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) for name in person.names):
        return True
    words = {word for word in re.findall(r"[a-z0-9]+", person.name.lower()) if len(word) >= 3}
    return bool(words & set(re.findall(r"[a-z0-9]+", text)))


def people_in_focus(state: EngineState, player_input: str) -> list[NPCRecord]:
    active = [state.npcs[state.active_npc]] if state.active_npc in state.npcs else []
    return active + [person for person in state.npcs.values()
                     if person not in active and _mentioned(person, player_input)]


def looks_due(state: EngineState, player_input: str) -> list[NPCRecord]:
    closely = _LOOKS_CLOSELY.search(player_input)
    return [person for person in people_in_focus(state, player_input) if person.description and (
        closely or person.description != person.shown_description
        or state.session_turn - person.last_seen_turn >= LOOKS_AGAIN_AFTER_TURNS)]


def _person_card(person: NPCRecord, state: EngineState, show_looks: bool) -> str:
    npcs = state.npcs
    lines = [f"NPC CARD — {person.label} (id: {person.id}) [{person.role or 'unknown role'}], "
             f"disposition {person.disposition}, last seen turn {person.last_seen_turn}"]
    details = (("known nicknames", ", ".join(person.aliases)), ("whereabouts", person.location),
               ("appearance", person.description if show_looks else ""), ("voice", person.voice),
               ("temperament", person.temperament))
    lines += [f"  {label}: {value}" for label, value in details if value]

    def tie_line(start, tie, other):
        note = f" ({tie['note']})" if tie["note"] else ""
        return f"  tie: {start}{note}; {other.label}'s disposition to the player: {other.disposition}"
    lines += [tie_line(f"{tie['word']} — {npcs[tie['other_id']].label}", tie, npcs[tie["other_id"]])
              for tie in person.ties if tie["other_id"] in npcs]
    lines += [tie_line(f"{other.label} holds them {tie['word']}", tie, other)
              for other in npcs.values() for tie in other.ties if tie["other_id"] == person.id]
    lines += [f"  told the player \"{rumor.text}\", which proved {rumor.status}" for rumor in state.rumors
              if rumor.status != "open" and normalize_alias(rumor.source) in person.names]
    return "\n".join(lines)


def _surroundings(state: EngineState, player_input: str) -> list[str]:
    blocks = []
    if state.exits():
        blocks.append("\n".join(["CONNECTIONS FROM HERE (established layout — stay consistent):",
                                 *(f"- {way} → {place}" for way, place in state.exits().items())]))
    here = sorted(state.people_here(), key=lambda person: -person.last_seen_turn)
    if here:
        lines = [f"- {person.label} (id: {person.id}) [{person.role or 'unknown role'}] (disposition "
                 f"{person.disposition}{f'; {person.temperament}' if person.temperament else ''})"
                 for person in here[:CARDS_FOR]]
        if len(here) > CARDS_FOR:
            lines.append(f"- (and {len(here) - CARDS_FOR} others about)")
        blocks.append("\n".join(["PEOPLE HERE (present at this location):", *lines]))
    due = looks_due(state, player_input)
    blocks += [_person_card(person, state, person in due) for person in people_in_focus(state, player_input)]
    rumors = state.local_rumors()[-8:]
    if rumors:
        blocks.append("\n".join([
            "RUMORS THE PLAYER HAS HEARD (talk, not truth — some are false or twisted; decide a rumor's truth only "
            "when play genuinely tests it, consistent with everything established, and set rumor_resolved that turn):",
            *(f"- [{rumor.id}] {rumor.text}" + (f" (heard from {rumor.source})" if rumor.source else "")
              for rumor in rumors)]))
    return blocks


def _documents(state: EngineState, player_input: str) -> list[str]:
    reading, words = _READS.search(player_input), terms(player_input)
    chosen = [item for item in state.trinkets if item.text
              and (normalize_alias(item.name) in normalize_alias(player_input) or reading)]
    chosen.sort(key=lambda item: not words & terms(item.name))
    return [f"WRITTEN DOCUMENT (full saved text, not a summary):\n{item.name}\n{item.text}\n[end of document]"
            for item in chosen]


def build_messages(rules_text: str, state: EngineState, player_input: str, beat: str,
                   context: CampaignContext, allow_look_up: bool) -> list[dict]:
    history = []
    if context.earlier:
        history.append("EARLIER TURNS, shortened to one line each (turn number | what happened):\n" + context.earlier)
    if context.turns:
        history += ["RECENT TURNS — the source record, oldest first:", *context.turns]
    documents = _documents(state, player_input)
    now = [
        f"ENGINE STATE:\n{state.prompt_text()}", context.identities, context.deadlines, context.news, *documents,
        *_surroundings(state, player_input), context.threads, *context.place,
        f"RETRIEVED MEMORY:\n{context.recalled}" if context.recalled else "",
        region_prompt(state), EARNED.get(state.pending_advancement, ""),
        LOOK_UP if allow_look_up else NO_LOOK_UP,
        context.correction, f"PLAYER INPUT:\n{player_input[:LONGEST_INPUT]}",
        f"THIS TURN IS: {beat}. Follow its entry under KINDS OF MOMENT." if beat else context.pacing,
        CLOSING, READING if documents else "",
    ]
    messages = [{"role": "system", "content": _system(rules_text, state.player)},
                *({"role": "user", "content": text} for text in history)]
    if history and config.supports_cache_marks():
        messages[-1]["content"] = [{"type": "text", "text": history[-1],
                                    "prompt_cache_breakpoint": {"mode": "explicit"}}]
    return [*messages, {"role": "user", "content": "\n\n".join(filter(None, now))}]


def narrate(client, rules_text: str, state: EngineState, player_input: str, *, context: CampaignContext, beat: str = "",
            allow_look_up: bool = False, on_text=None, deadline=None, control=None, timeout=None) -> LLMResponse:
    reply = calls.parse(
        client, beat or "turn", on_text=on_text, control=control, deadline=deadline,
        model=config.MODEL_NARRATIVE, max_completion_tokens=4000, timeout=timeout or config.REQUEST_TIMEOUT_SECONDS,
        messages=build_messages(rules_text, state, player_input, beat, context, allow_look_up),
        response_format=LLMResponse, **config.reasoning_kwargs())
    if reply.mode != "narrate" and not allow_look_up:
        raise calls.UnexpectedAnswer("the narrator asked for a lookup that was not offered")
    reply.narrative = tidy_prose(reply.narrative)
    return reply


def judge_action(client, state: EngineState, action: str, enemies, allies, scene: str) -> ActionAdjudication | None:
    foes = "\n".join(
        f"- {foe.id} | {foe.name} | {foe.hp}/{foe.max_hp} HP | {foe.difficulty}"
        + (f" {', '.join(foe.traits)}" if foe.traits else "")
        + (f" | {', '.join(effect.name for effect in foe.effects)}" if foe.effects else "") for foe in enemies)
    player = state.player
    message = (
        f"THE FIGHT:\nSetting: {player.setting or DEFAULT_SETTING}\nTone: {player.tone or DEFAULT_TONE}\n"
        f"Campaign notes: {player.notes or 'none'}\nPlace: {state.location} | {state.time_label()}"
        + (f" | {state.weather}" if state.weather else "") + f"\nHow it began: {scene}\n\n"
        f"THE PLAYER:\n{player.name}, {player.background or 'no background given'}\nHP {state.hp}/{state.max_hp}\n"
        f"{state.carried_text()}\n\n"
        f"REGISTERED SPECIAL CAPABILITIES (ordinary attempts need no entry):\n{state.capabilities_text()}\n\n"
        f"ENEMIES (use these exact ids for target_id):\n{foes}\n\n"
        + (f"ON THE PLAYER'S SIDE: {', '.join(ally.name for ally in allies)}\n\n" if allies else "") +
        f"WHAT THE PLAYER JUST DESCRIBED DOING:\n{action}\n\nJudge it.")
    try:
        return calls.parse(
            client, "fight", model=config.MODEL_NARRATIVE, max_completion_tokens=600,
            messages=[{"role": "system", "content": config.prompt("adjudicator.md")},
                      {"role": "user", "content": message}],
            response_format=ActionAdjudication, **config.reasoning_kwargs())
    except Exception:
        return None
