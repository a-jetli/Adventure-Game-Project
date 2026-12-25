"""Token-budgeted assembly of one narrator prompt.

Every narrator call gets its packet from here, so no caller invents its own prompt
layout. The section order comes from docs/architecture-overview.md:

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


# One guard for the whole prompt. OpenAI doubles the price above 272,000 tokens, and the
# estimator below errs high, so this stays well under it.
INPUT_CEILING = 250_000
SAFETY_HEADROOM = 3_200

# Pacing reminders, not storage limits or automatic quests.
STORY_STALL_TURNS = 4
STORY_FOCUS_TURNS = 3
STORY_THREAD_SOFT_LIMIT = 20


def format_story_pacing(activity, current_turn: int) -> str:
    since_new = max(0, current_turn - activity.last_opened_turn)
    since_update = max(0, current_turn - activity.last_updated_turn)
    lines = [
        "STORY PACING (from saved thread records, not a score of narrative quality):",
        f"Unfinished threads: {activity.open_threads}; soft limit: {STORY_THREAD_SOFT_LIMIT}.",
        (f"Turns since last new thread: {since_new}." if activity.last_opened_turn
         else f"No threads recorded in {current_turn} completed turns."),
        f"Turns since last recorded thread development: {since_update}.",
    ]
    following = (activity.recent_thread is not None
                 and current_turn - activity.recent_thread_turn < STORY_FOCUS_TURNS)
    if following:
        hook = activity.recent_thread
        lines.append(f"Recently pursued thread: {hook.title} [{hook.id}]. {hook.summary}")
        direction = (
            "Develop this thread with a concrete response, discovery, consequence, or "
            "obstacle. Avoid unrelated new threads while it is being pursued. Follow "
            "an explicit change of direction in the player's current input."
        )
    elif activity.open_threads >= STORY_THREAD_SOFT_LIMIT:
        direction = (
            "Develop or revisit a relevant existing thread rather than introduce "
            "another unrelated one. Keep real new events recorded even at this limit."
        )
    elif since_update >= STORY_STALL_TURNS:
        direction = (
            "Bring a concrete opportunity or development into this scene. Advance a "
            "relevant existing thread, or introduce one usable new thread through a "
            "person, event, offer, or discovery. Scenery alone is not enough."
        )
    elif activity.open_threads and since_new < STORY_FOCUS_TURNS:
        direction = (
            "Give the recently introduced threads room. Develop the player's chosen "
            "lead instead of adding unrelated openings."
        )
    else:
        direction = "Let people act on their goals and develop the situation, following the player's interests."
    lines.append(f"Pacing direction: {direction}")
    lines.append(
        "Respect an explicit quiet pause or standalone factual question. These counts "
        "do not authorize inventing prior events, forcing a quest, or deciding the "
        "player's response. Record genuine thread engagement with its existing hook ID."
    )
    return "\n".join(lines)

# The only section limit: a pasted wall of text must not push the story out.
INPUT_BUDGET = 20_000

# Which sections give ground first when the assembled packet still exceeds the
# ceiling. Engine state and the player's own words are never dropped as blocks. A
# single oversized pinned block may still be shortened to keep the hard ceiling.
RECLAIM_ORDER = ("transcript", "index", "memory", "state")
# A requested-memory pass has already paid for a second LLM call. Drop the index and
# oldest transcript material before shortening the records the LLM explicitly asked for.
REQUEST_RECLAIM_ORDER = ("transcript", "index", "state", "memory")

# Conservative on purpose: ordinary English runs nearer four characters per token,
# so this over-counts rather than under-counts. A tokenizer dependency is a separate
# decision, to be made from measurements, not added on spec.
_CHARS_PER_TOKEN = 3.6

_TRIM_MARKER = "\n[... trimmed to fit the prompt budget ...]"

_DOCUMENT_OPEN = "WRITTEN DOCUMENT ("
_DOCUMENT_FULL = _DOCUMENT_OPEN + "full saved text, not a summary):"
_DOCUMENT_PARTIAL = _DOCUMENT_OPEN + "PARTIAL, cut to fit):"
_DOCUMENT_END = "[end of document]"

# Openings of stored blocks that need their own place in the prompt. The wording
# belongs to the store and session; an unmatched block stays where it was.
ESSENTIAL_HEADINGS = ("DEADLINES:", "STABLE MEMORY IDS")
THREADS_HEADING = "RECENT UNFINISHED THREADS"


def split_blocks(blocks, headings) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Separate the blocks that open with one of these headings from the rest."""
    return (tuple(b for b in blocks if b.startswith(headings)),
            tuple(b for b in blocks if not b.startswith(headings)))


def format_document(name: str, text: str) -> str:
    return f"{_DOCUMENT_FULL}\n{name}\n{text}\n{_DOCUMENT_END}"


def _honest_cut(text: str, end: int) -> str:
    """Cut text without leaving a claim the remainder no longer supports."""
    kept = text[:end]
    # A record's hidden or disputed tag closes its line, so half a line can lie.
    line = kept.rfind("\n") + 1
    if end < len(text) and text[end] != "\n" and kept.startswith("- ", line):
        kept = kept[:line]
    start = kept.rfind(_DOCUMENT_OPEN)
    if start > kept.rfind(_DOCUMENT_END):
        body = kept[start:]
        kept = kept[:start] + (body.replace(_DOCUMENT_FULL, _DOCUMENT_PARTIAL, 1)
                               if body.startswith(_DOCUMENT_FULL) else "")
    return kept.rstrip()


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
        candidate = _honest_cut(text, middle) + suffix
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
    budget: int = INPUT_CEILING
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
    blocks: tuple[str, ...] = ()   # the text above, still in separate pieces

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

    def messages(self, mark_cache: bool = False) -> list[dict]:
        """The same prompt with one message per past turn.

        OpenAI reuses a prompt only up to the end of a marked message. Past turns
        never change, so the mark goes on the newest one and everything that changes
        each turn follows it.
        """
        history = [s for s in self.sections if s.name in ("index", "transcript")]
        turns = [part for s in history
                 for part in ([s.title, *s.blocks] if s.blocks else [s.render()]) if part]
        rest = "\n\n".join(part for part in (
            s.render() for s in self.sections if s not in history) if part)
        messages = [{"role": "system", "content": self.system.text},
                    *({"role": "user", "content": part} for part in turns)]
        if mark_cache and turns:
            messages[-1]["content"] = [{"type": "text", "text": turns[-1],
                                        "prompt_cache_breakpoint": {"mode": "explicit"}}]
        return [*messages, {"role": "user", "content": rest}]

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
                                 dropped, blocks=tuple(block for _, block in kept))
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
    """Fit the player's input to its limit, then everything to the shared ceiling."""
    system_tokens = estimate_tokens(system_prompt) + estimate_tokens(system_overhead)
    system = PacketSection(
        "system", "", system_prompt, system_tokens, ceiling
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
    if world.history:
        blocks.append(world.history)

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
            subject = fact.subject or names.get(fact.subject_id, fact.subject_id)
            status = (
                " (DISPUTED: do not choose a version without new evidence)"
                if fact.status == "disputed" else ""
            )
            lines.append(f"- {fact.id} | {subject}: {fact.text}"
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
