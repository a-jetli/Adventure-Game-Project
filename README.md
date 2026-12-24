# The Game

This is a single-player RPG with a terminal UI where an LLM acts as the narrator and you play as the main character. You can describe your character, setting, and narrative voice. There is no fixed campaign or story path. The Python engine tracks places, people, quests, equipment, and combat, then supplies relevant context to the LLM each turn. Its game mechanics still have rules and defaults, so an unusual setting may not fit every mechanic perfectly.


## How a turn works

The LLM doesn't directly control game state. It returns a structured response with narration and proposed changes; the engine checks and applies those changes. The flow looks roughly like this:

```mermaid
flowchart TD
    A[Player input] --> B[Build context from state and stored memory]
    B --> D{Send to LLM -> Ask if enough context to narrate this turn}
    D -->|No| E[Requests for additional memory]
    E --> F[Look up engine records and ask one more time]
    F --> G[Return narration and proposed changes]
    D -->|Yes| G
    G --> H[Validate changes and resolve game rules]
    H --> I[Save the completed turn and its effects together]
    I --> J[Queue older turns for background work]
```

### Source history

Just the verbatim turns containing the player input, the LLM's narration, all proposed/accepted state changes, and any combat information. These are kept verbatim so compaction or summarization never replaces the original record.

Examples below show selected SQLite fields as JSON, with shortened IDs.

```json
{"id": 52, "player_input": "Retreat!", "narrative": "You flee. The bear stays in the cave."}
```

### World memory

This is a broader overview of what has been introduced into the world. Locations, people, creatures, items, and factions have permanent IDs and live in SQLite tables. Names and nicknames can refer to the same ID. World memory also stores paths between places, relationships, and facts. An open plot thread from ten locations ago can be stored and revisited here.

The LLM proposes new entities and facts, and the engine saves accepted records with that turn. The LLM can also propose hidden facts, such as a trap the player has not discovered. The engine stores them and can pass them back to the LLM without showing them in player-facing fact lists. Hidden facts are not encrypted; opening the database or full campaign audit export can reveal them.

```json
{"subject_id": "loc:cave", "text": "The bear remains here.", "visibility": "known", "source_turn_id": 52}
```

### Story memory

A background model turns earlier source history into named events with short summaries and links to the originals. A fight might become an event recording the conflict, survivors, and what was gained or lost.

Each event has a summary. Related events can belong to an arc, which has its own summary and ordered event list. These give the engine and LLM an index to search. The background worker proposes events from source turns and refreshes arc summaries from linked events and their original turns, not from the previous arc summary alone. The game loop checks and saves its proposals.

```json
{"title": "Cave retreat", "summary": "The player fled, leaving the bear alive.", "first_turn_id": 52, "last_turn_id": 52}
```

### Context comes from all three sources

```mermaid
flowchart TD
    Source[Source history: exact turns]
    Story[Story memory: events and arcs]
    World[World memory: entities and facts]
    Source --> Context[Select context for this turn]
    Story --> Context
    World --> Context
    Context --> LLM[LLM narrator]
```

## Batch based summaries

A batch is a saved job for the background worker.

```text
31 turns awaiting summarization
        |
        +-- oldest 15 --> saved job --> background LLM proposal
        |                                      |
        |                           game loop checks and accepts
        |                                      |
        |                           story events, optional arcs,
        |                           added facts and thread updates
        |
        +-- newest 16 remain recent after acceptance

All 31 original turns remain in source history.
```
When unsummarized history exceeds 30 turns, the engine queues the oldest 15. One background worker per campaign processes them while play continues. It returns proposed records rather than writing to the save itself. When the player next submits input, the game loop checks the result and saves accepted memory before building the next prompt. It does not wait another 30 turns. Keeping these writes in the game loop prevents background work from changing records midway through a turn.

Until acceptance, those turns remain eligible for the recent transcript, subject to the prompt budget. After three unsuccessful worker attempts, the engine creates a basic event from source excerpts. The original turns remain stored in either case.

### Encounter history

The game records visits, physical meetings and acquisitions as they happen. The narrator can see first and last encounters and the last confirmed place. A remote call does not count as a meeting. Existing saves start recording encounters on the next completed turn. Earlier turns remain searchable.

## World reviews

`WORLD_REVIEWS=1` enables background world reviews by default. Every 10 completed turns, a review runs only if relevant state changed and the campaign has unresolved matters and eligible offscreen subjects.

