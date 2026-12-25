"""Ownership boundary for one live campaign."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace

from game import config, relevance, world
from game.engine import EngineState
from game.identity import normalize_alias
from game.memory import (
    _terms,
    ArcRefreshCandidate,
    CampaignStore,
    CompactionWorker,
    PreparedNarratorMemory,
    compact_candidate,
    format_recent_transcript,
    refresh_arc_candidate,
)
from game.packet import (
    INPUT_CEILING,
    estimate_tokens,
    format_document,
    format_local_world,
    format_relevant_quests,
    format_story_pacing,
)
from game.schema import NarratorMemoryProposals
from game.stats import RetrievalRecord


def _held_item_names(state: EngineState) -> list[str]:
    items = [*state.weapons, *state.armor, *state.consumables, *state.trinkets]
    return [item.name for item in items
            if item.name and item.name.casefold() not in {"fists", "none"}]


def _state_entity_records(state: EngineState) -> list[tuple[str, str, tuple[str, ...]]]:
    places = {state.location, *state.visited_locations}
    places.update(state.location_descriptions)
    for source, connections in state.location_graph.items():
        places.add(source)
        places.update(connections.values())
    places.update(npc.location for npc in state.npcs.values() if npc.location)
    records = [("location", name, ()) for name in sorted(places)
               if name and normalize_alias(name) != "unknown"]
    records.extend(
        ("person", npc.name, (npc.id, *npc.aliases))
        for npc in state.npcs.values() if npc.name
    )
    records.extend(("item", name, ()) for name in _held_item_names(state))
    return records


def _format_state_entity_ids(state: EngineState, identities: dict) -> str:
    names: list[tuple[str, str]] = []

    def add(kind: str, name: str | None) -> None:
        if not name:
            return
        entity_id = identities.get((kind, normalize_alias(name)))
        if entity_id and (name, entity_id) not in names:
            names.append((name, entity_id))

    add("location", state.location)
    for destination in state.connections_from(state.location).values():
        add("location", destination)
    for name in state.visited_locations[-5:]:
        add("location", name)
    for npc in state.npcs_at(state.location):
        add("person", npc.name)
    if state.active_npc and state.active_npc in state.npcs:
        add("person", state.npcs[state.active_npc].name)
    for name in _held_item_names(state):
        add("item", name)
    if not names:
        return ""
    return (
        "STABLE MEMORY IDS FOR CURRENT ENGINE STATE:\n"
        + "\n".join(f"- {name} [{entity_id}]" for name, entity_id in names)
    )


@dataclass(frozen=True)
class CampaignContext:
    """Everything a narrator prompt draws from stored memory, still untrimmed.

    The packet builder decides what fits; this only decides what exists. Blocks
    stay separate so a budget can drop a whole one instead of cutting a list in
    half.
    """

    index: tuple[str, ...] = ()
    transcript: tuple[str, ...] = ()
    world: tuple[str, ...] = ()
    retrieved: str = ""
    pacing: str = ""

    def with_turn(self, block: str) -> "CampaignContext":
        """Add the turn just played, for a follow-up call inside the same turn."""
        if not block.strip():
            return self
        return replace(self, transcript=self.transcript + (block,))


def _state_delta(before: dict, after: dict) -> dict:
    """Record each accepted top-level state change without duplicating the snapshot."""
    return {
        key: {"before": before.get(key), "after": after.get(key)}
        for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key)
    }


class GameSession:
    """Owns live engine state, persistence, and background memory application."""

    def __init__(self, state: EngineState, store: CampaignStore, client, model: str,
                 serialize_state, session_stats=None):
        self.state = state
        self.store = store
        self._serialize_state = serialize_state
        self._session_stats = session_stats
        self.summary_model = model
        self._background_messages: list[str] = []
        self.store.recover_interrupted_jobs()
        self._reviews_enabled = client is not None and config.WORLD_REVIEWS

        def run_job(candidate):
            if isinstance(candidate, world.WorldReviewCandidate):
                run = world.propose_world_review
            elif isinstance(candidate, ArcRefreshCandidate):
                run = refresh_arc_candidate
            else:
                run = compact_candidate
            return run(client, candidate, model=self.summary_model, session_stats=session_stats)

        self._worker = CompactionWorker(run_job)

    def save(self) -> None:
        data = self._serialize_state(self.state)
        self.store.save_state(data, self.state.player.name, self.state.session_turn)

    def record_turn(self, player_input: str, narrative: str, state_changes: dict,
                    state_before: dict, combat: dict | None = None,
                    aftermath: str = "",
                    memory_proposals: NarratorMemoryProposals | None = None,
                    recap: str = "") -> int:
        state_data = self._serialize_state(self.state)
        narrator_memory = self.prepare_memory(
            memory_proposals or NarratorMemoryProposals()
        )
        turn_id = self.store.commit_completed_turn(
            state_data=state_data,
            player_name=self.state.player.name,
            current_turn=self.state.session_turn,
            player_input=player_input,
            narrative=narrative,
            state_changes=state_changes,
            accepted_changes=_state_delta(state_before, state_data),
            combat=combat,
            aftermath=aftermath,
            narrator_memory=narrator_memory,
            recap=recap,
        )
        self._schedule_background(committed_turn=self.state.session_turn)
        return turn_id

    def prepare_memory(
        self, proposals: NarratorMemoryProposals
    ) -> PreparedNarratorMemory:
        return self.store.prepare_narrator_memory(proposals)

    def context(self, player_input: str = "", retrieved: str = "") -> CampaignContext:
        """Gather stored memory for one narrator call.

        The local world packet is reached by stable ID from the current location,
        so nothing arrives here because two sentences happened to share a word.
        Records the narrator asked for come first, then what the input points at.
        """
        identities = self.store.ensure_entities(_state_entity_records(self.state))
        world = self.store.local_world(self.state.location)
        held = [identities[key] for name in _held_item_names(self.state)
                if (key := ("item", normalize_alias(name))) in identities]
        named = []
        if player_input.strip():
            named = self.store.resolve_mentions(player_input)
            # A recorded exit can identify the destination without its proper name.
            for direction, place in self.state.connections_from(self.state.location).items():
                target = identities.get(("location", normalize_alias(place)))
                if target and target not in named and direction not in {"", "in", "on", "to"} and re.search(
                        rf"(?<!\w){re.escape(direction)}(?!\w)", player_input, re.I):
                    named.append(target)
            focus = [*named, *(e.id for e in world.present if e.id not in held)]
            retrieved = "\n\n".join(part for part in (
                retrieved, self.store.linked_memory(named),
                self.store.carried_context(focus, [item for item in held if item not in named]),
            ) if part)
        index = tuple(self.store.campaign_index())
        world = self._ranked(world, identities, player_input, named, held,
                             already_shown="\n".join([*index, retrieved]))
        world_blocks = format_local_world(world)
        identity_block = _format_state_entity_ids(self.state, identities)
        if identity_block:
            world_blocks.append(identity_block)
        quests = format_relevant_quests(self.state.quests, world)
        if quests:
            world_blocks.append(quests)
        deadlines = self.store.deadline_context(self.state.day, self.state.time_of_day)
        if deadlines:
            world_blocks.append(deadlines)
        return CampaignContext(
            index=index,
            transcript=tuple(format_recent_transcript(self.store.recent_turns(text_only=True))),
            world=tuple(world_blocks),
            retrieved=retrieved,
            pacing=format_story_pacing(self.store.story_activity(), self.state.session_turn),
        )

    def _ranked(self, world, identities, player_input, named, held, already_shown):
        """Facts and threads in order of how much they matter to this turn."""
        if world.location is None:
            return world
        active = self.state.npcs.get(self.state.active_npc or "")
        active_id = identities.get(("person", normalize_alias(active.name))) if active else None
        focus = [entity for entity in (world.location.id, active_id, *held) if entity]
        linked = self.store.tied_facts([e for e in dict.fromkeys([active_id, *named, *held]) if e])
        scene = relevance.Scene(
            turn=self.state.session_turn, words=frozenset(_terms(player_input)),
            named=frozenset(named), focus=frozenset(focus),
            around=frozenset(e.id for e in (*world.present, *world.ancestors)),
            tied=frozenset(fact.subject_id for fact in linked))
        return relevance.rank(world, linked, scene, _terms, already_shown)

    def retrieve(self, request) -> str:
        started = time.perf_counter()
        result = self.store.retrieve_request(request)
        requested, incidental = [], []
        for item in self.state.trinkets:
            if not item.text:
                continue
            if (self.store.resolve_alias(item.name, kind="item") in request.entity_ids
                    or any(query.casefold() in item.name.casefold()
                           for query in request.queries if query.strip())):
                requested.append(format_document(item.name, item.text))
            elif request.include_source_excerpts:
                incidental.append(format_document(item.name, item.text))
        if requested or incidental:
            # A long result is cut from its tail, so requested writing goes first.
            result = replace(
                result, text="\n\n".join([*requested, result.text, *incidental]),
                found_records=result.found_records + len(requested) + len(incidental))
        estimated_tokens = estimate_tokens(result.text)
        if self._session_stats is not None:
            self._session_stats.record_retrieval(RetrievalRecord(
                turn=self.state.session_turn,
                reason=request.reason,
                requested={
                    "queries": len(request.queries),
                    "entities": len(request.entity_ids),
                    "events": len(request.event_ids),
                    "arcs": len(request.arc_ids),
                    "source_turns": len(request.source_turn_ids),
                },
                found_records=result.found_records,
                missing_targets=list(result.missing_targets),
                ambiguous_queries=list(result.ambiguous_queries),
                estimated_tokens=estimated_tokens,
                empty=result.found_records == 0,
                oversized=estimated_tokens > INPUT_CEILING,
                latency_ms=(time.perf_counter() - started) * 1000,
            ))
        return result.text

    def start_compaction_if_needed(self) -> bool:
        if self._worker.busy:
            return False
        self.store.requeue_retryable_jobs()
        self.store.queue_compaction_job()
        candidate = self.store.claim_background_job(include_world=self._reviews_enabled)
        if candidate is None:
            return False
        try:
            if self._worker.submit(candidate):
                return True
        except Exception:
            self.store.release_background_job(candidate.job_id)
            raise
        self.store.release_background_job(candidate.job_id)
        return False

    def _schedule_background(self, committed_turn: int = 0) -> None:
        """Scheduling is separate from the turn transaction that already succeeded."""
        try:
            if self._reviews_enabled and committed_turn and committed_turn % world.REVIEW_INTERVAL == 0:
                world.queue_world_review(self.store)
            self.start_compaction_if_needed()
        except Exception as exc:
            self._background_messages.append(
                "Background memory scheduling failed; saved turns are intact. "
                "It will retry on the next input. "
                f"{type(exc).__name__}: {exc}"
            )

    def apply_background_results(self) -> list[str]:
        return self._accept_finished(schedule=True)

    def _accept_finished(self, *, schedule: bool) -> list[str]:
        messages = []
        had_failure = False
        for proposal in self._worker.drain():
            if isinstance(proposal.candidate, world.WorldReviewCandidate):
                if not world.apply_world_review(self.store, proposal):
                    messages.append("World review failed or was stale. No changes applied.")
                continue
            is_arc = isinstance(proposal.candidate, ArcRefreshCandidate)
            if proposal.error:
                self.store.fail_background_job(
                    proposal.candidate.job_id, proposal.error
                )
                if (
                    not is_arc
                    and self.store.background_job_used_fallback(
                        proposal.candidate.job_id
                    )
                ):
                    messages.append(
                        "Stored source-backed fallback memory after three failed summaries."
                    )
                else:
                    messages.append(
                        "Arc-summary refresh failed; the prior summary remains active."
                        if is_arc else
                        "Story-memory processing failed; source turns remain recent."
                    )
                    had_failure = True
            elif is_arc and self.store.apply_arc_summary(proposal):
                messages.append(f"Refreshed story arc: {proposal.candidate.title}.")
            elif not is_arc and self.store.apply_job_compaction(proposal):
                first = proposal.candidate.turns[0].turn_number
                last = proposal.candidate.turns[-1].turn_number
                if self.store.background_job_used_fallback(
                    proposal.candidate.job_id
                ):
                    messages.append(
                        f"Stored source-backed fallback memory for turns {first}-{last}."
                    )
                else:
                    messages.append(f"Stored story memory for turns {first}-{last}.")
            else:
                messages.append(
                    "Rejected a stale or incomplete arc summary."
                    if is_arc else
                    "Rejected stale or incomplete story memory."
                )
                had_failure = True
        if schedule and not had_failure:
            self._schedule_background()
        messages.extend(self._background_messages)
        self._background_messages.clear()
        return messages

    def finish_background(self, timeout_seconds: float = 300.0) -> list[str]:
        """Drain queued memory work for a headless run, or fail on a timeout."""
        deadline = time.monotonic() + timeout_seconds
        messages: list[str] = []
        while True:
            batch = self.apply_background_results()
            messages.extend(batch)
            if any("failed" in message.lower() or "rejected" in message.lower()
                   for message in batch):
                raise RuntimeError(batch[-1])
            if not self._worker.busy and not self.start_compaction_if_needed():
                return messages
            if time.monotonic() >= deadline:
                raise TimeoutError("background memory work did not finish in time")
            time.sleep(0.05)

    def close(self) -> None:
        self._worker.close()
        self._accept_finished(schedule=False)
