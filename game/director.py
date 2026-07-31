"""The Director: the engine side of the authored-guidance library.

The game's problem this solves: the engine only really knew move-and-describe,
generic NPC talk, and combat. Everything richer (learning a skill, an
investigation, a negotiation) got improvised without guidance and flattened.
The fix is a library of small, genre-neutral, author-editable markdown files
the engine selects from and injects at the right moment - never the whole
library, only the piece this turn needs.

Three kinds of guidance, all plain markdown an owner (or modder) can edit:

- PROCEDURES (prompts/procedures/*.md): multi-step shapes - learning a skill,
  an investigation, a paid job. A running instance of one is a THREAD
  (ThreadState on EngineState): the engine tracks which steps are done and
  injects ONLY the current step's guidance. Whether a step finished is judged
  by a small structured "manifest" call (game_logic.run_manifest); every
  mechanical decision from that judgment lives here.
- TABLES (prompts/tables/*.md): lists the engine rolls seeds from (a new
  person's wants and manner, a new place's scale and texture, a complication)
  with a recent-picks buffer carried in the save, so the world stops rhyming.
  A seed is injected CONDITIONALLY ("if this turn introduces a new person…")
  and its pick only counts as used when the response actually used it.
- PACING (prompts/pacing.md): short when-it's-time notes. The engine decides
  WHEN from its own counters (nothing has pushed back in a while; parked in one
  place); the markdown carries the words. At most two notes per turn.

Everything here is pure logic: no API client, no UI, no pydantic. game_logic
makes the calls and imports from here; nothing here imports game_logic.
"""

import os
import re
import random
from dataclasses import dataclass, field

from .engine import EngineState, ThreadState

PROMPTS_DIR = "prompts"
PROCEDURES_DIR = os.path.join(PROMPTS_DIR, "procedures")
TABLES_DIR = os.path.join(PROMPTS_DIR, "tables")
PACING_PATH = os.path.join(PROMPTS_DIR, "pacing.md")

# How many recent picks a table section remembers (bounds both repetition and
# the save file). The roller also never avoids more than half the list, so a
# short table can't starve itself.
TABLE_HISTORY_KEEP = 12

# At most this many pacing notes ride one prompt - guidance lands when it's
# scarce, and three nudges at once means none of them is followed.
MAX_PACING_NOTES = 2

# Authored seeds colour the world; they must not become its only author. Each
# beat-driven seed rides with this probability, and a run of seeded ones forces
# the next to be free-form (the model composing unassisted), so play stays a mix
# of the library's shapes and the model's own. Counter-gated injections
# (complication, sensory) are already rationed by their counters and skip this.
SEED_CHANCE = 0.7
SEED_STREAK_LIMIT = 2  # this many seeded in a row -> the next one is free-form

# Pacing thresholds. Turn counts, all deliberately coarse; measured in play.
SMOOTH_TURNS_BEFORE_COMPLICATION = 7   # this long with no pushback -> complicate
QUIET_TURNS_BEFORE_PLANTING = 10       # no quest movement this long -> plant a hook
FRESH_FACE_GLUT = 2      # a new face within this many turns -> prefer known ones
STUCK_THREAD_TURNS = 10  # a thread parked on one step this long gets a loosening note
STUCK_REPEATABLE_TURNS = 18  # a step meant to span turns gets more rope
THREAD_MOMENTUM_TURNS = 3    # engaged this recently -> manifest runs without a cue
LONG_ABSENCE_TURNS = 15  # away from a known place this long -> returning has weight

# The flavor slot: ONE ambient color note, rationed three ways - it only takes a
# SPARE note slot, it has its own cooldown, and it rolls its own dice (owner's
# numbers: ~30% chance, never within 5 turns of the last). THE DESIGN RULE FOR
# ALL EVENTS (owner, 2026-07-16): nothing is ever scheduled or hardcoded - the
# model's own returned state (a new place, a fresh day, who's present, the beat)
# makes moments ELIGIBLE, and the engine's dice + rarity weights decide whether
# and which. Texture must stay scarce to be felt.
FLAVOR_CHANCE = 0.30
FLAVOR_COOLDOWN_TURNS = 5

# Location-type slugs that read as a gathering place (for room-mid-talk). A
# substring check against the model's own tag, mirroring the blueprint aliases.
_GATHERING_TYPES = ("tavern", "inn", "bar", "pub", "cantina", "saloon", "teahouse",
                    "club", "cafe", "diner", "roadhouse", "alehouse", "speakeasy",
                    "gathering", "mess", "noodle")
# ...and as a community that could be keeping an observance day.
_COMMUNITY_TYPES = _GATHERING_TYPES + ("settlement", "village", "town", "city",
                                       "market", "port", "harbor", "dock", "station")


# ── shared markdown helpers ─────────────────────────────────────────────────────

