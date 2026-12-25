# The Game

A single-player text RPG. A language model tells the story, and you play the main character by typing whatever you want to do. You describe the character, the world and the tone. There is no fixed campaign, script or story path.

The model writes the scenes. Python owns the rules: health, money, time, places, people, quests, gear and fights. The model cannot give you something the rules refuse.

![A harbor town at dusk, with the story in the middle and panels for the world, your character, quests, rumors and bag](screenshots/harbor.webp)

| | |
|---|---|
| ![A rainy cyberpunk megacity in the Neon theme](screenshots/megacity.webp) | ![A desert trading post in the Parchment theme](screenshots/desert.webp) |
| ![A talking forest in the Matcha theme](screenshots/forest.webp) | ![A snowbound library in 1926 in the Wisteria theme](screenshots/library.webp) |

Staged scenes in five of the twelve color themes.

## Run it

You need Python 3.12, Node.js, and an API key from a provider that supports OpenAI-style structured output. A local server such as Ollama also works.

```bash
pip install -r requirements.txt
cd desktop
npm install   # first time only, about 275 MB, all inside desktop/
npm start
```

The game asks for a key the first time you start a story and keeps it in `.env`, which Git ignores. You pay your provider for what you use. [.env.example](.env.example) lists the other settings: the endpoint, the model names, reasoning effort and offscreen planning.

`GAME_PYTHON` picks a different Python for the window to run.

## Play

Type anything a person could try. Click a colored name to see what you know about it. The panels beside the story hold your bag, the people and places you know, your quests, rumors from the region you are in, and a journal of every turn that you can search and reread. Click a panel's title to fold it, or drag the title to move it.

In a fight, click an enemy to strike, press the number on a choice, or type what you want to try. You can brace, run, or give up. Someone who likes you may fight beside you. A brawl kills nobody. Wounds and lost health mend as the days pass.

![A fight on a derelict seed ship, docked under the story, with each enemy's health and what it is about to do](screenshots/fight.webp)

Every turn saves itself, including each round of a fight, so closing the window never costs more than the reply being written.

## How a turn works

```mermaid
flowchart TD
    A[You type] --> B[Python gathers the state and the memories that matter here]
    B --> C[The model writes the scene and proposes changes]
    C -->|It needs an older detail| D[Python looks it up and asks once more]
    D --> C
    C --> E{Do the rules allow it?}
    E -->|No| F[Nothing is kept and your text comes back]
    E -->|Yes, and there is a fight| G[Python runs the rounds, the model tells the aftermath]
    E -->|Yes| H[Turn, state and memories are saved together]
    G --> H
```

**What the model sees.** The rulebook, every past turn word for word, the current state, records tied to this place and to anyone you name, promises with deadlines, and unfinished business. When the past turns grow beyond about 180,000 tokens, the oldest ones are sent as the one-line recap saved with each turn, and the model may ask to look up the full text. Nothing is ever deleted from the save.

**What it remembers.** Each turn can record people, places, items, groups, facts, relationships and open threads. A fact can be hidden from you, disputed, or due at a set time. It can also carry a rule, such as a room held until 18:00. A proposal that does not fit is skipped and the turn is kept.

**Regions.** When you enter a new region, Python draws its name sounds, mood, livelihood and customs from `prompts/region_seeds.toml` and keeps them for the campaign.

**Offscreen.** Every 10 turns, if something is unresolved, a paid background call decides what one or two people elsewhere are planning. The result is a hidden note for the narrator, and news of it can reach you later as a rumor. `WORLD_REVIEWS=0` turns this off.

**Fights.** The model picks a danger level, traits and gear quality. Python sets every number.

## Code

| Path | What it does |
|---|---|
| `game/window.py`, `game/view.py` | Talks to the window in JSON lines, and builds the one snapshot it draws from |
| `game/driver.py` | The turn loop: ask, call the model, apply, save, undo |
| `game/engine.py`, `game/regions.py` | The state and its rules |
| `game/combat.py`, `game/fights.py` | Fight rules, and the fight as the player sees it |
| `game/narrator.py`, `game/calls.py` | Builds prompts, calls the model, retries, stops |
| `game/schema.py` | What the model may answer |
| `game/session.py`, `game/recall.py`, `game/relevance.py` | Chooses what the model is reminded of |
| `game/memory.py`, `game/schema.sql` | The campaign file |
| `game/proposals.py`, `game/consequences.py`, `game/encounters.py` | Writes new memories, timed rules and who was met where |
| `game/world.py` | Offscreen planning |
| `desktop/main.js` | Opens the window and starts Python |
| `desktop/scene.js` | Draws the picture in the World panel from the hour, weather, season and kind of place, in the colors of the theme |
| `desktop/story.js`, `panels.js`, `menus.js`, `app.js`, `ui.js` | The story, the panels, menus, input and fights, and settings |
| `prompts/` | The rulebook, the fight judge, offscreen planning and region seeds |

Each campaign is one SQLite file in `data/campaigns/`. `data/calls.jsonl` keeps one line per model call with its time and token counts. `data/desktop/` holds window settings. Run one copy of the game at a time.

## Tests

```bash
LLM_API_KEY=x python3 -m unittest tests.story tests.fights tests.turns_and_saves tests.character_and_places tests.world_memory
```

They play the real game with a stand-in for the model, in temporary folders, and take about five seconds.
