# Text based adventure game

A text based RPG where an LLM plays the role of narrator. You decide your characters name, the setting, the genre (Fantasy? Cyberpunk? Pirate ships?) and the model takes over the rest. The model writes the world, the scenes, and the characters, and decides when a fight breaks out. There is no set script, you have complete narrative freedom and the model will build the world around your decisions and remembers places and decisions you make along the way.

> **Work in progress.** This is a personal project I'm still working on. Currently, the default LLM model call is to GPT 5.4-nano to preserve low costs and allow me to test runs quickly. Upgrading the model to 5.4-mini or higher noticeably improved narrative quality but comes at a higher cost and potentially higher latency. Changing the model is an easy swap so you can bring your own model.

## Requirements

- Python 3.9 or newer (developed on 3.12)
- An API key from OpenAI (or another OpenAI compatible provider)
- Four Python packages, all installed by the command below:
  - `textual` runs the terminal UI
  - `pydantic` defines and validates the game state
  - `python-dotenv` reads your `.env` settings
  - `openai` talks to the model (any OpenAI compatible endpoint uses it

## Run it

```bash
git clone https://github.com/a-jetli/Adventure-Game-Project.git
cd Adventure-Game-Project
pip install -r requirements.txt
python3 game_tui.py    # Windows: py game_tui.py (use Windows Terminal, not conhost)
```

It runs in your terminal. On the first launch it asks you to pick a provider and paste your API key, then saves that to a local `.env` for next time. You can also configure this in the source code.

It works in any terminal, but looks best in one that supports changing the mouse pointer (Ghostty, kitty, WezTerm, foot) — there the cursor is an arrow that turns into a hand over clickable names. Other terminals (Terminal.app, iTerm2, VS Code) keep their own I-beam pointer; that's a terminal limitation, not a setting.

## Choosing a model

The key and model live in a `.env` file (the first run creates it, or copy `.env.example`). The default is `gpt-5.6-luna` for both the narrative and summary models — a fast, low-cost reasoning model (about $0.2 per million input tokens and $1.2 per million output, so a long session is cents). Reasoning depth is set with `LLM_REASONING_EFFORT` (`none` / `low` / `medium` / `high` / `xhigh` / `max`); `low` is the default and the background summary calls always run with reasoning off. To use another provider, set `LLM_API_KEY` and point `LLM_BASE_URL` at its endpoint (examples for Gemini, OpenRouter, Anthropic, and Ollama are in `.env.example`), and set `LLM_REASONING_EFFORT` empty for models that don't accept it.

## How it works

### The game owns the state, the model tells the story

The model never edits the game state directly. Each turn it returns a structured form describing what changed (location, HP, inventory, the people in the scene, world events, quests), and the engine validates and applies those changes itself. The model's API enforces the return format. This keeps the storytelling free while the game stays the authority on what is true, which is what stops the model from teleporting the player or hallucinating background up.

### How the model is steered

The model works from layers of instruction, all plain text under `prompts/` and free to edit. A master system prompt holds the always-on rules: who the model is, what it may and may not do, how to keep to the player's chosen tone, and how to fill in the state form. Separately the game keeps a set of short directing notes, one per kind of moment (arriving somewhere, looking around, talking, fighting, a quick action). Before each turn it works out which kind of moment the player's input is and slips only the matching note in near the end of the prompt, where the model pays it the most attention. That keeps the standing rules short while still giving pointed guidance for whatever is happening right now.

On top of the per-moment notes sits a guidance library the engine draws from as needed:

- **Blueprints** (`prompts/blueprints/core/`) describe how to run a kind of place or a kind of person - a gathering place, a stronghold, a merchant, a guard - written as functions any genre can wear, and matched by alias so a "cantina" or a "noodle-bar" finds the same gathering-place blueprint a tavern does.
- **Seed tables** (`prompts/tables/`) are guidebooks the engine rolls from when something new is likely, sending exactly one option per turn. A table can be quick one-line seeds (a place gets a scale, a texture, one thing that's off) or fully fleshed-out entries sent whole - a new character gets one complete predisposition, not a pile of traits. The engine remembers its recent picks so the world stops repeating itself, and seeds ride on a chance rather than always: most new things take one, and after a couple of seeded ones in a row the next is left entirely to the model, so the library colours the world without becoming its only author.
- **Pacing notes** (`prompts/pacing.md`) fire when the engine's own counters say it's time - too long in one place, too long since anything pushed back - instead of padding every turn with standing reminders.
- **Procedures** (`prompts/procedures/`) are multi-step shapes for the things a single turn can't hold - learning a skill, an investigation, joining a group, a paid job. Only the current step's guidance is ever sent, and the engine tracks progress in the save (see Undertakings below).

All of it is markdown you can edit or extend without touching code.

### Memory

Context is handled in stages. The most recent turns are kept word for word. As they pile up, the oldest are handed to a cheaper model that folds them into a running "story so far" summary in the background, so nothing important is lost when they drop out of view. Everything beyond that (places, characters, world events) is written out to files and pulled back into the prompt only when it matters to the moment. On top of those, a lightweight lookup surfaces past notes that match what the player just referenced, so a detail from dozens of turns ago can resurface instead of being quietly contradicted.

The "story so far" summary has a size limit, so a game meant to run for weeks can't just keep folding new events into it forever — that would mean squeezing the same text tighter and tighter until the early parts quietly bled away. Instead, once it fills up it gets sealed: saved word for word as a finished chapter that is never rewritten again, while a fresh summary starts from a couple of sentences carrying the still-open threads. Sealed chapters stay searchable and come back a passage at a time when something you say touches them, so the past is remembered rather than compressed into nothing.

### A turn, and the commands

A turn runs through one loop: read input, check for a local command, otherwise send the situation to the model, apply the changes that come back, save, and repeat. Local commands all begin with a slash and are answered instantly with no API call, so ordinary prose like "I check my pack" is never mistaken for one. They cover quick read outs (/inventory, /hp, /map, /quests, /threads, /people, /recap, and more) plus actions like /equip and /use.

### Combat

Combat is resolved in code, with the dice rolled by the engine and buffs and item effects applied locally. The model only decides that a fight starts, and narrates how it settles.

A fight can mix different kinds of enemy, so who you go after first is a real decision: the brute soaks hits while the archer beside him folds fast. At the top of every round each enemy shows what it is about to do, and the engine always does exactly that. When something winds up for a heavy blow you can see it coming, and you can brace for it, or kill it first and the blow never lands. Bracing costs you your own attack, so it is only the right answer when there is something to brace against. Running is a judgment call rather than a coin flip: the panel shows your real odds, worked out from the hardest thing still standing and how many of them there are.

Enemies do not always fight to the death. When one is badly hurt and losing, its nerve can go, and it runs or puts its hands up. That is rare, and rarer the more dangerous it is, so it lands as a moment rather than a routine. What you do with someone kneeling in front of you is left to you.

You are not limited to the buttons. Alongside them is **Act**, which lets you type anything you like and have the world answer it honestly: kick the brazier into someone's face, threaten them, cut the rope holding the cargo net, work whatever your character has learned to work. The narrator judges it against the world rather than against how good it sounded, so the same idea lands differently in a downpour, in a crowded room, or against something already burning. It can work, half work, do nothing, or go wrong in your hands. Anything you can describe you can attempt; whether it does anything depends on what your character has actually learned and what is really there. The numbers stay the engine's, so a clever sentence never buys more than it should.

Talking is a way out of a fight too. Threaten someone who is already losing and they may throw down rather than die, which is a different ending than a corpse and leaves what happens next to you.

The fight happens in a panel at the bottom of the screen rather than a pop up, so the story stays on screen and stays scrollable while you decide. A defeat is not the end of the game; the player comes to wounded or robbed and the story carries on from the setback.

### A world that keeps moving

Several systems run in the background without holding up a turn. Narration streams onto the screen as it is generated. A journal is written in the character's own voice, chapter by chapter, as you play. And an offscreen "world director" nudges existing threads along between scenes, so a wronged character may act on the grudge or a brewing tension may escalate while the player is somewhere else.

The world also runs longer games of its own. A slow-burning threat or opportunity can grow out of what play has created - a gang consolidating the docks, a sickness moving upriver - advancing a step every so often while you're elsewhere, and every step leaves a visible trace: a posted notice, prices moving, a face gone missing. Nothing announces it; you notice it, or you don't, until it comes due. People remember each other too, not just you - when the story establishes that two people you know are kin, rivals, or debtor and creditor, the game records it, and grudges and gossip travel along those lines.

Time turns as well: the engine keeps a real 365-day calendar with four seasons, each campaign starting at its own point in the year. Seasons are never announced - the light shortens, the roads change, provisions get dear - and `/time` will tell you where in the year you stand.

Talk has weight too. When you hear a rumor worth chasing, the game remembers it exactly as it was told to you - slant, exaggeration, and all - and some of it is wrong: a rumor only becomes truth or lie when you actually test it. `/rumors` shows what you've heard and how the tested ones fell out. And the world writes back in ink: letters, notices, and bills arrive as real documents you carry, penned in the world's own hand, rereadable any time with `/read`.

### Any setting

The world's genre is chosen at character creation. The engine itself is indifferent to genre (a stimpack and a healing potion resolve to the same effect), and the whole guidance library is written the same way - blueprints as functions, procedures as shapes, seeds as bones - so every setting gets the full library and the model skins it to the world. A setting can still ship its own blueprint pack under `prompts/blueprints/<setting>/` to override the core one.

Making a character is one screen: give a name and, if you want, a background, a setting, and the tone the story should be told in — only the name is required. You can also start from one of the bundled example characters and tweak it, or import a character sheet (paste it in, or point at a `.md` file). A sheet is a plain markdown file describing who your character is, their voice, their past deeds, and optionally their exact stats and gear; `/sheet export` writes one out, and a character carries between campaigns while the world always starts fresh.

### Undertakings

Some things can't be done in a single scene: apprenticing under someone, working a paid job end to end, getting to the bottom of a mystery, earning a place in a guild or a crew. When you take one on, the game quietly opens an undertaking and tracks it step by step - finding the teacher, striking the bargain, putting the time in, proving it - across as many sessions as it takes. A small extra model call runs only on the turns that touch one, judging whether the story has honestly finished a step; the engine moves the pointer and the save remembers. Nothing is announced except the start and the finish. `/threads` shows where each one stands, `/threads drop` walks away from one, and seeing one through can teach your character something real - a craft, a working, a standing - that lands on the character sheet and travels with them.

The steps live in plain markdown under `prompts/procedures/`, written genre-neutral (the same apprenticeship file serves a hedge-witch, a netrunner's mentor, or a fencing master), so adding a new kind of undertaking is writing a file, not code.

### Growing into someone

The world can also hang things on you that aren't forever: a fever from a bad night in the marsh, a debt-mark, a blessing with exactly one use in it. The game tracks these conditions, reminds the narrator they're riding on you every turn, and clears them the moment the story spends or lifts them - drink the cure, use the blessing, pay the debt. A body-weakening one genuinely weakens you until it's dealt with. `/hp` shows whatever you're carrying.

There is no experience bar and there are no classes. You earn things by playing, and they come from what you actually did: a **skill** you've honed, a **reputation** you've picked up, or a **mark** left on you by a beating you barely walked away from — a scar, an ache, a fear. The game works out when you've earned something (a couple of jobs finished, a stretch of days survived, a fight you lost and lived through) and the narrator names it after your own history, so you get "Steady hands" or "Known on the docks" rather than a perk off a list. Nothing is ever announced; it just starts colouring how the story treats you. Days on the road quietly toughen you, too. All of it is written to your character sheet and travels with you into the next campaign.

### The terminal interface

The front end is built with Textual and runs in the terminal or terminal replacement app of your choice. Narration types out as it arrives and any key fast forwards it, names and places and items are picked out in colour, and a status bar across the top tracks HP, location, time of day, and gear. A sidebar of collapsible cards shows the current place and time, a list of people, places, and items to inspect, and the active quests. Menus appear as pop up dialogs driven by the keyboard or mouse; a fight instead docks a panel where the input box sits, so the story above it stays readable and scrollable while you choose. Seven colour themes ship (Dark, Light, Earthy, Cyber, Wisteria, Matcha, Ember), switchable while playing, and the sidebar's World card carries a little pixel-art sky where the sun arcs across the horizon with the in-game hour, the moon waxes and wanes on a 28-day cycle, and the weather draws itself in.

## Saves and logs

The game keeps everything under a `logs/` folder it creates, mostly plain Markdown files that can be opened and read. Save slots live in `logs/saves/`, and the world's places, people, and facts fill the rest. It autosaves every turn.

## Tests

`python -m tests.eval --engine-only` is free and checks the game logic. `python -m tests.eval` also runs live checks against the model, handy after editing the prompts.