def read_md_section(path: str, section: str) -> str | None:
    """Return the body of `## <section>` from a markdown file, up to the next
    `## ` (or EOF). Read live each call so the file can be edited mid-play.
    This is the one section-reader for the playbook, pacing notes, and anything
    else shaped as `## name` blocks."""
    if not section or not os.path.exists(path):
        return None
    target = section.strip().lower()
    body, capturing = [], False
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("## "):
                if capturing:
                    break
                capturing = line[3:].strip().lower() == target
                continue
            if capturing:
                body.append(line.rstrip("\n"))
    text = "\n".join(body).strip()
    return text or None


def cue_pattern(cue: str) -> str:
    """Regex for a trigger phrase. A single-word verb cue also matches its common
    inflections (train/trains/trained/training) so a typed-out synonym doesn't
    slip the net; multi-word cues ("study under") match verbatim."""
    if " " in cue:
        return rf"\b{re.escape(cue)}\b"
    return rf"\b{re.escape(cue)}(?:s|es|ed|ing|d)?\b"


def pacing_note(name: str) -> str | None:
    """One authored pacing note from prompts/pacing.md, by section name."""
    return read_md_section(PACING_PATH, name)


# ── procedures (the multi-step guidance files) ──────────────────────────────────

@dataclass
class ProcedureStage:
    id: str
    guidance: str = ""
    exit: str = ""          # plain-words condition for "this step is done"
    optional: bool = False  # the fiction may skip it (marked done when passed)
    repeatable: bool = False  # meant to span several turns; gets more stuck-rope
    grants: str = ""        # "capability" -> completing it asks for the grant


@dataclass
class Procedure:
    """One parsed guidance file. The file is the SHAPE (genre-neutral by rule);
    a ThreadState on the save is a live instance of it."""
    id: str
    blurb: str = ""            # the `> ` header note, shown with every stage
    order: str = "sequence"    # or "any": steps can complete in any order
    cues: list[str] = field(default_factory=list)
    stages: list[ProcedureStage] = field(default_factory=list)
    abort: str = ""            # when the whole thread should die in the fiction
    # How hard the world's door is. NOT a die roll against the player - it rides
    # to the manifest judge, which opens a `rare` shape only on unmistakable
    # intent in fiction that has genuinely put it within reach.
    rarity: str = "common"     # common | uncommon | rare

    @property
    def label(self) -> str:
        return self.id.replace("-", " ")


# Stage-body lines that are metadata rather than guidance prose.
_STAGE_META = re.compile(r"^(optional|repeatable|exit|grants):\s*(.*)$", re.IGNORECASE)
_HEADER_META = re.compile(r"^(order|cues|abort|rarity):\s*(.*)$", re.IGNORECASE)


def parse_procedure(text: str, fallback_id: str = "") -> Procedure | None:
    """Parse one procedure markdown file. Tolerant on purpose (these files are
    hand-edited): only a `# id` or filename and at least one `## stage:` are
    required; unknown lines are guidance prose. Returns None when there are no
    stages - better no thread than a broken one."""
    proc = Procedure(id=fallback_id)
    stage: ProcedureStage | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("## "):
            name = line[3:].strip()
            if name.lower().startswith("stage:"):
                name = name[6:].strip()
            stage = ProcedureStage(id=_slug(name))
            if stage.id:
                proc.stages.append(stage)
            continue
        if stage is None:  # header: title, meta, blurb
            if line.startswith("# "):
                proc.id = _slug(line[2:]) or proc.id
                continue
            m = _HEADER_META.match(line)
            if m:
                key, val = m.group(1).lower(), m.group(2).strip()
                if key == "order" and val.lower() in ("sequence", "any"):
                    proc.order = val.lower()
                elif key == "cues":
                    proc.cues = [c.strip().lower() for c in val.split(",") if c.strip()]
                elif key == "abort":
                    proc.abort = val
                elif key == "rarity" and val.lower() in ("common", "uncommon", "rare"):
                    proc.rarity = val.lower()
                continue
            if line.startswith(">"):
                proc.blurb = (proc.blurb + " " + line.lstrip("> ").strip()).strip()
            continue
        m = _STAGE_META.match(line)
        if m:
            key, val = m.group(1).lower(), m.group(2).strip()
            if key == "optional":
                stage.optional = val.lower() in ("true", "yes", "1")
            elif key == "repeatable":
                stage.repeatable = val.lower() in ("true", "yes", "1")
            elif key == "exit":
                stage.exit = val
            elif key == "grants":
                stage.grants = val.lower()
            continue
        stage.guidance = (stage.guidance + "\n" + raw).strip("\n") if stage.guidance else raw
    proc.stages = [s for s in proc.stages if s.id]
    for s in proc.stages:
        s.guidance = s.guidance.strip()
    if not proc.id or not proc.stages:
        return None
    return proc


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def load_procedures(directory: str = None) -> dict[str, Procedure]:
    """All procedure files, keyed by id. Read live each call (they're small and
    author-editable mid-play, like the playbook). `_`-prefixed files are drafts
    and skipped, same convention as bundled character sheets."""
    directory = directory or PROCEDURES_DIR
    out: dict[str, Procedure] = {}
    if not os.path.isdir(directory):
        return out
    for fname in sorted(os.listdir(directory)):
        if not fname.endswith(".md") or fname.startswith("_"):
            continue
        try:
            with open(os.path.join(directory, fname), "r", encoding="utf-8") as f:
                proc = parse_procedure(f.read(), fallback_id=_slug(fname[:-3]))
        except OSError:
            continue
        if proc:
            out[proc.id] = proc
    return out


