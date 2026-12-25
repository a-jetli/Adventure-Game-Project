import re
import traceback
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, replace

from game import config, consequences, recall, relevance, world
from game.encounters import GEAR
from game.engine import EngineState, state_to_dict
from game.identity import normalize_alias
from game.memory import CampaignStore, NO_LOCATION, name_index, find_mentions

CHARACTERS_PER_TOKEN = 3.6
HISTORY_LIMIT = 180_000 * CHARACTERS_PER_TOKEN
HISTORY_KEEP = 120_000 * CHARACTERS_PER_TOKEN


@dataclass(frozen=True)
class CampaignContext:
    earlier: str = ""
    turns: tuple[str, ...] = ()
    identities: str = ""
    deadlines: str = ""
    news: str = ""
    threads: str = ""
    place: tuple[str, ...] = ()
    recalled: str = ""
    pacing: str = ""
    correction: str = ""

    def with_turn(self, text: str) -> "CampaignContext":
        return replace(self, turns=(*self.turns, text))


def shorten_history(turns) -> tuple[str, tuple[str, ...]]:
    texts = [turn.prompt_text() for turn in turns]
    start = size = 0
    for text in texts:
        size += len(text)
        if size > HISTORY_LIMIT:
            while size > HISTORY_KEEP:
                size -= len(texts[start])
                start += 1
    recaps = [f"- {turn.id} | {turn.recap or turn.narrative[:200]}" for turn in turns[:start]]
    return "\n".join(recaps), tuple(texts[start:])


def _held_items(state: EngineState) -> list[str]:
    return [item.name for group in GEAR for item in getattr(state, group)
            if item.name and item.name.casefold() not in {"fists", "none"}]


def _known_entities(state: EngineState) -> list[tuple[str, str, tuple[str, ...]]]:
    places = {state.location, *state.visited_locations, *state.location_descriptions,
              *(person.location for person in state.npcs.values() if person.location)}
    for here, exits in state.location_graph.items():
        places.update((here, *exits.values()))
    return ([("location", name, ()) for name in sorted(places) if normalize_alias(name) not in NO_LOCATION]
            + [("person", person.label, (person.id, *person.aliases)) for person in state.npcs.values()]
            + [("item", name, ()) for name in _held_items(state)])


def _identities_text(state: EngineState, identities: dict) -> str:
    places = [*state.exits().values(), *state.visited_locations[-5:]]
    people = [person.label for person in state.people_here()]
    if state.active_npc in state.npcs:
        people.append(state.npcs[state.active_npc].label)
    named = ([("location", name) for name in places] + [("person", name) for name in people]
             + [("item", name) for name in _held_items(state)])
    lines = dict.fromkeys(f"- {name} [{identities[(kind, normalize_alias(name))]}]" for kind, name in named
                          if (kind, normalize_alias(name)) in identities)
    return "\n".join(["STABLE MEMORY IDS FOR CURRENT ENGINE STATE:", *lines]) if lines else ""


class GameSession:
    def __init__(self, state: EngineState, store: CampaignStore, client):
        self.state = state
        self.store = store
        self.client = client
        self._reviewer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="world")
        self._review: tuple[world.Review, Future] | None = None

    def save(self) -> None:
        self.store.save_state(state_to_dict(self.state), self.state.player.name, self.state.session_turn)

    def record_turn(self, *, player_input: str, response, state_before: dict, combat: dict | None = None,
                    aftermath: str = "", proposed=None) -> None:
        self.store.commit_turn(
            state_data=state_to_dict(self.state), state_before=state_before, player_input=player_input,
            narrative=response.narrative, state_changes=response.state_changes.model_dump(mode="json"),
            combat=combat, aftermath=aftermath, recap=response.recap,
            proposed=proposed or response.memory_proposals)
        if config.WORLD_REVIEWS and self.state.session_turn % world.REVIEW_INTERVAL == 0:
            self._start_review()

    def _start_review(self) -> None:
        try:
            if self._review is None and (review := world.plan_review(self.store)):
                self._review = review, self._reviewer.submit(world.ask, self.client, review, config.MODEL_SUMMARY)
        except Exception:
            traceback.print_exc()

    def finish_review(self) -> None:
        if self._review and self._review[1].done():
            (review, answer), self._review = self._review, None
            try:
                world.apply_review(self.store, review, answer.result())
            except (CancelledError, Exception):
                traceback.print_exc()

    def context(self, player_input: str = "", looked_up: str = "") -> CampaignContext:
        state = self.state
        identities = self.store.ensure_entities(_known_entities(state))
        held = [identities[("item", normalize_alias(name))] for name in _held_items(state)
                if ("item", normalize_alias(name)) in identities]
        here = identities.get(("location", normalize_alias(state.location)))
        earlier, turns = shorten_history(self.store.turns())
        with self.store.connect() as db:
            local = recall.local_world(db, here) if here else None
            named = find_mentions(player_input, name_index(db))
            for way, place in state.exits().items():
                target = identities.get(("location", normalize_alias(place)))
                if target and way not in {"in", "on", "to"} and re.search(
                        rf"(?<!\w){re.escape(way)}(?!\w)", player_input, re.I):
                    named.append(target)
            named = list(dict.fromkeys(named))
            company = [entity.id for entity in local.present if entity.id not in held] if local else []
            recalled = "\n\n".join(filter(None, (
                looked_up, recall.linked_memory(db, named),
                recall.carried_memory(db, [*named, *company], [item for item in held if item not in named]))))
            threads = recall.open_threads(db)
            if local:
                local = self._relevant(db, local, identities, player_input, named, held, threads + recalled)
            return CampaignContext(
                earlier=earlier, turns=turns, identities=_identities_text(state, identities),
                deadlines=recall.deadlines(db, consequences.clock(vars(state))),
                news=recall.news(db, state), threads=threads,
                place=tuple(local.blocks(identities.values())) if local else (), recalled=recalled,
                pacing=recall.pacing(db, state.session_turn))

    def _relevant(self, db, local, identities, player_input, named, held, already_shown):
        active = self.state.npcs.get(self.state.active_npc)
        active_id = active and identities.get(("person", normalize_alias(active.label)))
        linked = recall.tied_facts(db, dict.fromkeys(filter(None, (active_id, *named))))
        return relevance.most_relevant(local, (*linked, *recall.tied_facts(db, held)), relevance.Scene(
            turn=self.state.session_turn, words=frozenset(relevance.terms(player_input)), named=frozenset(named),
            nearby=frozenset(entity.id for entity in (*local.present, *local.ancestors)),
            focus=frozenset(filter(None, (local.location.id, active_id, *held, *(fact.subject_id for fact in linked))))),
            already_shown)

    def look_up(self, request) -> str:
        resolve = self.store.alias_resolver()
        writing = [f"{item.name}, complete saved text:\n{item.text}" for item in self.state.trinkets
                   if item.text and resolve(item.name, "item") in request.entity_ids]
        with self.store.connect() as db:
            return "\n\n".join([recall.lookup(db, request), *writing])

    def close(self) -> None:
        self._reviewer.shutdown(wait=False, cancel_futures=True)
        self.finish_review()
