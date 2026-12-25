from game import consequences
from game.engine import EngineState
from game.identity import normalize_alias

STANDING = ((-6, "hostile"), (-2, "wary"), (1, "neutral"), (5, "friendly"))
EFFECTS = {"heal": "restores {} health", "harm": "costs {} health", "maxhp": "raises health by {} for good",
           "buff_damage": "+{} damage in the next fight", "buff_armor": "+{} armor in the next fight"}


def standing(score: int) -> str:
    return next((word for top, word in STANDING if score <= top), "loyal")


def effect_label(effect: str) -> str:
    kind, _, amount = effect.rpartition("_")
    return EFFECTS[kind].format(amount) if kind in EFFECTS else ""


def known_places(state: EngineState) -> list[str]:
    places = {state.location, *state.visited_locations, *state.location_descriptions, *state.location_graph}
    for exits in state.location_graph.values():
        places.update(exits.values())
    return sorted(places - {"", "unknown"})


def person_entity(resolve, person) -> str | None:
    return resolve(person.id, "person") or resolve(person.label, "person")


def _people(state: EngineState, notes, resolve) -> list[dict]:
    return [{
        "name": person.label, "aliases": person.aliases, "role": person.role,
        "standing": standing(person.disposition), "looks": person.description, "place": person.location or "",
        "here": person.location == state.location,
        "ties": [f"{tie['word']} of {state.npcs[tie['other_id']].label}" + (f": {tie['note']}" if tie["note"] else "")
                 for tie in person.ties if tie["other_id"] in state.npcs],
        "facts": notes(person_entity(resolve, person)),
    } for person in sorted(state.npcs.values(), key=lambda person: -person.last_seen_turn)]


def _items(state: EngineState) -> list[dict]:
    return ([{"name": item.name, "kind": "weapon", "detail": f"{item.grade} weapon", "text": item.description,
              "equipped": item is state.equipped_weapon} for item in state.weapons]
            + [{"name": item.name, "kind": "armor", "detail": f"{item.grade} armor", "text": item.description,
                "equipped": item is state.equipped_armor} for item in state.armor]
            + [{"name": item.name, "kind": "consumable", "detail": effect_label(item.effect),
                "text": item.description} for item in state.consumables]
            + [{"name": item.name, "kind": "writing" if item.text else "trinket", "detail": "", "text": item.description,
                "writing": item.text} for item in state.trinkets])


def snapshot(state: EngineState, store) -> dict:
    resolve, facts, known, now = store.alias_resolver(), {}, store.known_facts(), consequences.clock(vars(state))
    promises = sorted((fact["due_day"], fact["due_minute"], fact["text"]) for fact in known if fact["due_day"])
    for fact in known:
        facts.setdefault(fact["subject_id"], []).append(
            fact["text"] + (" (disputed)" if fact["status"] == "disputed" else ""))

    def notes(entity_id):
        return facts.pop(entity_id, []) if entity_id else []

    people = _people(state, notes, resolve)
    places = [{"name": place, "text": state.location_descriptions.get(place, ""),
               "kind": state.location_types.get(place, ""), "region": state.place_region.get(place, ""),
               "visited": place in state.visited_locations, "exits": list(state.location_graph.get(place, {}).items()),
               "facts": notes(resolve(place, "location"))} for place in known_places(state)]
    taken = {normalize_alias(name) for name in (
        state.player.name, *(place["name"] for place in places), *(person["name"] for person in people))}
    for person in people:
        person["aliases"] = [alias for alias in person["aliases"] if len(alias) > 2 and normalize_alias(alias) not in taken]
    local = state.local_rumors()
    names = {fact["subject_id"]: fact["subject_name"] for fact in known}
    return {
        "player": {"name": state.player.name, "background": state.player.background,
                   "setting": state.player.setting},
        "hp": state.hp, "max_hp": state.max_hp, "coin": state.coin or 0, "turn": state.session_turn,
        "place": state.location, "region": state.place_region.get(state.location, ""),
        "place_type": state.location_types.get(state.location, ""), "weather": state.weather,
        "day": state.day, "hour": state.time_of_day, "time": state.time_label(), "season": state.season_label(),
        "weapon": state.equipped_weapon.name, "armor": state.equipped_armor.name,
        "effects": state.effects_text(), "people": people, "places": places, "items": _items(state),
        "exits": list(state.exits().items()),
        "quests": [{"title": quest.title, "text": quest.description, "stages": quest.stages, "status": quest.status}
                   for quest in state.quests],
        "promises": [{"text": text, "day": day, "time": f"{minute // 60:02}:{minute % 60:02}", "late": (day, minute) < now}
                     for day, minute, text in promises],
        "rumors": [{"text": rumor.text, "source": rumor.source, "status": rumor.status, "note": rumor.note,
                    "local": rumor in local} for rumor in state.rumors],
        "conditions": [{"name": item.name, "text": item.description, "tags": item.tags, "heals_day": item.heals_day}
                       for item in state.conditions],
        "skills": [{"name": item.name, "text": item.description, "kind": item.kind} for item in state.advancements],
        "capabilities": [{"name": item.name, "text": item.description, "level": item.level,
                          "charges": item.charges, "max_charges": item.max_charges}
                         for item in state.capabilities],
        "lore": [{"name": names[entity_id], "facts": texts} for entity_id, texts in facts.items()],
    }