# ── thread mechanics ────────────────────────────────────────────────────────────

def find_thread(state: EngineState, procedure_id: str) -> ThreadState | None:
    return next((t for t in state.threads if t.procedure_id == procedure_id), None)


def open_stages(proc: Procedure, thread: ThreadState) -> list[ProcedureStage]:
    done = set(thread.done_stages)
    return [s for s in proc.stages if s.id not in done]


def current_stage(proc: Procedure, thread: ThreadState) -> ProcedureStage | None:
    """The step whose guidance gets injected: the first not-done stage. For
    `order: any` this is just the surfaced one - siblings are listed alongside."""
    remaining = open_stages(proc, thread)
    return remaining[0] if remaining else None


def thread_done(proc: Procedure, thread: ThreadState) -> bool:
    """A thread is finished when every non-optional stage is done. Optional
    stages the fiction skipped don't hold it open."""
    done = set(thread.done_stages)
    return all(s.optional or s.id in done for s in proc.stages)


def complete_stages(state: EngineState, proc: Procedure, thread: ThreadState,
                    stage_ids: list[str]) -> bool:
    """Mark steps done from the manifest's judgment. Engine-side validation is
    the rule (a guardrail only in a prompt is a suggestion): unknown ids are
    ignored. For a `sequence` procedure, completing a step also sweeps every
    step before it (that's how an optional step gets skipped by the fiction -
    a teacher who just says yes was never bargained with). Returns True when
    anything actually advanced."""
    known = {s.id: i for i, s in enumerate(proc.stages)}
    advanced = False
    for sid in stage_ids:
        sid = _slug(sid)
        if sid not in known or sid in thread.done_stages:
            continue
        if proc.order == "sequence":
            for earlier in proc.stages[:known[sid]]:
                if earlier.id not in thread.done_stages:
                    thread.done_stages.append(earlier.id)
        thread.done_stages.append(sid)
        advanced = True
    if advanced:
        thread.last_advanced_turn = state.session_turn
    return advanced


@dataclass
class ManifestOutcome:
    """What the manifest judgment did to the thread ledger this turn - consumed
    by build_turn_plan to shape the injection."""
    engaged: str | None = None   # procedure id touched this turn, if any
    opened: bool = False
    advanced: bool = False
    completed: bool = False
    grants: str = ""             # what the completed thread grants ("capability")
    abandoned: bool = False


def apply_manifest(state: EngineState, thread_id: str | None,
                   completed_stage_ids: list[str] | None = None,
                   abandoned: bool = False,
                   procedures: dict[str, Procedure] | None = None) -> ManifestOutcome:
    """Fold one manifest judgment into the thread ledger. The model judged the
    fiction; every number and every pointer move happens here, validated:
    an id we don't know is a no-op, never an error the player sees."""
    procedures = procedures if procedures is not None else load_procedures()
    out = ManifestOutcome()
    if not thread_id:
        return out
    proc = procedures.get(_slug(thread_id))
    if proc is None:
        return out
    thread = find_thread(state, proc.id)
    if abandoned:
        if thread is not None:
            state.threads.remove(thread)
            out.engaged, out.abandoned = proc.id, True
        return out
    if thread is None:
        thread = ThreadState(procedure_id=proc.id, opened_turn=state.session_turn,
                             last_advanced_turn=state.session_turn)
        state.threads.append(thread)
        out.opened = True
    thread.last_engaged_turn = state.session_turn
    out.engaged = proc.id
    if completed_stage_ids:
        out.advanced = complete_stages(state, proc, thread, completed_stage_ids)
    if thread_done(proc, thread):
        out.completed = True
        out.grants = next((s.grants for s in reversed(proc.stages) if s.grants), "")
        state.threads.remove(thread)
    return out


def manifest_gate(state: EngineState, player_input: str,
                  procedures: dict[str, Procedure] | None = None
                  ) -> tuple[bool, list[str]]:
    """The free pre-check that keeps ordinary turns single-call. Returns
    (run_the_manifest, openable_procedure_ids). The manifest runs when the
    player's words hit a procedure's cues, or when an active thread was touched
    recently enough that this turn is plausibly still inside it."""
    procedures = procedures if procedures is not None else load_procedures()
    text = (player_input or "").lower()
    active = {t.procedure_id for t in state.threads}
    matched: list[str] = []
    for proc in procedures.values():
        if any(re.search(cue_pattern(c), text) for c in proc.cues):
            matched.append(proc.id)
    momentum = any(
        state.session_turn - t.last_engaged_turn <= THREAD_MOMENTUM_TURNS
        for t in state.threads
    )
    openable = [p for p in matched if p not in active]
    run = bool(matched) or momentum
    return run, openable


