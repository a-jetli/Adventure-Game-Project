"""Token-budgeted assembly of one narrator prompt.

Every narrator call gets its packet from here, so no section can silently overflow
the input ceiling and no caller invents its own prompt layout. The section order and
the starting allowances come from docs/architecture-overview.md:

    1. stable system rules and response schema
    2. slowly changing campaign and arc index
    3. recent transcript, oldest to newest
    4. current engine state, local world packet, and retrieved details
    5. player input

Current state deliberately sits AFTER the transcript so a changing state block does
not invalidate the reusable prompt prefix every turn.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


# The application ceiling, not the provider's. GPT-6 Luna accepts far more; filling
# its window would cost more, answer slower, and bury the relevant lines.
INPUT_CEILING = 64_000
SAFETY_HEADROOM = 3_200

# Starting allowances. These are a policy, not a promise that a section must be
# filled; unused space stays unused.
SYSTEM_BUDGET = 14_000
INDEX_BUDGET = 7_000
TRANSCRIPT_BUDGET = 22_000
STATE_BUDGET = 8_000
MEMORY_BUDGET = 9_000
INPUT_BUDGET = 2_800

# Which sections give ground first when the assembled packet still exceeds the
# ceiling. Engine state and the player's own words are never dropped as blocks. A
# single oversized pinned block may still be shortened to keep the hard ceiling.
RECLAIM_ORDER = ("memory", "index", "transcript", "state")
# A requested-memory pass has already paid for a second LLM call. Drop the index and
# oldest transcript material before shortening the records the LLM explicitly asked for.
REQUEST_RECLAIM_ORDER = ("index", "transcript", "state", "memory")

# Conservative on purpose: ordinary English runs nearer four characters per token,
# so this over-counts rather than under-counts. A tokenizer dependency is a separate
# decision, to be made from measurements, not added on spec.
_CHARS_PER_TOKEN = 3.6

_TRIM_MARKER = "\n[... trimmed to fit the prompt budget ...]"


def estimate_tokens(text: str) -> int:
    """Estimate the tokens a string costs, erring high."""
    if not text:
        return 0
    # Every word costs at least one token, and dense or symbol-heavy text costs more
    # per character than prose, so take whichever count is larger.
    return max(len(text.split()), math.ceil(len(text) / _CHARS_PER_TOKEN))


def _truncate(text: str, budget: int) -> str:
    """Last-resort character trim for a single block that will not fit on its own."""
    if budget <= 0:
        return ""
    suffix = _TRIM_MARKER if estimate_tokens(_TRIM_MARKER) <= budget else ""
    low, high = 0, len(text)
    best = suffix
    while low <= high:
        middle = (low + high) // 2
        candidate = text[:middle].rstrip() + suffix
        if estimate_tokens(candidate) <= budget:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


@dataclass(frozen=True)
class SectionSpec:
    """One prompt section, as an ordered list of blocks that may be trimmed."""

    name: str
    title: str = ""
    budget: int = 0
    blocks: tuple[str, ...] = ()
    # "tail" drops the last droppable block first (trailing detail); "head" drops the
    # first one first (the oldest transcript turn).
    drop: str = "tail"
    pinned: tuple[int, ...] = ()   # block indices that are never dropped
    empty_text: str = ""


@dataclass(frozen=True)
class PacketSection:
    """One assembled section, with what it cost and what it lost."""

    name: str
    title: str
    text: str
    tokens: int
    budget: int
    dropped: int = 0
    truncated: bool = False

    def render(self) -> str:
        if not self.text:
            return ""
        return f"{self.title}\n{self.text}" if self.title else self.text


@dataclass(frozen=True)
class ContextPacket:
    """One inspectable narrator prompt: a system message and an ordered body."""

    system: PacketSection
    sections: tuple[PacketSection, ...] = ()
    ceiling: int = INPUT_CEILING

    def user_message(self) -> str:
        return "\n\n".join(part for part in (s.render() for s in self.sections) if part)

    def section(self, name: str) -> PacketSection | None:
        return next((s for s in self.sections if s.name == name), None)

    @property
    def total_tokens(self) -> int:
        return self.system.tokens + sum(s.tokens for s in self.sections)

    @property
    def fits(self) -> bool:
        return self.total_tokens <= self.ceiling - SAFETY_HEADROOM

    def report(self) -> dict[str, int]:
        """Section sizes for the call log, so the allowances can be tuned later."""
        report = {s.name: s.tokens for s in (self.system, *self.sections)}
        report["total"] = self.total_tokens
        dropped = sum(s.dropped for s in self.sections)
        if dropped:
            report["dropped_blocks"] = dropped
        return report


def _assemble(spec: SectionSpec, budget: int) -> PacketSection:
    title_cost = estimate_tokens(spec.title)
    content_budget = max(0, budget - title_cost - (1 if spec.title else 0))

    def cost(text: str) -> int:
        rendered = f"{spec.title}\n{text}" if spec.title and text else text
        return estimate_tokens(rendered)

    kept = [(i, block) for i, block in enumerate(spec.blocks) if block and block.strip()]
    if not kept:
        text = spec.empty_text
        if cost(text) > budget:
            text = _truncate(text, content_budget)
        return PacketSection(spec.name, spec.title, text, cost(text), budget)

    dropped = 0
    while True:
        text = "\n\n".join(block for _, block in kept)
        tokens = cost(text)
        if tokens <= budget:
            return PacketSection(spec.name, spec.title, text, tokens, budget,
                                 dropped)
        order = list(reversed(kept)) if spec.drop == "tail" else list(kept)
        victim = next((item for item in order if item[0] not in spec.pinned), None)
        if victim is None:
            break
        kept.remove(victim)
        dropped += 1

    # Everything left is pinned and still too large. Shorten the longest block
    # rather than the tail of the whole section, so an over-long player input
    # cannot cut off the closing instruction that follows it. Stored source
    # history is untouched: this only shortens what this one prompt carries.
    longest = max(range(len(kept)), key=lambda i: len(kept[i][1]))
    others = sum(estimate_tokens(block) for i, (_, block) in enumerate(kept)
                 if i != longest)
    index, block = kept[longest]
    kept[longest] = (
        index,
        _truncate(block, content_budget - others - len(kept)),
    )
    text = "\n\n".join(block for _, block in kept)
    if cost(text) > budget:
        text = _truncate(text, content_budget)
    return PacketSection(spec.name, spec.title, text, cost(text),
                         budget, dropped, truncated=True)


def build_context_packet(system_prompt: str, specs: list[SectionSpec],
                         ceiling: int = INPUT_CEILING,
                         system_overhead: str = "",
                         reclaim_order: tuple[str, ...] = RECLAIM_ORDER) -> ContextPacket:
    """Fit every section to its allowance, then to the shared input ceiling."""
    system_tokens = estimate_tokens(system_prompt) + estimate_tokens(system_overhead)
    system = PacketSection(
        "system", "", system_prompt, system_tokens, SYSTEM_BUDGET
    )
    budgets = {spec.name: spec.budget for spec in specs}
    sections = [_assemble(spec, budgets[spec.name]) for spec in specs]

    allowed = ceiling - SAFETY_HEADROOM
    for name in reclaim_order:
        overflow = system.tokens + sum(s.tokens for s in sections) - allowed
        if overflow <= 0:
            break
        spent = next((s.tokens for s in sections if s.name == name), 0)
        if spent <= 0:
            continue
        budgets[name] = max(0, spent - overflow)
        sections = [_assemble(spec, budgets[spec.name]) for spec in specs]

    return ContextPacket(system, tuple(sections), ceiling)


# ── section text from typed records ───────────────────────────────────────────

_VISIBILITY_NOTE = {
    "known": "",
    "hinted": " (only hinted at so far)",
    "hidden": " (HIDDEN — the player does not know this; let it shape events, "
              "never state it outright)",
}


def format_local_world(world) -> list[str]:
    """Render a LocalWorld as prompt blocks, most load-bearing first.

    Blocks are separate so the budget drops a whole category rather than cutting
    a list in half. Later blocks go first when the section has to give ground.
    """
    if world is None or world.empty:
        return []

    names = world.names()
    blocks: list[str] = []

    place = ["WHERE THEY ARE (stored records — these IDs are permanent):",
             f"- {world.location.label()}"]
    place += [f"- within {parent.label()}" for parent in world.ancestors]
    blocks.append("\n".join(place))

    if world.connections:
        lines = ["KNOWN WAYS ON (established layout — stay consistent):"]
        for relation, other in world.connections:
            direction = ("from here" if relation.subject_id == world.location.id
                         else "toward here")
            note = f" — {relation.note}" if relation.note else ""
            lines.append(f"- {relation.relation} {direction}: {other.label()}{note}")
        blocks.append("\n".join(lines))

    if world.present:
        lines = ["RECORDED HERE (people, creatures, and things the records place here):"]
        lines += [f"- {entity.label()}" for entity in world.present]
        blocks.append("\n".join(lines))

    if world.facts:
        lines = [
            "RECORDED FACTS (respect active facts; disputed facts need new evidence):"
        ]
        for fact in world.facts:
            subject = names.get(fact.subject_id, fact.subject_id)
            status = (
                " (DISPUTED: do not choose a version without new evidence)"
                if fact.status == "disputed" else ""
            )
            lines.append(f"- {subject}: {fact.text}"
                         + _VISIBILITY_NOTE.get(fact.visibility, "") + status)
        blocks.append("\n".join(lines))

    if world.hooks:
        lines = ["OPEN THREADS ANCHORED HERE (unfinished business; reinforce, "
                 "resolve, or abandon one only when the fiction does):"]
        for hook in world.hooks:
            where = names.get(hook.anchor_id or "", "")
            anchor = f" @ {where}" if where else ""
            summary = f" — {hook.summary}" if hook.summary else ""
            lines.append(f"- {hook.id} | {hook.status}{anchor} | {hook.title}{summary}")
        blocks.append("\n".join(lines))

    return blocks


def format_relevant_quests(quests, world) -> str:
    """Active quests whose text touches the current location or anyone present."""
    if world is None or world.location is None:
        return ""
    wanted = {name.casefold() for name in world.names().values() if name}
    lines = []
    for quest in quests:
        if getattr(quest, "status", "active") != "active":
            continue
        blob = " ".join(
            str(part) for part in (quest.title, quest.description, *quest.stages)
        ).casefold()
        if any(name in blob for name in wanted):
            lines.append(f"- {quest.title}: {quest.description}")
    if not lines:
        return ""
    return "QUESTS THAT TOUCH THIS PLACE:\n" + "\n".join(lines)