Reviews use `MODEL_SUMMARY`, which can incur extra charges, and a failed review may retry. Python checks each background proposal, stores at most two hidden plans or developments, and makes no direct mechanical changes. Set `WORLD_REVIEWS=0` and restart to disable reviews. Story summaries will continue.

## Context injection to the LLM

Each narrator call gets the system rules, a compact event and story arc index, recent turns in chronological order, current engine state, local world records, selected older memories, and the player's input.

Location IDs and connections identify local information. The first narrator call also includes relevant carried items. When the player uses an established name or alias, the engine includes linked records automatically. Broader word search happens when the LLM privately requests more information. It can request entities, events, arcs, or source excerpts before one final response. Its instructions encourage a lookup when an established detail could affect the turn, rather than guessing or avoiding that part of the story.

The input ceiling is an estimated 64,000 tokens, including 3,200 reserved for headroom, to limit per-turn cost and latency. Sections have their own allowances; excess text is dropped or shortened for that call, not deleted from the save. The second call uses the same ceiling. Change `INPUT_CEILING`, `SAFETY_HEADROOM`, and the relevant section budgets in `game/packet.py`, then restart. Keep the chosen model's input and output limits in mind. Unused space stays empty.

## Code and saves

| Code | Responsibility |
|---|---|
| `game/tui.py`, `game/driver.py` | Terminal interface and gameplay loop |
| `game/engine.py`, `game/game_logic.py` | Game rules, prompt construction, and LLM calls |
| `game/schema.py` | Structured responses and memory proposals |
| `game/session.py` | One live campaign and acceptance of background results |
| `game/memory.py` | Database records, lookups, saved jobs, and worker calls |
| `game/encounters.py`, `game/world.py` | Encounter history and background world reviews |
| `game/packet.py` | Prompt layout and size limits |

Saves live in `data/campaigns/`, readable exports in `data/exports/`, and optional diagnostics in `data/diagnostics/`. `GAME_DATA_DIR` changes that root. SQLite is authoritative; editing a Markdown export does not change a save. Run only one game process against a given campaign file.

The engine saves a completed turn, state changes, and accepted memory records together. Mechanical `/use` and `/equip` commands save immediately. A failed save restores the previous state, although narration that already streamed cannot be retracted. Memory is not a guarantee of perfect continuity: a model can omit a detail or misread a record.


## Run it

Use Python 3.12 and an API provider that supports the structured responses the game requests.

```bash
git clone https://github.com/a-jetli/Adventure-Game-Project.git
cd Adventure-Game-Project
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 game_tui.py
```

On Windows, activate with `.venv\Scripts\activate`. Run from the project root.

### Bring your own API key or local model

The game does not include API access or credits. First launch offers provider selection and a masked key-entry box. Alternatively, copy [.env.example](.env.example) to `.env` in the project root and fill it in:

- `LLM_API_KEY`: your provider's key. `OPENAI_API_KEY` is also supported.
- `LLM_BASE_URL`: leave blank for OpenAI, or set your provider's OpenAI-compatible endpoint.
- `MODEL_NARRATIVE` and `MODEL_SUMMARY`: model names available through that provider.
- `LLM_REASONING_EFFORT`: defaults to `low`; leave empty if the provider does not support this option.
- `WORLD_REVIEWS`: defaults to `1`; set `0` and restart to disable background world reviews without affecting summaries.

Your provider and models must support the structured responses the game uses; an OpenAI-compatible URL alone does not guarantee compatibility. A local model still needs a compatible server. You are responsible for any provider charges.

`game/config.py` reads the project-root `.env` and creates the client. Put credentials in `.env`, not in Python files or this README. `.env` is ignored by Git; `.env.example` contains placeholders only. The key is sent to the configured provider for authentication, so check the endpoint before supplying it. At startup, process environment variables take precedence; saving settings in the app reloads `.env`.

New game opens a free-text form for your name, background, setting, tone, and extra notes. Gray examples are suggestions, not presets. Leave the setting blank for medieval fantasy, or describe any world you want. Your setting, tone, and notes are saved and included in both the engine-state text and system prompt on every narrator call. There are no starter classes, sheet imports, or character carry-over steps.

Use `/tutorial` for an introduction and `/help` for commands. `/inventory`, `/people`, `/quests`, and `/chronicle` show what the campaign has recorded.

Type `/` to see matching commands; Right Arrow accepts the inline completion. Click an underlined name to read its description and nicknames in Inspect, below World. Use your terminal's font or zoom settings to enlarge the interface.
