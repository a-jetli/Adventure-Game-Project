"""Points for what matters this turn.

Every fact and thread linked to the scene is scored from recorded links, never from
meaning. Recency adds points but never decides truth: a promise keeps its points
however old it is.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

MIN_SCORE = 2  # below this, nothing ties the record to the turn
RECENT_TURNS, FADING_TURNS = 10, 40


@dataclass(frozen=True)
class Scene:
    """What the turn is about, as permanent IDs."""

    turn: int
    words: frozenset[str] = frozenset()
    named: frozenset[str] = frozenset()   # mentioned in the player's input
    focus: frozenset[str] = frozenset()   # this place, who is being talked to, what is carried
    around: frozenset[str] = frozenset()  # others here, and the area this place is in
    tied: frozenset[str] = frozenset()    # one recorded link from someone named or in focus


def points(scene: Scene, subject: str | None, text_words: set[str], turn: int,
           commitment: int = 0) -> dict[str, int]:
    """The parts of one score, so any choice can be explained."""
    age = scene.turn - turn
    return {
        "named": 4 if subject in scene.named else 0,
        "here": 3 if subject in scene.focus else 2 if subject in scene.around else 0,
        "tied": 2 if subject in scene.tied else 0,
        "words": min(3, len(scene.words & text_words)),
        "commitment": commitment,
        "recent": 2 if commitment == 3 or age <= RECENT_TURNS else 1 if age <= FADING_TURNS else 0,
    }


def rank(world, extra_facts, scene: Scene, terms, already_shown: str = ""):
    """Order a LocalWorld's facts and threads by points, and leave out repeats."""
    def fact_score(fact):
        return sum(points(scene, fact.subject_id, terms(fact.text), fact.turn,
                          3 if fact.promise else 0).values())

    def hook_score(hook):
        commitment = 1 + min(2, hook.priority) if hook.status == "open" else 0
        return sum(points(scene, hook.anchor_id, terms(f"{hook.title} {hook.summary}"),
                          hook.turn, commitment).values())

    def best(records, score):
        scored = {record.id: (score(record), record) for record in records
                  if record.id not in already_shown}
        return tuple(record for total, record in sorted(
            scored.values(), key=lambda pair: (-pair[0], -pair[1].turn, pair[1].id))
            if total >= MIN_SCORE)

    return replace(world, facts=best([*world.facts, *extra_facts], fact_score),
                   hooks=best(world.hooks, hook_score))
