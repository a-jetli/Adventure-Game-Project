import re
from dataclasses import dataclass, replace

MOST_FACTS = 30
RECENT_TURNS, FADING_TURNS = 10, 40
STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "into", "what",
    "when", "where", "who", "why", "how", "you", "your", "they", "them",
    "their", "was", "were", "are", "have", "had", "did", "does", "about",
}


def terms(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9']+", text.lower()) if len(word) > 2} - STOPWORDS


@dataclass(frozen=True)
class Scene:
    turn: int
    words: frozenset[str]
    named: frozenset[str]
    nearby: frozenset[str]
    focus: frozenset[str]


def points(scene: Scene, fact) -> int:
    age = scene.turn - fact.turn
    return ((4 if fact.subject_id in scene.named else 0) + (3 if fact.subject_id in scene.focus else 2 if fact.subject_id in scene.nearby else 0)
            + (3 if fact.promise else 0) + min(3, len(scene.words & terms(fact.text)))
            + (2 if age <= RECENT_TURNS else 1 if age <= FADING_TURNS else 0))


def most_relevant(world, extra_facts, scene: Scene, already_shown: str):
    facts = {fact.id: fact for fact in (*world.facts, *extra_facts) if fact.id not in already_shown}
    ranked = sorted(facts.values(), key=lambda fact: (-points(scene, fact), -fact.turn, fact.id))
    return replace(world, facts=tuple(ranked[:MOST_FACTS]))
