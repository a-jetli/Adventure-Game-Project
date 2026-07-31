import os
import time
import re
import math
from .schema import (ActionAdjudication, DirectorManifest, FactMerge, LLMResponse,
                     WorldTick)
from .engine import ArcSummary, EngineState, Front, NPCRecord, WorldFact
from .logs import load_region, load_npc
from .stats import CallRecord
from .config import MODEL_NARRATIVE, MODEL_SUMMARY, reasoning_kwargs
from . import director


# ALL authored guidance lives in one tree at the project root: prompts/. The master
# prompt and per-beat playbook at its top, the Director's files (procedures/, tables/,
# pacing.md) beside them, and blueprint packs under prompts/blueprints/<pack>/ (core =
# the genre-neutral fallback every setting gets; a setting slug overrides). Paths are
# relative to the working directory (the game is launched from the project root).
PROMPTS_DIR = "prompts"
TEMPLATES_DIR = os.path.join(PROMPTS_DIR, "blueprints")
SYSTEM_PROMPT_PATH = os.path.join(PROMPTS_DIR, "system_prompt.md")
PLAYBOOK_PATH = os.path.join(PROMPTS_DIR, "playbook.md")

# Sent on the first turn to generate the opening scene. Lean on purpose: the
# craft guidance now rides in the injected "opening" director's note, so this
# just kicks it off and points at the structural fields to set.
SEED_INSTRUCTION = (
    "Begin the game — write the opening scene per the director's note. Set "
    "location, location_is_new, location_type, and location_summary, and give the "
    "player any starting gear (inventory) and coin (coin_delta) their background "
    "implies — a deserter has little, a merchant's clerk has a purse."
)


def load_system_prompt() -> str:
    with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as f:
        return f.read()


def load_situation(situation: str) -> str | None:
    """Return the director's note for a beat from playbook.md (a set of `## <id>`
    sections). Read live each call so the file can be edited mid-play."""
    return director.read_md_section(PLAYBOOK_PATH, situation)


# Whole-word cues for classifying the player's beat, checked in priority order.
# The engine guesses the situation so the matching note can be injected before the
# call; the model still adapts if the guess is off. Matched on word boundaries so
# "move" doesn't fire on "remove" or "up" on "pick up".
_BEAT_CUES = [
    ("orientation", ("where am i", "where are we", "which way", "which ways",
                     "exits", "ways out", "how do i get there", "where can i go",
                     "where do i go")),
    ("survey", ("look around", "looks around", "look about", "what do i see",
                "what can i see", "describe", "surroundings", "survey",
                "long look", "slow look", "good look", "take it all in",
                "take in the", "look the place over", "get my bearings",
                "what is here", "whats here", "what's here")),
    # Undirected discovery — the player offers time and curiosity with no target.
    # Its own beat (not survey/movement): the DM drives and must land a real find.
    # Multi-word "wander around/about/off" fires here; a directed "wander north"
    # still falls through to movement's bare "wander" cue below.
    # ("exploring" spelled out: the shared inflection pattern can't drop the -e.)
    ("explore", ("explore", "exploring", "poke around", "poke about", "nose around",
                 "nose about", "scout", "roam", "wander around", "wander about",
                 "wander off", "stretch my legs", "see the sights",
                 "get a feel for", "see what's around", "see whats around",
                 "see what's about", "see whats about", "see what this place",
                 "see what i can find", "look for anything interesting")),
    # Reaching into memory - answered from the record, never with invented lore.
    ("recall", ("do i know", "what do i know", "what do we know", "do i remember",
                "what do i remember", "try to remember", "have i heard",
                "have i seen", "have i ever", "rack my brain", "think back",
                "recall")),
    # Stopping to think - options laid out, the world held still.
    ("plan", ("make a plan", "think through", "think it through", "think it over",
              "think about my", "weigh my options", "what are my options",
              "consider my options", "size up my options", "plan my", "plan our",
              "plan the", "talk it through", "mull it over", "strategize")),
    ("trade", ("buy", "sell", "purchase", "haggle", "barter", "how much",
               "trade for", "what will you give", "browse the wares", "for sale")),
    ("stealth", ("sneak", "hide", "steal", "pickpocket", "pick the lock", "lockpick",
                 "slip past", "creep", "stay hidden", "tiptoe", "snatch", "swipe",
                 "tail", "keep to the shadows", "in the shadows", "unseen",
                 "without being seen", "out of sight", "slink")),
    ("search", ("search", "examine", "inspect", "investigate", "look at", "look in",
                "look inside", "loot", "rummage", "read", "study", "check")),
    ("dialogue", ("talk", "speak", "ask", "tell", "say", "says", "greet", "shout",
                  "whisper", "answer", "reply", "call out")),
    ("rest", ("rest", "sleep", "camp", "make camp", "nap", "bed down", "take watch",
              "wait", "pass the time", "doze")),
    ("action", ("attack", "fight", "hit", "swing", "strike", "stab", "slash",
                "shoot", "fire", "kill", "punch", "kick", "charge", "lunge", "shove",
                "tackle", "throw", "hurl", "sling", "lob", "chase", "flee",
                "dodge", "parry", "ambush", "block", "confront", "square up", "rush")),
    ("travel", ("journey", "set out", "set off", "travel to", "ride to",
                "make my way to", "march to", "head for")),
    ("movement", ("go", "walk", "head", "travel", "enter", "leave", "climb",
                  "cross", "follow", "approach", "north", "south", "east", "west",
                  "upstairs", "downstairs", "toward", "return", "make for",
                  "make my way", "head out", "head over", "press on", "move to",
                  "move toward", "step out", "step into", "wander")),
]


# Precompiled once: matching runs every turn, so don't rebuild ~150 regexes each call.
# (The commitment/authoring nudge regexes moved to game/director.py with the rest of
# the pacing system; cue_pattern lives there too since procedures share it.)
_BEAT_MATCHERS = [
    (situation, [re.compile(director.cue_pattern(c)) for c in cues])
    for situation, cues in _BEAT_CUES
]


def classify_situation(player_input: str, state: EngineState, is_opening: bool = False) -> str:
    """Pick the director's-note beat for this turn from the player's input."""
    if is_opening:
        return "opening"
    text = player_input.lower().strip()
    # "go in search of X" / "in search of X" is travel intent, not searching the
    # room — neutralize the idiom so the bare "search" cue can't hijack the turn
    # into a "lead with the find" beat when the player is actually leaving.
    text = text.replace("in search of", "toward")
    # A "hide" or "tail" behind an article/possessive is the NOUN (an animal skin,
    # a creature's tail) — neutralize it so it can't fire the stealth verb cue, the
    # way "pocket the hide" was misread as sneaking.
    text = re.sub(r"\b(the|a|an|my|your|his|her|its|their) (hide|tail)\b", r"\1 thing", text)
    if '"' in player_input:  # quoted speech is a strong dialogue signal
        return "dialogue"
    for situation, patterns in _BEAT_MATCHERS:
        if any(p.search(text) for p in patterns):
            return situation
    return "small"


# A dash used as a clause break (em dash, en dash, or a double hyphen) gets a
# space on each side so it never renders glued to its neighbours ("Row—halfway").
# Single hyphens in compound words (watch-house, work-worn) are left untouched.
_DASH_BREAK = re.compile(r"\s*(?:—|–|--)\s*")