def describe_threads(state: EngineState,
                     procedures: dict[str, Procedure] | None = None) -> list[str]:
    """Plain lines for the player's /threads card, oldest first."""
    procedures = procedures if procedures is not None else load_procedures()
    lines = []
    for t in state.threads:
        proc = procedures.get(t.procedure_id)
        if proc is None:  # its file was removed; show it honestly
            lines.append(f"{t.procedure_id.replace('-', ' ')} - (guidance file missing)")
            continue
        stage = current_stage(proc, t)
        total = len(proc.stages)
        done = len([s for s in proc.stages if s.id in t.done_stages])
        where = f"{stage.id.replace('-', ' ')}" if stage else "wrapping up"
        lines.append(f"{proc.label} - {where} (step {min(done + 1, total)} of {total})")
    return lines


# ── content tables ──────────────────────────────────────────────────────────────

_WEIGHT_RE = re.compile(r"\s*\(x(\d+)\)\s*$")


def load_table(name: str, directory: str = None) -> tuple[str, dict[str, list[tuple[str, str, int]]]]:
    """Read prompts/tables/<name>.md -> (blurb, {section: [(key, text, weight)]}).

    The blurb (the `> ` header note) is the injection's own framing text - the
    conditional "IF this turn introduces…" lives in the file, not in code, so
    it's as editable as the list. Two item shapes, freely mixed per file:

    - LINE items (`- one-line seed`): quick fragments; key == text.
    - ENTRY items (`### a-name` followed by a body): a fleshed-out option the
      engine sends WHOLE - a full predisposition, not a fragment. The heading
      is the key (what the anti-repetition buffer remembers); the body is what
      rides the prompt. This is the guidebook shape: the author writes complete
      options, the engine splits the file and sends exactly one.

    A `(x3)` suffix on a line or a heading weights it. Items before any `## `
    land in section "main"."""
    path = os.path.join(directory or TABLES_DIR, f"{name}.md")
    blurb, sections = "", {}
    if not os.path.exists(path):
        return blurb, sections
    section = "main"
    entry_key, entry_weight, entry_body = None, 1, []

    def close_entry():
        nonlocal entry_key, entry_weight, entry_body
        if entry_key:
            body = "\n".join(entry_body).strip()
            if body:
                sections.setdefault(section, []).append((entry_key, body, entry_weight))
        entry_key, entry_weight, entry_body = None, 1, []

    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith("### "):
                close_entry()
                head = line[4:].strip()
                entry_weight = 1
                m = _WEIGHT_RE.search(head)
                if m:
                    entry_weight = max(1, int(m.group(1)))
                    head = head[:m.start()].strip()
                entry_key = _slug(head)
                continue
            if line.startswith("## "):
                close_entry()
                section = _slug(line[3:]) or "main"
                continue
            if line.startswith("# "):
                continue
            if entry_key:  # inside an entry: everything is body, lists included
                entry_body.append(line)
                continue
            if line.lstrip().startswith(">"):
                blurb = (blurb + " " + line.lstrip("> ").strip()).strip()
                continue
            if line.lstrip().startswith("- "):
                item = line.lstrip()[2:].strip()
                weight = 1
                m = _WEIGHT_RE.search(item)
                if m:
                    weight = max(1, int(m.group(1)))
                    item = item[:m.start()].strip()
                if item:
                    sections.setdefault(section, []).append((item, item, weight))
    close_entry()
    return blurb, sections