def normalize_prose(text: str) -> str:
    """Tidy up the model's text for display: put spaces around dashes used as
    clause breaks, and squeeze any double spaces that creates back down to one.
    Running it twice on the same text changes nothing the second time."""
    if not text:
        return text
    text = _DASH_BREAK.sub(" — ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def _setting_pack(setting: str) -> str:
    """Which templates/<pack>/ folder a setting draws blueprints from. A named
    setting uses its own pack when one has been authored (templates/<slug>/);
    everything else - the default fantasy included - uses the genre-agnostic
    `core` pack, whose blueprints are written as functions (a gathering place,
    a stronghold, the depths) that any world can skin. Every setting gets
    blueprints now; a per-setting pack is an override, not a requirement."""
    s = (setting or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    if slug and os.path.isdir(os.path.join(TEMPLATES_DIR, slug)):
        return slug
    return "core"


# The `aliases:` header line in a blueprint - metadata for matching, never injected.
_ALIAS_LINE = re.compile(r"^aliases:\s*(.*)$", re.IGNORECASE)


def _template_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")


def _alias_match(directory: str, key_slug: str) -> str | None:
    """Find the blueprint whose `aliases:` header claims this tag. The model
    tags a place in the SETTING's own vocabulary ("cantina", "noodle-bar",
    "spaceport"), so exact filenames can't cover it; each core blueprint lists
    the tags it answers to in its first few lines."""
    if not os.path.isdir(directory):
        return None
    for fname in sorted(os.listdir(directory)):
        if not fname.endswith(".md"):
            continue
        path = os.path.join(directory, fname)
        try:
            with open(path, "r", encoding="utf-8") as f:
                for _ in range(4):  # the aliases line sits in the header
                    line = f.readline()
                    if not line:
                        break
                    m = _ALIAS_LINE.match(line.strip())
                    if m:
                        if key_slug in {_template_slug(a) for a in m.group(1).split(",")}:
                            return path
                        break
        except OSError:
            continue
    return None


def load_template(category: str, key: str, setting: str = "") -> str | None:
    """Read an editable blueprint at templates/<pack>/<category>/, matching the
    key against filenames first and then against each file's `aliases:` line.
    Returns None when nothing matches, so injection is always optional. The
    aliases line itself is stripped - it's matching metadata, not guidance."""
    if not key:
        return None
    pack = _setting_pack(setting)
    key_slug = _template_slug(key)
    if not key_slug:
        return None
    directory = os.path.join(TEMPLATES_DIR, pack, category)
    path = os.path.join(directory, key_slug + ".md")
    if not os.path.exists(path):
        path = _alias_match(directory, key_slug)
    if not path:
        return None
    with open(path, "r", encoding="utf-8") as f:
        lines = [l for l in f.read().splitlines() if not _ALIAS_LINE.match(l.strip())]
    return "\n".join(lines).strip() or None


def _named_npc_ids(player_input: str, npcs: dict[str, NPCRecord]) -> list[str]:
    """Ids of known NPCs the player named this turn, so we can pull their card
    even if they aren't the active NPC. Matches on the full display name or any
    distinctive (3+ char) word of it."""
    text = player_input.lower()
    tokens = set(re.findall(r"[a-z0-9]+", text))
    matched = []
    for npc_id, rec in npcs.items():
        name = rec.name.lower()
        if name and name in text:
            matched.append(npc_id)
            continue
        name_words = [w for w in re.findall(r"[a-z0-9]+", name) if len(w) >= 3]
        if name_words and any(w in tokens for w in name_words):
            matched.append(npc_id)
    return matched


def _npc_card(rec: NPCRecord, npcs: dict[str, NPCRecord] | None = None) -> str:
    lines = [f"{rec.label} (id: {rec.id}) [{rec.role or 'unknown role'}] — disposition {rec.disposition}, last seen turn {rec.last_seen_turn}"]
    if rec.location:
        lines.append(f"  whereabouts: {rec.location}")
    if rec.description:
        lines.append(f"  appearance: {rec.description}")
    if rec.voice:
        lines.append(f"  voice: {rec.voice}")
    if rec.temperament:
        lines.append(f"  temperament: {rec.temperament}")
    if rec.facts:
        # Display cap only - the record keeps everything; recall can still surface an
        # old note by reference, and the consolidation pass merges long ledgers.
        shown = rec.facts[-10:]
        older = f"(+{len(rec.facts) - len(shown)} older notes) " if len(rec.facts) > 10 else ""
        lines.append(f"  known: {older}{'; '.join(shown)}")
    # Ties, both directions, so the card carries the person's whole web without
    # the model having to hold every other card at once.
    if npcs:
        def label_of(nid):
            other = npcs.get(nid)
            return other.label if other else nid.replace("-", " ")
        for t in rec.ties:
            lines.append(f"  tie: {t['word']} — {label_of(t['other_id'])}"
                         + (f" ({t['note']})" if t.get("note") else ""))
        for other in npcs.values():
            if other.id == rec.id:
                continue
            for t in other.ties:
                if t["other_id"] == rec.id:
                    lines.append(f"  tie: {other.label} holds them {t['word']}"
                                 + (f" ({t['note']})" if t.get("note") else ""))
    return "\n".join(lines)


# Common words that carry no recall signal — dropped before scoring.
_RECALL_STOPWORDS = frozenset("""
the a an and or but of to in on at by for with from into onto off up down out over under
is are was were be been being am do does did doing have has had having will would shall
should can could may might must not no nor so than then that this these those there here
i you he she it we they me him her us them my your his its our their mine yours
who whom whose which what when where why how all any both each few more most other some such
as if about against between through during before after above below again further once
i'm you're it's don't didn't can't won't get got go goes going went come came take took
say said says look looks looked see saw seen want wants make made just like now still even
""".split())


def _stem(word: str) -> str:
    """Cheap suffix strip so inflections match (dock/docks/docked/docking). Only
    trims when a solid stem remains, so short words pass through untouched."""
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def _content_tokens(text: str) -> list[str]:
    """Break text into lowercase stemmed words of 3+ letters, dropping common
    filler words (the, and, you, ...). What's left are the words worth matching."""
    return [_stem(t) for t in re.findall(r"[a-z0-9]+", text.lower())
            if len(t) >= 3 and t not in _RECALL_STOPWORDS]


def recall_memories(state: EngineState, player_input: str,
                    exclude_texts: set[str] | None = None, k: int = 4) -> list[str]:
    """Look up the few past notes most relevant to what the player just mentioned,
    so a detail from many turns ago comes back into the prompt instead of being
    quietly contradicted. Plain Python, no extra model call.

    It only searches what's already in memory (no reading files off disk): journal
    chapters, world facts, and the facts on each NPC. It scores each note by how
    many distinctive words it shares with the player's input, and returns the top
    few as ready-to-show lines, newest first among ties. This catches a detail the
    player names, not a detail they only hint at in different words."""
    exclude_texts = exclude_texts or set()
    query = set(_content_tokens(player_input))
    if not query:
        return []

    # Build a (label, text, word-set) entry for every past note we could recall.
    notes: list[tuple[str, str, set[str]]] = []
    for ch in state.journal:
        body = f"{ch.get('title', '')}. {ch.get('text', '')}".strip()
        notes.append((f"journal, turn {ch.get('turn', '?')}", body, set(_content_tokens(body))))
    for f in state.world_facts:
        if f.text in exclude_texts:
            continue  # already shown word-for-word in the WORLD FACTS block
        label = "fact" + (f" ({f.location})" if f.location else "")
        # Index the place's name too, so naming a location recalls what happened there.
        notes.append((label, f.text,
                      set(_content_tokens(f"{f.text} {f.location or ''}"))))
    for rec in state.npcs.values():
        for fact in rec.facts:
            body = f"{rec.label}: {fact}"
            notes.append((f"about {rec.label}", body, set(_content_tokens(body))))
        for t in rec.ties:
            other = state.npcs.get(t["other_id"])
            body = (f"{rec.label} — {t['word']} of {other.label if other else t['other_id']}"
                    + (f": {t['note']}" if t.get("note") else ""))
            notes.append((f"about {rec.label}", body, set(_content_tokens(body))))
    # Settled rumors are memory too ("wasn't there talk about the ferry?"); open
    # ones already ride retrieval whole, so only the settled need recalling.
    for r in state.rumors:
        if r.status != "open":
            body = f"talk that proved {r.status}: {r.text}" + (f" ({r.note})" if r.note else "")
            notes.append(("old talk", body, set(_content_tokens(body))))
    # Sealed arcs are the deep past. Index them a PARAGRAPH at a time rather than
    # whole: a matched chapter then returns just the relevant passage (bounded, and
    # actually about what was asked) instead of dumping a whole chapter into the prompt.
    for arc in state.arcs:
        for para in (p.strip() for p in (arc.text or "").split("\n")):
            if len(para) < 40:
                continue  # skip stray fragments/headings
            notes.append((f"chapter “{arc.title}”, turns {arc.turn_start}-{arc.turn_end}",
                          para, set(_content_tokens(para))))

    if not notes:
        return []

    # Count how many notes each word shows up in. A shared word only helps a match
    # if it's distinctive (in no more than ~60% of notes), so a word that's
    # everywhere can't pad the results; rarer shared words count for more (that's
    # what the log below does — fewer notes containing a word means a bigger number).
    total = len(notes)
    word_counts: dict[str, int] = {}
    for _, _, words in notes:
        for w in words:
            word_counts[w] = word_counts.get(w, 0) + 1
    common_word_cutoff = max(1, int(0.6 * total))

    scored = []
    for idx, (label, body, words) in enumerate(notes):
        shared = query & words
        score = sum(math.log((total + 1) / word_counts[w]) for w in shared
                    if word_counts[w] <= common_word_cutoff)
        if score > 0:
            scored.append((score, idx, label, body))
    if not scored:
        return []

    # Best match first; if two tie, the newer note wins (it was added later).
    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    out = []
    for _, _, label, body in scored[:k]:
        snippet = body if len(body) <= 240 else body[:237].rstrip() + "…"
        out.append(f"- [{label}] {snippet}")
    return out


def _trim_log(text: str, keep_recent: int = 2) -> str:
    """Cap a region/NPC markdown log for prompt injection: keep the header, the
    first section (Discovery / First Encounter), and the last few visit sections,
    with a marker for what's skipped. The file on disk stays complete — this only
    bounds what each turn's prompt carries, so a much-visited place can't flood it."""
    parts = text.split("\n## ")
    if len(parts) <= 2 + keep_recent:
        return text
    omitted = len(parts) - 2 - keep_recent
    return ("\n## ".join(parts[:2])
            + f"\n\n(… {omitted} earlier entr{'y' if omitted == 1 else 'ies'} omitted …)"
            + "\n\n## " + "\n## ".join(parts[-keep_recent:]))


def format_search(state: EngineState, term: str,
                  hot_context: list[str] | None = None) -> str:
    """/find — plain substring search across everything the game remembers: the
    recent turns (when the caller passes them), journal chapters, world facts,
    people, quests, and the synopsis. Recent hits come first — if the word is
    still on screen, that's the answer the player wants."""
    t = term.strip().lower()
    if not t:
        return "Find\nUsage: /find <name or phrase>"

    def clip(text: str) -> str:
        text = " ".join(text.split())
        if len(text) <= 160:
            return text
        i = text.lower().find(t)
        start = max(0, i - 60) if i >= 0 else 0
        return ("…" if start else "") + text[start:start + 160].rstrip() + "…"

    hits = []
    for line in reversed(hot_context[-12:] if hot_context else []):
        if t in line.lower():
            hits.append(f"[recent] {clip(line)}")
    for ch in state.journal:
        body = f"{ch.get('title', '')} — {ch.get('text', '')}"
        if t in body.lower():
            hits.append(f"[journal] {clip(body)}")
    for f in state.world_facts:
        if t in f.text.lower() or (f.location and t in f.location.lower()):
            where = f" ({f.location})" if f.location else ""
            hits.append(f"[fact]{where} {clip(f.text)}")
    for rec in state.npcs.values():
        blob = " ".join([rec.label, rec.role or "", rec.location or ""] + rec.facts)
        if t in blob.lower():
            latest = f" — {rec.facts[-1]}" if rec.facts else ""
            hits.append(f"[person] {rec.label}"
                        + (f", at {rec.location}" if rec.location else "") + clip(latest))
    for q in state.quests:
        blob = " ".join([q.title, q.description] + q.stages)
        if t in blob.lower():
            hits.append(f"[quest, {q.status}] {q.title} — {clip(q.stages[-1] if q.stages else q.description)}")
    for r in state.rumors:
        if t in r.text.lower() or t in r.source.lower() or t in r.note.lower():
            tag = "rumor" if r.status == "open" else f"rumor, proved {r.status}"
            hits.append(f"[{tag}] {clip(r.text)}")
    for tk in state.trinkets:
        if tk.text and (t in tk.text.lower() or t in tk.name.lower()):
            hits.append(f"[document: {tk.name}] {clip(tk.text)}")
    for sentence in (state.synopsis or "").split(". "):
        if t in sentence.lower():
            hits.append(f"[story] {clip(sentence)}")
    # Sealed chapters — the deep past stays findable, which is the whole point of
    # filing it instead of crushing it.
    for arc in state.arcs:
        for sentence in (arc.text or "").replace("\n", " ").split(". "):
            if t in sentence.lower():
                hits.append(f"[chapter: {arc.title}] {clip(sentence)}")

    if not hits:
        return f"Find — '{term}'\nNothing recorded mentions that."
    shown = hits[:10]
    more = f"\n(and {len(hits) - 10} more)" if len(hits) > 10 else ""
    return f"Find — '{term}'\n" + "\n".join(f"- {h}" for h in shown) + more


def build_retrieval_context(state: EngineState, player_input: str) -> str:
    """Assemble everything relevant for this turn: the current region log, the
    roster of NPCs present here, deep cards for any NPC in focus or named,
    world facts in scope, and the matching location/dialogue blueprints."""
    blocks = []

    if state.location and state.location != "unknown":
        region_log = load_region(state.location)
        if region_log:
            blocks.append(f"REGION LOG — {state.location}:\n{_trim_log(region_log)}")

    # Established geography out of here — keep layout consistent on return.
    conns = state.connections_from(state.location)
    if conns:
        lines = [f"- {d} → {place}" for d, place in conns.items()]
        blocks.append("CONNECTIONS FROM HERE (established layout — stay consistent):\n" + "\n".join(lines))

    # PEOPLE HERE — everyone the engine thinks is at this location right now, so the
    # model knows who's around even if the player hasn't named them. Capped by
    # recency in a crowded hub; the directory (/people) still lists everyone.
    roster = state.npcs_at(state.location)
    omitted_here = max(0, len(roster) - 8)
    if omitted_here:
        roster = sorted(roster, key=lambda r: -r.last_seen_turn)[:8]
    if roster:
        lines = []
        for rec in roster:
            temper = f"; {rec.temperament}" if rec.temperament else ""
            latest = f"; {rec.facts[-1]}" if rec.facts else ""
            lines.append(f"- {rec.label} (id: {rec.id}) [{rec.role or 'unknown role'}] (disposition {rec.disposition}{temper}{latest})")
        if omitted_here:
            lines.append(f"- (and {omitted_here} others about, in /people)")
        blocks.append("PEOPLE HERE (present at this location):\n" + "\n".join(lines))

    # NPC CARD(S) — deep recall for whoever is in focus or named this turn.
    deep_ids = []
    if state.active_npc:
        deep_ids.append(state.active_npc)
    for npc_id in _named_npc_ids(player_input, state.npcs):
        if npc_id not in deep_ids:
            deep_ids.append(npc_id)
    roles = []
    for npc_id in deep_ids:
        rec = state.npcs.get(npc_id)
        if not rec:
            continue
        if rec.role and rec.role not in roles:
            roles.append(rec.role)
        card = _npc_card(rec, state.npcs)
        prose = load_npc(npc_id)
        if prose:
            card += f"\n  history:\n{_trim_log(prose)}"
        blocks.append(f"NPC CARD — {rec.label}:\n{card}")

    # Rumors in the air: talk, explicitly not truth. The narrator holds the line
    # that some prove false, and only play may close one.
    open_rumors = state.open_rumors()[-8:]
    if open_rumors:
        lines = [f"- [{r.id}] {r.text}" + (f" (heard from {r.source})" if r.source else "")
                 for r in open_rumors]
        blocks.append(
            "RUMORS THE PLAYER HAS HEARD (talk, not truth — some are false or twisted; "
            "decide a rumor's truth only when play genuinely tests it, consistent with "
            "everything established, and set rumor_resolved that turn):\n"
            + "\n".join(lines))

    facts = state.relevant_world_facts(state.location)
    if facts:
        lines = [f"- {f.text}" + (f" ({f.location})" if f.location else "") for f in facts]
        blocks.append("WORLD FACTS (true here / globally — never contradict):\n" + "\n".join(lines))

    # Fronts whose signs the player's words are touching: the hidden truth behind
    # a butterfly effect, so a player who noticed the pattern gets a COHERENT
    # answer instead of an improvised one. Framed as unseen machinery - the model
    # reveals only what the present action would genuinely uncover.
    query_tokens = set(_content_tokens(player_input))
    front_lines = []
    for fr in state.fronts:
        blob = " ".join([fr.title, fr.agenda] + fr.signs)
        if len(query_tokens & set(_content_tokens(blob))) >= 2:
            status = ("has come due/abated" if fr.resolved
                      else f"{fr.clock} steps taken, still in motion")
            front_lines.append(f"- {fr.title}: moving toward {fr.agenda} ({status}). "
                               f"Signs left so far: {'; '.join(fr.signs) or 'none yet'}")
    if front_lines:
        blocks.append(
            "UNSEEN CURRENTS (the machinery behind signs the player may be probing — "
            "they do NOT know any of this; reveal only what their present action "
            "would genuinely uncover, and never name it as a system):\n"
            + "\n".join(front_lines))

    # Pull the handful of past notes most relevant to what the player just
    # mentioned, so old details come back into the prompt. Skip any world fact
    # already shown in the block above so it isn't listed twice.
    recalled = recall_memories(state, player_input, exclude_texts={f.text for f in facts})
    if recalled:
        blocks.append("RELEVANT MEMORIES (recalled by reference — ground truth, may be old):\n"
                      + "\n".join(recalled))

    # Editable blueprints, injected by tag. The engine only knows a location's
    # type and an NPC's role from a previous turn, so first arrivals/meetings
    # fall back to the prompt's baseline guidance.
    setting = state.player.setting
    loc_type = state.location_types.get(state.location)
    loc_tmpl = load_template("locations", loc_type, setting) if loc_type else None
    if loc_tmpl:
        blocks.append(f"LOCATION BLUEPRINT ({loc_type}) — follow this when describing the place:\n{loc_tmpl}")
    for role in roles:
        dlg_tmpl = load_template("dialogue", role, setting)
        if dlg_tmpl:
            blocks.append(f"DIALOGUE BLUEPRINT ({role}) — follow this in their dialogue:\n{dlg_tmpl}")

    return "\n\n".join(blocks) if blocks else "No prior logs retrieved."


# Special marker value handed back for a /use of a story-only item: the main loop
# should play it as a normal turn so the model can narrate it. (This is different
# from returning None, which means "I didn't recognize that command".)
PLAY_AS_ACTION = object()


def handle_local_command(cmd: str, state: EngineState):
    """Resolve a slash command (leading '/' already stripped) to a read-out string.
    Commands are matched EXACTLY on their first word — there's no fuzzy intent
    detection, because the slash makes intent explicit and avoids false positives
    where ordinary prose ('I check the inventory') would trip a read-out.

    Returns: a string to show, PLAY_AS_ACTION for a /use of a narrative item
    (the loop plays it as an LLM turn), or None for an unrecognized command."""
    low = cmd.lower().strip()
    word = low.split()[0] if low else ""

    if word in ("inventory", "inv", "i"):
        return format_inventory_display(state)
    if word in ("hp", "health", "status", "conditions"):
        out = f"{state.player.name}: {state.hp}/{state.max_hp} HP"
        if state.conditions:
            out += "\nRiding on you:"
            for c in state.conditions:
                tags = [t for t, on in (("one use", c.single_use), ("saps", c.saps)) if on]
                out += f"\n- {c.name}" + (f" ({', '.join(tags)})" if tags else "")
                if c.description:
                    out += f" — {c.description}"
        return out
    if word in ("time", "clock", "day", "season"):
        return f"Day {state.day}, {state._time_label()} ({state.season_label()})"
    if word in ("weather", "sky"):
        return f"Weather: {state.weather or 'nothing worth remarking on'}"
    if word in ("coin", "purse", "money", "gold"):
        if state.coin is None:
            return "Purse: — (not tallied yet; it'll be set when money first matters)"
        return f"Purse: {state.coin}"
    if word in ("location", "where"):
        return f"Location: {state.location}"
    if word in ("map", "paths"):
        return format_world_map(state)
    if word in ("quests", "quest", "questlog"):
        return format_quest_log(state)
    if word in ("people", "who", "npcs"):
        return format_npc_directory(state)
    if word in ("chronicle", "world", "facts", "history"):
        return format_world_chronicle(state)
    if word in ("rumors", "rumor", "talk"):
        return format_rumors(state)
    if word == "read":
        return format_read(state, cmd[len("read"):].strip())
    if word in ("recap", "story", "synopsis"):
        return "Story so far\n" + (state.synopsis.strip() or
                                   "It's early yet — not much has happened to recount.")

    if word == "equip":
        item_name = cmd[len("equip"):].strip().lower()
        for w in state.weapons:
            if w.name.lower() == item_name:
                state.equipped_weapon = w
                return f"Equipped: {w.name} (1-{w.damage_range} dmg)"
        for a in state.armor:
            if a.name.lower() == item_name:
                state.equipped_armor = a
                return f"Equipped: {a.name} ({a.armor_value} armor)"
        return f"'{item_name}' not found in inventory."

    if word == "use":
        item_name = cmd[len("use"):].strip()
        match = next((c for c in state.consumables if c.name.lower() == item_name.lower()), None)
        if match is not None:
            # Mechanical effects (heal/harm/maxhp/buff) resolve locally, no API call.
            result = state.apply_consumable_effect(match)
            if result is not None:
                state.consumables.remove(match)
                return result
            # Narrative-only consumable: play it as a real turn so the LLM narrates
            # the effect (and decides whether it's consumed).
            return PLAY_AS_ACTION
        # Not a consumable — a trinket (a charm, a key, a horn) used out in the world
        # has no engine effect, so it also falls through to a narrated turn rather
        # than dead-ending. Anything not actually carried is rejected.
        if any(t.name.lower() == item_name.lower() for t in state.trinkets):
            return PLAY_AS_ACTION
        return f"'{item_name}' isn't something you can use."

    return None


def _spare_names(items, equipped_name: str) -> list[str]:
    """Names of owned items minus the one that's currently equipped. The equipped
    weapon/armor also lives in the owned list (it's auto-equipped on pickup), so
    the Bag should show only the spares — otherwise one sword reads as two."""
    out, skipped = [], False
    for it in items:
        if not skipped and it.name == equipped_name:
            skipped = True
            continue
        out.append(it.name)
    return out


def format_inventory_display(state: EngineState) -> str:
    def names(parts):
        return ", ".join(parts) if parts else "none"

    lines = [
        "Inventory",
        f"Purse: {state.coin if state.coin is not None else '—'}",
        "Equipment:",
        f"- Weapon: {state.equipped_weapon.name} (1-{state.equipped_weapon.damage_range} dmg)",
        f"- Armor:  {state.equipped_armor.name} ({state.equipped_armor.armor_value} armor)",
        "Bag (spares):",
        f"- Weapons: {names(_spare_names(state.weapons, state.equipped_weapon.name))}",
        f"- Armor: {names(_spare_names(state.armor, state.equipped_armor.name))}",
        f"- Consumables: {names([c.name for c in state.consumables])}",
        f"- Trinkets: {names([t.name + (' [written — /read]' if t.text else '') for t in state.trinkets])}",
    ]
    return "\n".join(lines)


def format_quest_log(state: EngineState) -> str:
    if not state.quests:
        return "Quest Log\nNo quests."
    active = [q for q in state.quests if q.status == "active"]
    completed = [q for q in state.quests if q.status == "completed"]
    failed = [q for q in state.quests if q.status == "failed"]
    lines = ["Quest Log"]
    if active:
        lines.append("Active:")
        for q in active:
            lines.append(f"  [{q.title}] {q.description}")
            if q.stages:
                lines.append(f"      progress: {q.stages[-1]}")
    if completed:
        lines.append("Completed:")
        for q in completed:
            lines.append(f"  [{q.title}] {q.description}")
    if failed:
        lines.append("Failed:")
        for q in failed:
            lines.append(f"  [{q.title}] {q.description}")
    return "\n".join(lines)


def _disposition_word(score: int) -> str:
    """A readable label for an NPC's standing toward the player."""
    if score <= -6:
        return "hostile"
    if score <= -2:
        return "wary"
    if score <= 1:
        return "neutral"
    if score <= 5:
        return "friendly"
    return "loyal"


def format_npc_directory(state: EngineState) -> str:
    """The people the player has met: who, where, how they stand, what's known."""
    if not state.npcs:
        return "People\nYou haven't met anyone worth remembering yet."
    lines = ["People you've met"]
    for rec in sorted(state.npcs.values(), key=lambda r: -r.last_seen_turn):
        temper = f", {rec.temperament}" if rec.temperament else ""
        role = f", {rec.role}" if rec.role else ""
        where = f" — at {rec.location}" if rec.location else ""
        lines.append(f"  {rec.label} ({_disposition_word(rec.disposition)}{temper}{role}){where}")
        if rec.facts:
            lines.append(f"      {rec.facts[-1]}")
    return "\n".join(lines)


def format_world_map(state: EngineState) -> str:
    """The paths the player has walked, as a directional map."""
    if not state.location_graph:
        return "Map\nNo paths charted yet — explore and the way between places will be remembered."
    lines = ["Map — paths you've walked"]
    for place in sorted(state.location_graph):
        here = "  (you are here)" if place == state.location else ""
        lines.append(f"{place}{here}")
        for direction, dest in state.location_graph[place].items():
            lines.append(f"    {direction} → {dest}")
    return "\n".join(lines)


def format_rumors(state: EngineState) -> str:
    """Talk the player has heard: the open threads of the grapevine, then how the
    tested ones actually fell out."""
    if not state.rumors:
        return ("Rumors\nNothing worth repeating yet — talk lives where people "
                "gather, and it finds those who listen.")
    lines = ["Rumors — talk you've heard"]
    open_r = state.open_rumors()
    if open_r:
        for r in open_r:
            src = f" — heard from {r.source}" if r.source else ""
            lines.append(f"  ? {r.text}{src}")
    resolved = [r for r in state.rumors if r.status != "open"]
    if resolved:
        lines.append("Settled:")
        for r in resolved:
            mark = "true" if r.status == "true" else "false"
            lines.append(f"  [{mark}] {r.text}" + (f" — {r.note}" if r.note else ""))
    return "\n".join(lines)


def format_read(state: EngineState, target: str) -> str:
    """Reread anything written the player carries. No target lists the documents;
    a target shows the document's full written body, exactly as it was penned."""
    docs = [t for t in state.trinkets if t.text]
    if not target:
        if not docs:
            return "Read\nNothing in your pack carries writing."
        return ("Read — writing you carry\n"
                + "\n".join(f"- {t.name}" for t in docs)
                + "\n(/read <name> to read one)")
    t = target.lower()
    match = (next((d for d in docs if d.name.lower() == t), None)
             or next((d for d in docs if t in d.name.lower()), None))
    if match is None:
        return f"Read\nNothing readable called '{target}' in your pack."
    return f"{match.name}\n{match.text}"


def format_world_chronicle(state: EngineState) -> str:
    """The durable consequences the player has left on the world."""
    if not state.world_facts:
        return "Chronicle\nThe world is much as you found it. Nothing of note has changed by your hand."
    by_place: dict[str, list[str]] = {}
    global_facts: list[str] = []
    for f in state.world_facts:
        if f.location:
            by_place.setdefault(f.location, []).append(f.text)
        else:
            global_facts.append(f.text)
    lines = ["Chronicle — what's changed"]
    if global_facts:
        lines.append("Across the world:")
        for t in global_facts:
            lines.append(f"  - {t}")
    for place, facts in by_place.items():
        lines.append(f"{place}:")
        for t in facts:
            lines.append(f"  - {t}")
    return "\n".join(lines)


def _stream_completion(client, request_kwargs, on_delta):
    """Run a Structured-Outputs request in streaming mode, pushing the growing
    `narrative` field to on_delta as it generates, and return the final parsed
    completion (same object .parse would return). `event.parsed` is the partial
    parsed object; narrative is field #1 so it fills in first."""
    emitted = 0
    # include_usage makes the API emit a final usage chunk, so get_final_completion
    # carries token counts (otherwise streamed turns would record 0 and gut stats).
    with client.chat.completions.stream(**request_kwargs, stream_options={"include_usage": True}) as stream:
        for event in stream:
            if event.type != "content.delta":
                continue
            parsed = event.parsed
            narrative = None
            if isinstance(parsed, dict):
                narrative = parsed.get("narrative")
            elif parsed is not None:
                narrative = getattr(parsed, "narrative", None)
            if isinstance(narrative, str) and len(narrative) > emitted:
                on_delta(narrative[emitted:])
                emitted = len(narrative)
        return stream.get_final_completion()


def call_llm(client, system_prompt, state, hot_context, player_input, model=MODEL_NARRATIVE,
             session_stats=None, force_situation: str | None = None, on_delta=None,
             director_plan: "director.TurnPlan | None" = None) -> LLMResponse:
    context_block = "\n".join(hot_context) if hot_context else "No prior context."
    retrieved_block = build_retrieval_context(state, player_input)
    synopsis_block = state.synopsis.strip() if state.synopsis else "Nothing yet — this is early in the story."

    # Put the director's note for this beat right before the player's input. The
    # model pays most attention to the last thing it reads, so the guidance lands
    # better here than buried up in a long system prompt. force_situation lets the
    # engine set the beat directly (e.g. a defeat aftermath) instead of guessing it
    # from the player's words.
    situation = force_situation or classify_situation(
        player_input, state, is_opening=(player_input == SEED_INSTRUCTION))
    note = load_situation(situation)
    note_block = f"\nDIRECTOR'S NOTE ({situation} beat):\n{note}\n" if note else ""
    # The beat is classified before the response, so we can't yet know whether a
    # move lands somewhere new. Attach the arrival note to movement/travel beats so
    # the model has the depth to paint a first arrival when the move opens onto one.
    if situation in ("movement", "travel"):
        arrival_note = load_situation("arrival")
        if arrival_note:
            note_block += ("\nIF THIS MOVE OPENS ONTO SOMEWHERE NEW, run it as an arrival "
                           f"instead of a quick move:\n{arrival_note}\n")
    # The Director's contribution: the engaged thread's current step, conditional
    # table seeds for this beat, and at most two pacing notes (see game/director.py).
    # Callers that ran the manifest pass hand a plan in; everyone else (the eval
    # suite, defeat/aftermath beats) gets one built here — it's pure Python, and it
    # carries the commitment/reality-check/keep-it-moving nudges that used to be
    # inlined right in this function.
    if director_plan is None:
        director_plan = director.build_turn_plan(state, player_input, situation)
    if director_plan.injection:
        note_block += f"\n{director_plan.injection}\n"
    # The engine has decided the player earned something permanent (it counts the
    # milestones so this can't be talked into existence); the narrator's only job is
    # to NAME it from what they've actually been doing. Landed here, where attention
    # is highest, because a small model otherwise ignores the schema field.
    if state.pending_advancement == "deed":
        note_block += (
            "\nEARNED SOMETHING: their deeds have added up to a lasting change. Set "
            "`advancement` this turn — kind 'skill' for something they've genuinely "
            "gotten better at, or 'reputation' for how people have started to know "
            "them. Draw it from what THIS player has actually been doing, not a "
            "generic perk; keep the name short and concrete ('Steady hands', 'Known "
            "on the docks'). Let it show in the prose — a beat where it lands — "
            "without announcing it as a reward or naming any game mechanic.\n")
    elif state.pending_advancement == "wound":
        note_block += (
            "\nIT COST THEM: they were beaten and lived. Set `advancement` this turn "
            "with kind 'mark' — a lasting scar, ache, limp, or fear they carry out of "
            "it. Short and concrete ('Wary of deep water', 'A shoulder that aches in "
            "cold'). Work it into the prose as something they notice, never as a "
            "reward or a stat.\n")
    tone = state.player.tone.strip() if state.player.tone else "the character's own plain, honest voice"

    # This closing line is the very last thing the model reads before it writes, so
    # it gets the most attention. We use it to remind the model of the two things a
    # small model most often slips on — the beat and the voice. The shape of the
    # reply is handled by Structured Outputs, so it doesn't need restating here.
    user_message = f"""ENGINE STATE:
{state.to_prompt_string()}

STORY SO FAR:
{synopsis_block}

RETRIEVED LOGS:
{retrieved_block}

RECENT CONTEXT:
{context_block}
{note_block}
PLAYER INPUT:
{player_input}

Now write your reply as a {situation} beat, told in this voice — {tone} — without ever
naming, quoting, or restating that instruction; just narrate in it. Give it
the room the director's note allows — full and layered for a descriptive moment,
brisk for a small one; no padding either way. Don't reach for a clever line, and
don't reuse an image or phrase you've already leaned on this scene. Vary your
rhythm and your endings — not every beat needs an ominous image or a portentous
closer; let some land plain and stop."""

    t_start = time.time()
    failure_type = None
    input_tokens = 0
    output_tokens = 0
    result = None

    request_kwargs = dict(
        model=model,
        max_completion_tokens=4000,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user",   "content": user_message},
        ],
        response_format=LLMResponse,
        **reasoning_kwargs(),
    )

    try:
        # Structured Outputs: the API constrains generation to the LLMResponse
        # schema, so the result is guaranteed valid — no prose JSON-policing and no
        # parse/retry. A small model spends its budget on the narrative, not braces.
        # When on_delta is given, stream: `narrative` is field #1 of the schema, so
        # it generates first and we push it to the UI live while the (invisible)
        # state JSON streams after it. The final object is read the same either way.
        if on_delta is not None:
            completion = _stream_completion(client, request_kwargs, on_delta)
        else:
            completion = client.chat.completions.parse(**request_kwargs)
        usage = getattr(completion, "usage", None)  # may be absent on a stream
        input_tokens = usage.prompt_tokens if usage else 0
        output_tokens = usage.completion_tokens if usage else 0
        msg = completion.choices[0].message
        result = msg.parsed
        if result is None:
            failure_type = "refusal" if getattr(msg, "refusal", None) else "incomplete"
    except Exception:
        latency_ms = (time.time() - t_start) * 1000
        if session_stats is not None:
            session_stats.record(CallRecord(
                turn=state.session_turn, player_input=player_input[:120],
                success=False, failure_type=failure_type or "exception",
                retry_succeeded=False, input_tokens=input_tokens,
                output_tokens=output_tokens, latency_ms=latency_ms, model=model,
            ))
        raise

    latency_ms = (time.time() - t_start) * 1000
    if session_stats is not None:
        session_stats.record(CallRecord(
            turn=state.session_turn, player_input=player_input[:120],
            success=result is not None, failure_type=failure_type,
            retry_succeeded=False, input_tokens=input_tokens,
            output_tokens=output_tokens, latency_ms=latency_ms, model=model,
        ))
    if result is None:
        raise RuntimeError(f"structured output failed: {failure_type}")
    result.narrative = normalize_prose(result.narrative)
    return result


SYNOPSIS_SYSTEM_PROMPT = (
    "You maintain a running 'story so far' for an ongoing text RPG — the durable "
    "memory of the whole playthrough. You are given the prior synopsis and the "
    "most recent turns being aged out of the live transcript. Fold the new events "
    "into the synopsis and return the COMPLETE updated synopsis (not just the new "
    "part). Plain prose, a few short paragraphs at most. Preserve what matters for "
    "continuity: named people and places, promises, debts, threats, and bargains, "
    "consequences of what the player did, unresolved threads, and how key "
    "relationships stand. Compress old detail rather than deleting it — keep the "
    "through-line intact. NEVER drop a named person, place, promise, debt, or "
    "unresolved thread: compress the wording, not the facts. As the story grows, "
    "let the synopsis grow to more paragraphs rather than losing its early "
    "chapters. Drop only moment-to-moment scenery that carries no future weight. "
    "Write it so a narrator could read it and continue the story without "
    "contradicting anything."
)


def update_synopsis(client, prior_synopsis: str, evicted_turns: list[str],
                    model=MODEL_SUMMARY, session_stats=None) -> str:
    """Fold the oldest turns (the ones being dropped from recent history) into the
    running "story so far" summary and return the whole updated summary. It keeps
    what matters — people, places, promises, consequences, open threads — and only
    drops passing scenery. On any failure it returns the old summary unchanged, so
    memory is never lost."""
    prior = prior_synopsis.strip() or "(none yet)"
    block = "\n".join(evicted_turns) if evicted_turns else "(no new turns)"
    user_message = (
        f"PRIOR SYNOPSIS:\n{prior}\n\n"
        f"NEW TURNS TO FOLD IN (oldest first):\n{block}\n\n"
        "Return the complete updated synopsis."
    )
    t_start = time.time()
    try:
        response = client.chat.completions.create(
            model=model,
            max_completion_tokens=900,
            **reasoning_kwargs("none"),
            messages=[
                {"role": "system", "content": SYNOPSIS_SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
        )
    except Exception:
        return prior_synopsis
    latency_ms = (time.time() - t_start) * 1000
    if session_stats is not None:
        session_stats.record(CallRecord(
            turn=-1,
            player_input="[synopsis]",
            success=True,
            failure_type=None,
            retry_succeeded=False,
            input_tokens=response.usage.prompt_tokens,
            output_tokens=response.usage.completion_tokens,
            latency_ms=latency_ms,
            model=model,
        ))
    updated = response.choices[0].message.content.strip()
    return updated or prior_synopsis


# ── arc sealing ────────────────────────────────────────────────────────────────
# The synopsis has a fixed size budget, so folding turns into it forever means
# re-compressing the same text every time — early detail thins out and eventually
# disappears. Once it grows past this many characters we stop squeezing and SEAL the
# stretch into an immutable ArcSummary, then start a fresh synopsis from a short
# bridge. Sealed arcs are never rewritten again and stay searchable, so the past is
# retrieved instead of crushed. Chars (not tokens) keeps this dependency-free; ~4
# chars/token, so this trips a little under the 900-token synopsis ceiling.
ARC_SEAL_CHARS = 2800

ARC_SEAL_SYSTEM_PROMPT = (
    "You are closing out a chapter of an ongoing text RPG's durable memory. You are "
    "given the 'story so far' for a stretch of play that is now being sealed — it "
    "will NEVER be rewritten again, so nothing may be lost that a narrator might "
    "need later. Return exactly two parts:\n"
    "TITLE: a short evocative name for this stretch (a few words), on the first line.\n"
    "Then a BRIDGE: two to four sentences, plain prose, capturing ONLY what still "
    "matters going forward — where the player stands right now, who they are entangled "
    "with, and every unresolved thread, promise, debt, or threat that is still open. "
    "The sealed chapter keeps the full history; the bridge is what carries into the "
    "next chapter, so favour open threads over finished ones. No preamble, no markdown."
)


def seal_arc(client, synopsis: str, model=MODEL_SUMMARY, session_stats=None) -> dict | None:
    """Close out the current synopsis stretch. Returns {title, bridge} or None on
    failure (caller then just keeps the synopsis as-is — memory is never lost)."""
    body = (synopsis or "").strip()
    if not body:
        return None
    t_start = time.time()
    try:
        response = client.chat.completions.create(
            model=model,
            max_completion_tokens=400,
            **reasoning_kwargs("none"),
            messages=[
                {"role": "system", "content": ARC_SEAL_SYSTEM_PROMPT},
                {"role": "user", "content": f"STORY SO FAR (the stretch being sealed):\n{body}"},
            ],
        )
    except Exception:
        return None
    if session_stats is not None:
        session_stats.record(CallRecord(
            turn=-1, player_input="[arc-seal]", success=True, failure_type=None,
            retry_succeeded=False, input_tokens=response.usage.prompt_tokens,
            output_tokens=response.usage.completion_tokens,
            latency_ms=(time.time() - t_start) * 1000, model=model,
        ))
    raw = (response.choices[0].message.content or "").strip()
    if not raw:
        return None
    title, _, bridge = raw.partition("\n")
    title = title.strip().lstrip("#").strip(" *\"'")
    if title.lower().startswith("title:"):
        title = title[6:].strip()
    bridge = bridge.strip()
    if bridge.lower().startswith("bridge:"):
        bridge = bridge[7:].strip()
    if not title or not bridge:
        return None
    return {"title": title, "bridge": bridge}


def maybe_seal_arc(client, state, model=MODEL_SUMMARY, session_stats=None) -> bool:
    """Seal the current stretch into an immutable arc if the synopsis has outgrown its
    budget. Mutates `state` (appends to state.arcs, resets state.synopsis to the
    bridge, moves the arc-start markers). Returns True if an arc was sealed.

    Safe by construction: on any failure nothing changes and the synopsis simply keeps
    rolling as it does today.
    """
    if len(state.synopsis or "") < ARC_SEAL_CHARS:
        return False
    sealed = seal_arc(client, state.synopsis, model, session_stats)
    if not sealed:
        return False
    state.arcs.append(ArcSummary(
        title=sealed["title"],
        text=state.synopsis,
        turn_start=state.arc_started_turn,
        turn_end=state.session_turn,
        day_start=state.arc_started_day,
        day_end=state.day,
    ))
    state.synopsis = sealed["bridge"]
    state.arc_started_turn = state.session_turn
    state.arc_started_day = state.day
    return True


CHRONICLER_SYSTEM_PROMPT = (
    "You are the player character keeping a personal travel journal during an "
    "ongoing text RPG. Given the story so far and the most recent events, write "
    "the NEXT short journal entry — three to six sentences, first person, past "
    "tense, as if jotting down what just happened and how it sat with them. "
    "Cover the recent stretch, not the whole history, and don't repeat earlier "
    "entries. Name the people and places that mattered. Write it entirely in this "
    "voice and tone: {tone}. Output exactly two parts: a short evocative TITLE on "
    "the first line, then the entry. No preamble, no quotation marks, no markdown."
)


def write_journal_chapter(client, synopsis: str, recent_events: list[str], tone: str,
                          turn: int, day: int = 0, model=MODEL_SUMMARY,
                          session_stats=None) -> dict | None:
    """Compose one player-facing journal chapter from snapshots of game state.
    Pure read of its string inputs — safe to run on a background thread. Returns
    {turn, day, title, text} or None on failure (a missed chapter is harmless)."""
    spine = synopsis.strip() or "(the story has barely begun)"
    recent = "\n".join(recent_events[-12:]) if recent_events else "(nothing notable yet)"
    system = CHRONICLER_SYSTEM_PROMPT.format(tone=tone or "the character's own plain, honest voice")
    day_line = f"It is day {day} of the journey.\n" if day else ""
    user_message = (
        f"{day_line}STORY SO FAR:\n{spine}\n\nMOST RECENT EVENTS (oldest first):\n{recent}\n\n"
        "Write the next journal entry."
    )
    t_start = time.time()
    try:
        response = client.chat.completions.create(
            model=model,
            max_completion_tokens=320,
            **reasoning_kwargs("none"),
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_message},
            ],
        )
    except Exception:
        return None
    latency_ms = (time.time() - t_start) * 1000
    if session_stats is not None:
        session_stats.record(CallRecord(
            turn=-1, player_input="[chronicle]", success=True, failure_type=None,
            retry_succeeded=False, input_tokens=response.usage.prompt_tokens,
            output_tokens=response.usage.completion_tokens, latency_ms=latency_ms, model=model,
        ))
    raw = (response.choices[0].message.content or "").strip()
    if not raw:
        return None
    title, _, body = raw.partition("\n")
    title = title.strip().lstrip("#").strip(" *\"'") or "Journal entry"
    body = normalize_prose(body.strip()) or title
    return {"turn": turn, "day": day, "title": title, "text": body}


ADJUDICATOR_SYSTEM_PROMPT = (
    "You are the judge of one described action in a fight, in a solo text RPG. The "
    "player typed something freeform: a trick, a threat, a stunt, a working. Decide "
    "what actually happens and hand back a verdict.\n\n"
    "YOU JUDGE THE FICTION. THE ENGINE OWNS THE NUMBERS. You never set damage, "
    "duration, or a level: you say how well it worked (verdict) and how big it was "
    "(intensity), and the engine turns that into numbers. A number from you would be "
    "thrown away.\n\n"
    "HOW TO JUDGE:\n"
    "- Weigh the attempt against the WORLD, not against how good it sounded. The same "
    "sentence lands differently in a downpour, in a crowded room, against something "
    "already burning, or on stone. Terrain, weather, cover, and what the target IS all "
    "count.\n"
    "- Weigh it against what the character has ESTABLISHED. The CAN DO list is "
    "exhaustive. If they draw on something that isn't on it, the verdict is `fizzles`: "
    "nothing answers, and they're untrained, not wrong to try. Set capability_used to "
    "null for anything a person could simply attempt (kicking a brazier, a bluff, "
    "throwing sand) and only name a capability that is actually listed.\n"
    "- Anyone can TRY anything. Never refuse an attempt, never scold, never break the "
    "fiction to explain a rule. An attempt that can't work just doesn't work, in the "
    "world's own terms.\n"
    "- Physics and plausibility bind harder than enthusiasm. Ambition is not power: a "
    "novice reaching for something huge gets `partial` or `fizzles`, not `major`.\n"
    "- `backfires` is for a real misjudgment (an explosion in a closed space, a bluff "
    "to someone who knows better), not bad luck. Use it sparingly; it hurts the player.\n"
    "- `submit` is for talking, frightening, or shaming someone out of the fight. Use it "
    "whenever it fits; the engine decides whether they're beaten enough for it to land, "
    "so you don't have to.\n"
    "- Scale honestly. `major` is rare and costly. Most good ideas are `moderate`.\n\n"
    "GENRE: whatever the setting is. The same judgment serves a hedge-witch's working, a "
    "netrunner's ICE-breaker, a jammed clockwork limb, a thrown lantern, or a lie. Name "
    "effects in the world's own words (effect_label), never in generic game terms.\n\n"
    "NARRATION: one or two sentences, present tense, second person, in the story's "
    "voice. It is printed to the player exactly as you write it. Narrate what happens, "
    "not what you decided. Never mention verdicts, tiers, rules, or numbers."
)


def run_adjudication(client, action_text: str, state_block: str, enemy_block: str,
                     capability_block: str, scene_block: str = "",
                     model=MODEL_NARRATIVE, session_stats=None) -> ActionAdjudication | None:
    """Judge one freeform combat action. The ONE call combat makes, and only when the
    player does something creative: the plain buttons never come through here.

    Uses MODEL_NARRATIVE on purpose. This is judgment, not bookkeeping, so its quality
    should track the narrative model and improve when that gets bumped.

    Returns None on any failure; the caller treats that as the round slipping away
    rather than as a free hit, so a dead API can't be farmed for damage."""
    user_message = (
        f"THE FIGHT:\n{scene_block or '(no notable surroundings recorded)'}\n\n"
        f"THE PLAYER:\n{state_block}\n\n"
        f"WHAT THEY CAN DO (exhaustive; anything else is untrained):\n"
        f"{capability_block}\n\n"
        f"ENEMIES (use these exact ids for target_id):\n{enemy_block}\n\n"
        f"WHAT THE PLAYER JUST DESCRIBED DOING:\n{action_text}\n\n"
        "Judge it."
    )
    t_start = time.time()
    try:
        completion = client.chat.completions.parse(
            model=model,
            max_completion_tokens=600,
            messages=[
                {"role": "system", "content": ADJUDICATOR_SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            response_format=ActionAdjudication,
            **reasoning_kwargs(),
        )
    except Exception:
        return None
    latency_ms = (time.time() - t_start) * 1000
    if session_stats is not None:
        usage = getattr(completion, "usage", None)
        session_stats.record(CallRecord(
            turn=-1, player_input="[adjudicate]", success=True, failure_type=None,
            retry_succeeded=False,
            input_tokens=getattr(usage, "prompt_tokens", 0) if usage else 0,
            output_tokens=getattr(usage, "completion_tokens", 0) if usage else 0,
            latency_ms=latency_ms, model=model,
        ))
    return completion.choices[0].message.parsed


DIRECTOR_MANIFEST_SYSTEM_PROMPT = (
    "You keep the thread ledger for a solo text RPG, between the player's input and "
    "the narrator's reply. A THREAD is a longer undertaking with steps — an "
    "apprenticeship, an investigation, a paid job. You are shown the running threads "
    "with their steps, any offered thread shapes the player's words hinted at, the "
    "recent turns, and what the player just typed. You decide three things and "
    "nothing else:\n"
    "- thread: the ONE running thread this turn engages, or the ONE offered shape "
    "the player is starting, by exact id. An offered shape is only shown because the "
    "player's words matched it THIS turn — if their input plainly asks for or begins "
    "that undertaking (asking to be taught, taking a job, starting to dig into a "
    "mystery, seeking to join something), return its id; that IS the clear case. "
    "Return null only when the match was incidental — a stray verb, idle talk, "
    "someone else's undertaking — or the turn is about something else entirely.\n"
    "- completed_stages: step ids whose done-when condition the story has now "
    "CLEARLY met, judged from what has ALREADY happened in the recent turns — never "
    "from what the player merely announces or wishes. Be conservative: completing a "
    "step early skips story the player would have enjoyed. Usually empty or one id.\n"
    "- abandoned: true only when the player has plainly walked away from the engaged "
    "thread, or its dies-when line has come true.\n"
    "Some offered shapes carry a rarity. UNCOMMON needs real, stated intent - never a "
    "stray verb. RARE opens only on unmistakable intent AND fiction that has genuinely "
    "put the thing within reach: wanting the ear of a throne is not the same as having "
    "a road to it. When a rare shape isn't in reach yet, return null - the wanting can "
    "still play out in prose without a ledger entry.\n"
    "Use only the exact ids you were given. When unsure, return null and nothing "
    "completed — a missed beat costs nothing; a wrong one derails the story."
)


def _manifest_threads_block(state: EngineState, procedures: dict) -> str:
    """The running threads as the manifest judge sees them: each step with its
    done-when line, done steps marked, plus the thread's dies-when condition."""
    lines = []
    for t in state.threads:
        proc = procedures.get(t.procedure_id)
        if proc is None:
            continue
        lines.append(f"- RUNNING: {proc.id}")
        for s in proc.stages:
            if s.id in t.done_stages:
                lines.append(f"    {s.id} [done]")
            else:
                flags = " (optional)" if s.optional else ""
                exit_bit = f" — done when: {s.exit}" if s.exit else ""
                lines.append(f"    {s.id}{flags}{exit_bit}")
        if proc.abort:
            lines.append(f"    dies when: {proc.abort}")
    return "\n".join(lines)


def run_manifest(client, state: EngineState, hot_context: list[str], player_input: str,
                 openable: list[str], procedures: dict,
                 model=MODEL_NARRATIVE, session_stats=None) -> DirectorManifest | None:
    """The small first-pass call of a two-pass turn: judge which thread this turn
    touches and whether a step finished. Gated by director.manifest_gate, so
    ordinary turns never pay for it. Uses MODEL_NARRATIVE on purpose — this is
    judgment, and its quality should track the narrative model.

    Returns None on any failure; the caller treats that as 'nothing engaged',
    so a dead API can never advance or open a thread."""
    threads_block = _manifest_threads_block(state, procedures)
    rarity_tags = {
        "uncommon": " [UNCOMMON - real intent only]",
        "rare": " [RARE - unmistakable intent AND within genuine reach]",
    }
    offered = []
    for pid in openable:
        proc = procedures.get(pid)
        if proc:
            offered.append(f"- OFFERED: {proc.id}{rarity_tags.get(proc.rarity, '')} — "
                           f"{proc.blurb or proc.label}")
    recent = "\n".join(hot_context[-6:]) if hot_context else "(the story is just beginning)"
    user_message = (
        f"RUNNING THREADS:\n{threads_block or '(none)'}\n\n"
        f"OFFERED SHAPES (the player's words hinted at these):\n"
        f"{chr(10).join(offered) or '(none)'}\n\n"
        f"RECENT TURNS (oldest first):\n{recent}\n\n"
        f"PLAYER INPUT THIS TURN:\n{player_input}\n\n"
        "Judge the ledger."
    )
    t_start = time.time()
    try:
        completion = client.chat.completions.parse(
            model=model,
            max_completion_tokens=500,
            messages=[
                {"role": "system", "content": DIRECTOR_MANIFEST_SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            response_format=DirectorManifest,
            **reasoning_kwargs(),
        )
    except Exception:
        return None
    if session_stats is not None:
        usage = getattr(completion, "usage", None)
        session_stats.record(CallRecord(
            turn=state.session_turn, player_input="[manifest]", success=True,
            failure_type=None, retry_succeeded=False,
            input_tokens=getattr(usage, "prompt_tokens", 0) if usage else 0,
            output_tokens=getattr(usage, "completion_tokens", 0) if usage else 0,
            latency_ms=(time.time() - t_start) * 1000, model=model,
        ))
    return completion.choices[0].message.parsed


CONSOLIDATOR_SYSTEM_PROMPT = (
    "You compact the OLDEST stretch of a ledger of established facts from an ongoing "
    "text RPG. Merge overlapping, superseded, and fragmentary entries into fewer, "
    "plainer lines. HARD RULES: never invent anything; never lose a name, place, "
    "debt, promise, number, or consequence - compress the wording, not the facts; "
    "keep an entry's location tag when its merged sources share one, else null; "
    "return STRICTLY FEWER lines than you were given. These lines are ground truth "
    "a narrator must be able to rely on afterward."
)


def run_consolidation(client, lines: list[str], model=MODEL_SUMMARY,
                      session_stats=None) -> FactMerge | None:
    """One compaction call over a ledger's oldest lines. Pure read of its inputs -
    safe on a background thread. None on failure (nothing changes; the ledger just
    stays long until the next pass)."""
    body = "\n".join(f"- {ln}" for ln in lines)
    t_start = time.time()
    try:
        completion = client.chat.completions.parse(
            model=model,
            max_completion_tokens=600,
            messages=[
                {"role": "system", "content": CONSOLIDATOR_SYSTEM_PROMPT},
                {"role": "user", "content": f"THE OLDEST ENTRIES (merge these):\n{body}"},
            ],
            response_format=FactMerge,
            **reasoning_kwargs("none"),  # pure compaction; no reasoning needed
        )
    except Exception:
        return None
    if session_stats is not None:
        usage = getattr(completion, "usage", None)
        session_stats.record(CallRecord(
            turn=-1, player_input="[consolidate]", success=True, failure_type=None,
            retry_succeeded=False,
            input_tokens=getattr(usage, "prompt_tokens", 0) if usage else 0,
            output_tokens=getattr(usage, "completion_tokens", 0) if usage else 0,
            latency_ms=(time.time() - t_start) * 1000, model=model,
        ))
    return completion.choices[0].message.parsed


WORLD_DIRECTOR_SYSTEM_PROMPT = (
    "You are the unseen director of a living world in a solo text RPG. Between the "
    "player's scenes the world keeps turning on its own. Given the story so far, the "
    "established world facts, the people known, and the open quests, propose ONE or "
    "TWO small developments that advance threads ALREADY in motion while the player "
    "is elsewhere: an NPC acts on a known grudge or goal, travels somewhere, a planted "
    "tension escalates or cools, word spreads. STRICT RULES — only use people, places, "
    "and quests that already exist (reuse the exact NPC ids and quest ids given); never "
    "invent new named characters or locations; never change the player's health, "
    "inventory, or position; never contradict an established fact. Keep developments "
    "quiet and plausible — the world breathing, not a plot twist. If nothing should "
    "change yet, return an empty developments list.\n\n"
    "FRONTS — the world's slow weather. A front is a threat or opportunity with its own "
    "agenda (a gang consolidating the docks, a sickness moving upriver, a rival outfit "
    "growing bold), built ONLY from people, places, and tensions play has already "
    "created — never invented from nothing. At most ONE front move per tick, and most "
    "ticks should make none: open a front only when the story has genuinely grown the "
    "material for it; advance one by a single step, and every advance MUST plant one "
    "visible sign in the world through its sign field — something a person standing "
    "there could notice, never narration of intent; resolve one when it comes due or "
    "abates, with a final sign. A front marked as at its final step must come due or "
    "abate now. Fronts are never named as fronts anywhere: the player only ever meets "
    "the signs."
)


def apply_front_move(state: EngineState, move) -> str | None:
    """Fold the tick's front move into the ledger, every rule enforced here: the cap
    on live fronts, the per-front cooldown, the climax, and the sign requirement.
    A move that breaks a rule is silently dropped (a missed move costs nothing).
    Returns a summary line for the debug log, or None. Game thread only."""
    fid = re.sub(r"[^a-z0-9]+", "-", (move.front_id or "").lower()).strip("-")
    if not fid:
        return None
    if move.action == "open":
        if (len(state.live_fronts()) >= state.MAX_FRONTS or state.find_front(fid)
                or not move.title.strip() or not move.agenda.strip()):
            return None
        state.fronts.append(Front(
            id=fid, title=move.title.strip(), agenda=move.agenda.strip(),
            created_turn=state.session_turn, last_advanced_turn=state.session_turn,
        ))
        return f"front opened: {move.title.strip()}"
    front = state.find_front(fid)
    if front is None or front.resolved:
        return None
    if move.action == "advance":
        moved_recently = (state.session_turn - max(front.created_turn, front.last_advanced_turn)
                          < state.FRONT_COOLDOWN_TURNS)
        sign = (move.sign or "").strip()
        if moved_recently or front.clock >= state.FRONT_CLIMAX or not sign:
            return None
        front.clock += 1
        front.last_advanced_turn = state.session_turn
        front.signs.append(sign)
        loc = (move.sign_location or "").strip() or None
        if not any(f.text == sign and f.location == loc for f in state.world_facts):
            state.world_facts.append(WorldFact(text=sign, location=loc,
                                               turn=state.session_turn))
        return f"front advanced ({front.clock}/{state.FRONT_CLIMAX}): {sign}"
    if move.action == "resolve":
        front.resolved = True
        sign = (move.sign or "").strip()
        if sign:
            loc = (move.sign_location or "").strip() or None
            if not any(f.text == sign and f.location == loc for f in state.world_facts):
                state.world_facts.append(WorldFact(text=sign, location=loc,
                                                   turn=state.session_turn))
        return f"front resolved: {front.title}" + (f" — {sign}" if sign else "")
    return None


def run_world_tick(client, synopsis: str, facts_block: str, npcs_block: str,
                   quests_block: str, recent_block: str = "", fronts_block: str = "",
                   model=MODEL_SUMMARY, session_stats=None) -> WorldTick | None:
    """Ask the world-director for 1–2 offscreen developments on EXISTING entities,
    plus at most one front move. Pure read of its string inputs — safe on a
    background thread. Returns a WorldTick (possibly empty) or None on failure
    (a missed tick is harmless)."""
    spine = synopsis.strip() or "(the story has barely begun)"
    user_message = (
        f"STORY SO FAR:\n{spine}\n\n"
        f"ESTABLISHED WORLD FACTS:\n{facts_block or '(none)'}\n\n"
        f"PEOPLE KNOWN (use these exact ids):\n{npcs_block or '(none)'}\n\n"
        f"OPEN QUESTS (use these exact ids):\n{quests_block or '(none)'}\n\n"
        f"FRONTS IN MOTION (use these exact ids; one move at most, most ticks none):\n"
        f"{fronts_block or '(none brewing — you may open ONE if play has made real material for it)'}\n\n"
        f"RECENT EVENTS (what the player just did — react to this, don't repeat it):\n"
        f"{recent_block or '(nothing notable yet)'}\n\n"
        "Propose the next developments (or an empty list)."
    )
    t_start = time.time()
    try:
        completion = client.chat.completions.parse(
            model=model,
            max_completion_tokens=500,
            messages=[
                {"role": "system", "content": WORLD_DIRECTOR_SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            response_format=WorldTick,
            **reasoning_kwargs(),  # judgment (offscreen developments) — global level
        )
    except Exception:
        return None
    latency_ms = (time.time() - t_start) * 1000
    if session_stats is not None:
        usage = getattr(completion, "usage", None)
        session_stats.record(CallRecord(
            turn=-1, player_input="[world-tick]", success=True, failure_type=None,
            retry_succeeded=False,
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
            latency_ms=latency_ms, model=model,
        ))
    return completion.choices[0].message.parsed


def apply_world_tick(state: EngineState, tick: WorldTick) -> list[str]:
    """Fold offscreen developments into EXISTING state only — never creates a new
    named NPC or place, never touches the player's hp/inventory/position. Returns
    the summaries actually applied (for logging). Caller must be the sole state
    writer (the game thread)."""
    applied = []
    if getattr(tick, "front", None) is not None:
        front_summary = apply_front_move(state, tick.front)
        if front_summary:
            applied.append(front_summary)
    for d in tick.developments[:2]:  # defensive cap
        did = False
        if d.world_fact and d.world_fact.strip():
            text = d.world_fact.strip()
            loc = (d.world_fact_location or "").strip() or None
            if not any(f.text == text and f.location == loc for f in state.world_facts):
                state.world_facts.append(WorldFact(text=text, location=loc, turn=state.session_turn))
                did = True
        if d.npc_id and d.npc_id in state.npcs:  # EXISTING npc only — no spawning
            rec = state.npcs[d.npc_id]
            if d.npc_new_location and d.npc_new_location.strip():
                rec.location = d.npc_new_location.strip()
                did = True
            if d.npc_note and d.npc_note.strip() and d.npc_note.strip() not in rec.facts:
                rec.facts.append(d.npc_note.strip())
                did = True
        if d.quest_id and d.quest_stage and d.quest_stage.strip():
            for q in state.quests:
                if q.id == d.quest_id and q.status == "active":
                    q.stages.append(d.quest_stage.strip())
                    did = True
                    break
        if did:
            applied.append(d.summary.strip())
    return applied


def generate_recap(client, state, hot_context: list[str], model=MODEL_SUMMARY, session_stats=None) -> str | None:
    """A short 'previously...' recap shown when a save is resumed. Returns None
    on failure so a recap is never allowed to block loading the game."""
    recent = "\n".join(hot_context[-6:]) if hot_context else "No prior events recorded."
    active_quests = ", ".join(q.title for q in state.quests if q.status == "active") or "none"
    story_so_far = state.synopsis.strip() or "(nothing recorded yet)"
    user_message = (
        f"Returning player: {state.player.name}\n"
        f"Current location: {state.location}\n"
        f"Open objectives: {active_quests}\n"
        f"Story so far:\n{story_so_far}\n\n"
        f"Most recent events (oldest to newest):\n{recent}\n\n"
        "Write the recap."
    )
    try:
        t_start = time.time()
        response = client.chat.completions.create(
            model=model,
            max_completion_tokens=180,
            **reasoning_kwargs("none"),
            messages=[
                {"role": "system", "content": "You write a brief 'previously...' recap for a player returning to a text RPG. Two to four sentences, second person, present tense. Remind them where they are, what just happened, and any thread left open. Plain prose, no preamble, no bullet points, no quotation marks around the whole thing."},
                {"role": "user", "content": user_message},
            ],
        )
        latency_ms = (time.time() - t_start) * 1000
        if session_stats is not None:
            session_stats.record(CallRecord(
                turn=-1,
                player_input="[recap]",
                success=True,
                failure_type=None,
                retry_succeeded=False,
                input_tokens=response.usage.prompt_tokens,
                output_tokens=response.usage.completion_tokens,
                latency_ms=latency_ms,
                model=model,
            ))
        return normalize_prose(response.choices[0].message.content.strip())
    except Exception:
        return None