def _roll_from(items: list[tuple[str, str, int]], recent: list[str],
               rng: random.Random | None) -> tuple[str, str]:
    """One weighted (key, text) pick from already-parsed items, avoiding recent
    keys. Never avoids more than half the list, so a short table can't starve
    itself. The one roller under both roll_table and seed_from_table."""
    avoid = set(recent[-min(len(recent), len(items) // 2):])
    pool = [it for it in items if it[0] not in avoid] or items
    key, text, _ = (rng or random).choices(
        pool, weights=[w for _, _, w in pool], k=1)[0]
    return key, text


def roll_table(state: EngineState, table: str, section: str = "main",
               directory: str = None, rng: random.Random | None = None
               ) -> tuple[str, str] | None:
    """One weighted (key, text) pick from a table section, avoiding recently
    used keys. Does NOT record the pick - record_pick does, and only once the
    response demonstrably used the seed, so an unused seed stays in play."""
    _, sections = load_table(table, directory)
    items = sections.get(section)
    if not items:
        return None
    return _roll_from(items, state.table_history.get(f"{table}/{section}", []), rng)


def record_pick(state: EngineState, table: str, section: str, key: str) -> None:
    history = state.table_history.setdefault(f"{table}/{section}", [])
    history.append(key)
    del history[:-TABLE_HISTORY_KEEP]


def seed_from_table(state: EngineState, table: str, directory: str = None,
                    rng: random.Random | None = None) -> tuple[str, list[tuple[str, str]]] | None:
    """Compose one injectable seed: the table's own blurb plus one pick per
    section, in file order. A fleshed-out ENTRY rides whole on its own lines; a
    LINE item becomes a labelled bullet. Returns (text, [(section, key)]) or
    None when the table is missing/empty. Picks are NOT recorded here (see
    TurnPlan)."""
    blurb, sections = load_table(table, directory)
    if not sections:
        return None
    picks, lines = [], []
    for section, items in sections.items():
        if not items:
            continue
        key, text = _roll_from(
            items, state.table_history.get(f"{table}/{section}", []), rng)
        picks.append((section, key))
        if key != text:  # a fleshed-out entry: send the whole paragraph bare
            lines.append(text)
        elif len(sections) == 1 and section == "main":
            lines.append(f"- {text}")
        else:
            lines.append(f"- {section.replace('-', ' ')}: {text}")
    if not lines:
        return None
    text = (blurb + "\n" if blurb else "") + "\n".join(lines)
    return text, picks


# ── the turn plan: what rides this turn's prompt, and what to remember ─────────

# Which beats plausibly introduce a new person / place, or hand the DM the reins.
_PEOPLE_BEATS = ("opening", "arrival", "explore", "dialogue", "travel")
_PLACE_BEATS = ("opening", "arrival", "movement", "travel", "explore")

# Commit conditions a pick can carry: recorded only when the response shows the
# seed was actually used, so an ignored seed doesn't burn its table entry.
_COMMIT_NEW_NPC = "new_npc"
_COMMIT_NEW_LOCATION = "new_location"
_COMMIT_ALWAYS = "always"


# Player attempts to AUTHOR the world - assert an ally, a contact, a shared past,
# a power, or gear into being. The player only authors their character; the world
# is the DM's. A small model follows that for items (it can check inventory) but
# slips for people/powers, so we flag the wording and remind it. Lean inclusive -
# a stray fire just costs a reminder the model ignores when the thing is real.
_AUTHORING_RE = [
    re.compile(r"\bmy (crew|men|gang|guild|allies|backup|people|contacts?|"
               r"friends?|partner|companions?|associates?|handler|mentor|boss)\b"),
    re.compile(r"\bmy (?:old|former|longtime|trusted|secret|childhood) \w+\b"),
    re.compile(r"\b(owes? me|i'?m secretly|we go back|remembers? me\b|"
               r"the favou?r (?:he|she|they|you).{0,12}owe)"),
    re.compile(r"\bi (?:always (?:carry|keep)|happen to have|conjure|summon|"
               r"cast|channel|unleash|invoke)\b"),
    re.compile(r"\bthe \w+ i (?:always )?(?:keep|carry|stash)\b"),
]

# Commissive language - the player binding themselves to a future course. Grammar
# carries most of it ("I'll …", "I'm going to …", "I swear …"), so we match the
# construction instead of enumerating verbs; a few explicit acceptances cover the
# rest. A stray match just costs a nudge the model can ignore.
_COMMITMENT_RE = [
    re.compile(r"\bi['’]ll\b"),
    re.compile(r"\bi (?:will|intend to|mean to|aim to|swear|promise|vow|pledge)\b"),
    re.compile(r"\bi['’]?m (?:going to|gonna)\b"),
    re.compile(r"\b(?:i accept|i agree|agreed|count me in|i['’]?m in|it['’]?s a deal|"
               r"that['’]?s the deal|you have a deal|you['’]?ve got a deal|"
               r"consider it done|you have my word|i give you my word)\b"),
    re.compile(r"\bmy (?:job|road|task|fight) now\b"),
]


def looks_like_commitment(player_input: str) -> bool:
    """True when the player's words sound like taking on a goal. Used only to
    nudge quest creation; the model still decides if it's quest-worthy."""
    text = player_input.lower()
    return any(p.search(text) for p in _COMMITMENT_RE)


def looks_like_authoring(player_input: str) -> bool:
    """True when the player's wording asserts an ally, contact, past, power, or
    gear into existence. Used only to nudge a reality-check; the model still
    judges whether the thing is already established."""
    text = player_input.lower()
    return any(p.search(text) for p in _AUTHORING_RE)


def returning_to(state: EngineState, player_input: str,
                 min_gap: int = LONG_ABSENCE_TURNS,
                 max_gap: int | None = None) -> str | None:
    """The known place the player seems headed back to after an absence in
    [min_gap, max_gap] turns, or None. Matched on the place's full name or a
    distinctive (5+ char) word of it, so "back to Tarwater" finds "the Tarwater
    quay" without a stray "the" ever matching. Absence is measured on the
    engine's own last-seen ledger. The default window is the long-absence note;
    the flavor system asks for shorter, familiar-ground gaps."""
    text = player_input.lower()
    if not text.strip():
        return None
    words = set(re.findall(r"[a-z0-9]+", text))
    for place, seen in state.location_last_seen.items():
        if place == state.location:
            continue
        gap = state.session_turn - seen
        if gap < min_gap or (max_gap is not None and gap > max_gap):
            continue
        name = place.lower()
        if name in text:
            return place
        if any(w in words for w in re.findall(r"[a-z0-9]+", name) if len(w) >= 5):
            return place
    return None


def _eligible_flavors(state: EngineState, situation: str, player_input: str) -> set[str]:
    """Which flavor entries genuinely fit THIS moment. Every id here must exist
    in prompts/tables/flavor.md; an id without a trigger simply never fires, and
    an entry the file drops is silently skipped - both directions stay editable."""
    ids = {"small-kindness"}  # mercy needs no precondition
    loc_type = (state.location_types.get(state.location) or "").lower()
    just_arrived = state.turns_in_location <= 1
    if just_arrived and any(g in loc_type for g in _GATHERING_TYPES):
        ids.add("room-mid-talk")
    if any(a.kind == "reputation" for a in state.advancements):
        ids.add("epithet")
    if situation == "rest":
        ids.add("dream")
    if returning_to(state, player_input, min_gap=4, max_gap=LONG_ABSENCE_TURNS - 1):
        ids.add("familiar-ground")
    # Observances are never calendar-scheduled: arriving somewhere communal makes
    # the MOMENT eligible, the dice decide whether today happens to be a kept day,
    # and the world names what is kept. One-shot; the prose then owns it.
    if just_arrived and any(c in loc_type for c in _COMMUNITY_TYPES):
        ids.add("observance")
    if state.session_turn >= 15 and (
            any(rec.ties for rec in state.npcs.values())
            or any(a.kind == "reputation" for a in state.advancements)):
        ids.add("sought-out")
    if just_arrived and sum(1 for f in state.world_facts
                            if f.location == state.location) >= 2:
        ids.add("scars-on-return")
    if situation in ("survey", "dialogue", "small") and state.npcs_at(state.location):
        ids.add("hands-at-work")
    if situation in ("travel", "movement", "explore", "survey"):
        ids.add("distant-lives")
    if state.coin is not None and situation in ("survey", "small", "dialogue", "trade"):
        ids.add("price-of-things")
    if state.weather:
        ids.add("weather-lean")
    if any(a.kind == "mark" for a in state.advancements):
        ids.add("old-wound")
    if state.turns_in_location <= 2 and loc_type:
        ids.add("local-custom")
    if len(state.npcs) >= 3 and situation in _PEOPLE_BEATS:
        ids.add("overheard-name")
    return ids


@dataclass
class TurnPlan:
    """Everything the Director wants riding this turn's prompt, plus what to
    remember afterwards. `injection` is appended to the director's-note block;
    `picks` are (history_key…) entries committed by commit_plan only when the
    response met their condition. `declined` records seed slots deliberately
    left free-form (the chance roll, or a streak break) so commit_plan can see
    whether the free-form moment actually happened and reset the streak."""
    injection: str = ""
    picks: list[tuple[str, str, str, str]] = field(default_factory=list)  # (table, section, key, condition)
    declined: list[tuple[str, str]] = field(default_factory=list)  # (table, condition)
    notes: list[str] = field(default_factory=list)  # names of pacing notes that fired


# The beat-driven seed tables the chance/streak logic governs. Complication and
# sensory are counter-rationed instead and stay out of it.
_STREAKED_TABLES = ("character", "place", "discovery", "encounter", "spoils")


def _thread_injection(state: EngineState, outcome: ManifestOutcome,
                      procedures: dict[str, Procedure]) -> str:
    """The engaged thread's current step (only that step - the whole file never
    rides), or the conclusion note when it just finished."""
    if outcome.completed:
        proc = procedures.get(outcome.engaged)
        label = proc.label if proc else outcome.engaged.replace("-", " ")
        note = pacing_note("thread-concluded") or ""
        text = f"THREAD CONCLUDED - {label}:\n{note}".strip()
        if outcome.grants == "capability":
            grant = pacing_note("thread-grants-capability")
            if grant:
                text += "\n" + grant
        return text
    proc = procedures.get(outcome.engaged or "")
    thread = find_thread(state, outcome.engaged or "")
    if proc is None or thread is None:
        return ""
    stage = current_stage(proc, thread)
    if stage is None:
        return ""
    done = len([s for s in proc.stages if s.id in thread.done_stages])
    head = (f"ACTIVE THREAD - {proc.label} - current step: "
            f"{stage.id.replace('-', ' ')} (step {min(done + 1, len(proc.stages))} "
            f"of {len(proc.stages)})")
    parts = [head + ":"]
    if proc.blurb:
        parts.append(proc.blurb)
    if stage.guidance:
        parts.append(stage.guidance)
    if stage.exit:
        parts.append(f"This step is done when: {stage.exit} Let it take the turns it needs; "
                     "don't compress it into one.")
    if proc.order == "any":
        others = [s.id.replace("-", " ") for s in open_stages(proc, thread)
                  if s.id != stage.id]
        if others:
            parts.append("These steps can happen in any order - also still open: "
                         + ", ".join(others) + ".")
    stalled_for = state.session_turn - max(thread.last_advanced_turn, thread.opened_turn)
    rope = STUCK_REPEATABLE_TURNS if stage.repeatable else STUCK_THREAD_TURNS
    if stalled_for >= rope:
        stuck = pacing_note("thread-stuck")
        if stuck:
            parts.append(stuck)
    return "\n".join(parts)


def build_turn_plan(state: EngineState, player_input: str, situation: str,
                    outcome: ManifestOutcome | None = None,
                    procedures: dict[str, Procedure] | None = None,
                    rng: random.Random | None = None) -> TurnPlan:
    """Assemble the Director's contribution to this turn's prompt: the engaged
    thread's step, any conditional table seeds for the beat, and at most
    MAX_PACING_NOTES pacing notes, in priority order. Pure and cheap - no API
    calls - so every caller of call_llm can afford it."""
    plan = TurnPlan()
    blocks: list[str] = []
    engaged = outcome is not None and (outcome.engaged or outcome.completed)

    if engaged:
        procedures = procedures if procedures is not None else load_procedures()
        block = _thread_injection(state, outcome, procedures)
        if block:
            blocks.append(block)

    # Table seeds, conditional by construction ("IF this turn introduces…" is in
    # each table's own blurb). Skipped when a thread is engaged: those turns are
    # focused, and stacking seeds on them buries the step guidance. Each slot
    # also rolls SEED_CHANCE, and a streak of seeded ones (SEED_STREAK_LIMIT)
    # forces a free-form turn - the model authoring unassisted is a feature,
    # not a gap, and the mix is what keeps the library from becoming a mold.
    def add_seed(table: str, condition: str):
        if (state.seed_streaks.get(table, 0) >= SEED_STREAK_LIMIT
                or (rng or random).random() > SEED_CHANCE):
            plan.declined.append((table, condition))
            return
        seed = seed_from_table(state, table, rng=rng)
        if seed:
            text, picks = seed
            blocks.append(text)
            plan.picks += [(table, s, k, condition) for s, k in picks]

    if not engaged:
        # A brand-new face right after the last one breeds a cast of strangers;
        # prefer deepening someone known instead (the note below handles that).
        fresh_face_glut = state.npcs and state.turns_since_new_npc <= FRESH_FACE_GLUT
        if situation in _PEOPLE_BEATS and not fresh_face_glut:
            add_seed("character", _COMMIT_NEW_NPC)
        if situation in _PLACE_BEATS:
            add_seed("place", _COMMIT_NEW_LOCATION)
        if situation == "explore":
            add_seed("discovery", _COMMIT_ALWAYS)
        if situation == "travel":
            add_seed("encounter", _COMMIT_ALWAYS)
        if situation == "aftermath":
            add_seed("spoils", _COMMIT_ALWAYS)

    # Pacing notes, best-first; the cap keeps guidance scarce enough to be heard.
    # Input-reactive notes (about THIS input) outrank the ambient counter-driven
    # ones, which is why the order below is what it is.
    notes: list[str] = []

    def add(name: str):
        if len(notes) >= MAX_PACING_NOTES:
            return
        note = pacing_note(name)
        if note:
            notes.append(note)
            plan.notes.append(name)

    quiet_beat = situation not in ("opening", "defeat", "aftermath")
    if looks_like_authoring(player_input):
        add("reality-check")
    if looks_like_commitment(player_input):
        add("commitment")
    # Heading back somewhere not seen in a long while: returning should have
    # weight (time passed, things changed, absence was noticed).
    if situation in ("movement", "travel"):
        place = returning_to(state, player_input)
        if place:
            note = pacing_note("long-absence")
            if note and len(notes) < MAX_PACING_NOTES:
                notes.append(note.replace("{place}", place))
                plan.notes.append("long-absence")
    # The season turned since the last committed turn: one quiet note, then
    # silence until the next turn of the year (commit_plan re-syncs the marker).
    if (state.last_season_seen != -1 and state.season_index() != state.last_season_seen
            and quiet_beat and len(notes) < MAX_PACING_NOTES):
        note = pacing_note("season-turn")
        if note:
            notes.append(note.replace("{season}", state.season_label()))
            plan.notes.append("season-turn")
    # Ambient, like the seeds: an engaged thread turn is focused, and a
    # complication stacked on top of step guidance buries both.
    if not engaged and quiet_beat and state.smooth_turns >= SMOOTH_TURNS_BEFORE_COMPLICATION:
        seed = seed_from_table(state, "complication", rng=rng)
        if seed and len(notes) < MAX_PACING_NOTES:
            text, picks = seed
            notes.append(text)
            plan.notes.append("complication")
            plan.picks += [("complication", s, k, _COMMIT_ALWAYS) for s, k in picks]
    # Fires on alternating turns once parked (3, 5, 7…): the anti-loop nudge must
    # not itself become a loop of the same note every single turn.
    if (quiet_beat and state.turns_in_location >= 3
            and state.turns_in_location % 2 == 1 and len(notes) < MAX_PACING_NOTES):
        note = pacing_note("keep-it-moving")
        if note:
            # Rotate the sensory register with it - the strongest antidote to a
            # scene re-painted in the same images (the "patient knocking" tic).
            sensory = roll_table(state, "sensory", "main", rng=rng)
            if sensory:
                key, text = sensory
                note += f"\nThis time, {text}."
                plan.picks.append(("sensory", "main", key, _COMMIT_ALWAYS))
            notes.append(note)
            plan.notes.append("keep-it-moving")
    if (not engaged and situation in _PEOPLE_BEATS and state.npcs
            and state.turns_since_new_npc <= FRESH_FACE_GLUT):
        add("known-faces")
    has_active_quest = any(q.status == "active" for q in state.quests)
    if quiet_beat and state.turns_since_quest_activity >= QUIET_TURNS_BEFORE_PLANTING:
        # The same silence means different things: open goals going stale want a
        # visible move; a board with nothing on it wants something planted.
        add("quest-stalled" if has_active_quest else
            ("plant-a-thread" if not state.threads else ""))
    # smooth_turns == 0 means the LAST turn hurt (a fight, a wound) - not turn
    # zero of a fresh session, hence the session_turn guard.
    if (state.session_turn > 0 and state.smooth_turns == 0
            and situation in ("small", "rest", "dialogue", "movement")):
        add("let-it-breathe")

    # The flavor slot: one ambient color note, only on a SPARE slot, past its
    # cooldown, through its own dice, picked from the entries that genuinely fit
    # this moment (weighted, anti-repetition like any table). Texture only - and
    # once the model writes it, it lives in the story's own memory, so nothing
    # here ever needs to fire twice for the same moment.
    if (not engaged and quiet_beat and len(notes) < MAX_PACING_NOTES
            and state.session_turn - state.last_flavor_turn >= FLAVOR_COOLDOWN_TURNS
            and (rng or random).random() < FLAVOR_CHANCE):
        eligible = _eligible_flavors(state, situation, player_input)
        _, sections = load_table("flavor")
        items = [it for it in sections.get("main", []) if it[0] in eligible]
        if items:
            key, text = _roll_from(items, state.table_history.get("flavor/main", []), rng)
            notes.append(text)
            plan.notes.append(f"flavor:{key}")
            plan.picks.append(("flavor", "main", key, _COMMIT_ALWAYS))

    blocks += notes
    plan.injection = "\n\n".join(b for b in blocks if b).strip()
    return plan


def commit_plan(state: EngineState, plan: TurnPlan, state_changes) -> None:
    """After the model answered: record each rolled pick whose condition the
    response actually met, so only used seeds go on the recent-picks buffer.
    Called BEFORE apply_state_changes (a "new NPC" must be judged against the
    registry as it stood when the seed was offered). A complication seed that
    rode the prompt also resets the smooth-sailing counter - the nudge was
    delivered; re-nagging every turn until the model obeys would flood.

    Also keeps the seed-streak ledger honest: a used seed lengthens its table's
    streak; a declined slot whose moment actually arrived (a new person appeared
    with no seed riding) means the model authored one free-form, which is
    exactly what breaks the streak."""
    def met(condition: str) -> bool:
        if condition == _COMMIT_NEW_NPC:
            return any(u.id not in state.npcs for u in state_changes.npcs)
        if condition == _COMMIT_NEW_LOCATION:
            return bool(state_changes.location_is_new)
        return True

    used_tables = set()
    for table, section, key, condition in plan.picks:
        if met(condition):
            record_pick(state, table, section, key)
            used_tables.add(table)
            if table == "complication":
                state.smooth_turns = 0
            elif table == "flavor":
                state.last_flavor_turn = state.session_turn
    for table in used_tables:
        if table in _STREAKED_TABLES:
            state.seed_streaks[table] = state.seed_streaks.get(table, 0) + 1
    for table, condition in plan.declined:
        if met(condition):
            state.seed_streaks[table] = 0
    # Sync the season marker: whatever note was owed has now ridden a real turn.
    state.last_season_seen = state.season_index()
