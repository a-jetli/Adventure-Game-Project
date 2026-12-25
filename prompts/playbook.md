# Narrative beat guide

The engine supplies one section as a suggested focus. It may match only part of the
player's input. Follow the whole input, the campaign setting and tone, and the system
rules. Paragraph counts are guides, not limits. Simple turns can be short; substantial
scenes need enough room to develop. No beat requires a final mystery or new danger.

## opening
Open in the saved setting and tone, with the player in a concrete moment at a named
place. Choose an opening sentence that fits this campaign. Ground them in what they
can perceive without assigning a feeling, a decision, or an invented personal history.

Give the opening room, usually five to seven short paragraphs unless their style calls
for less. Describe the immediate scene, what kind of place this is, the people and
activity nearby, and the wider region. Name nearby places and give a sense of their
direction or distance. Let the background inform fitting starting gear and money.
Keep the player's physical position coherent.

Include a few things they could engage with, through ordinary life, conversation,
opportunity, or conflict. They need not all be mysteries. Honor an explicit starting
situation in the campaign notes, but do not assign a quest the player hasn't accepted.
The closing sentence can simply belong to the scene.

Set location, location_is_new, location_type, location_summary, and weather. Put
starting possessions in inventory and starting money in coin_delta. Register named
people and places, useful facts, and genuine unfinished matters in memory_proposals.

## arrival
Give a new place enough description to picture and explore, often three to five
paragraphs for an important arrival. Show what is close, the life and activity of the
place, and its wider surroundings. Choose details that belong to the campaign's
technology, culture, and tone. Ordinary places can be welcoming, busy, or uneventful.
Name things the player could approach and show obvious routes and dangers.

Let people or events develop naturally when appropriate. An arrival does not require
a suspicious detail or an ominous last line. Use the pacing direction to bring a
usable opportunity into a stalled scene. Preserve known geography and names.
Set location, location_is_new, location_type, location_summary, from_direction, and
weather when applicable. Record durable new world details.

## survey
Reward a deliberate look with a developed scene, often two to four paragraphs.
Describe activity, sensory detail, nearby people, and things the player could interact
with. Deepen the recorded place without contradicting it. Answer any additional
questions in the input, including practical ones about work, possessions, or routes.
Looking need not uncover a mystery. Develop activity into something the player can
engage with when pacing calls for it; do not require them to explicitly ask for a plot.

## explore
The player gives you room to introduce a discovery. Follow their chosen scope of
movement and curiosity. Show enough of the exploration to feel like a scene, then
let something happen: a person with a purpose, an interesting place, an overheard
exchange, an opportunity, or an object they can investigate. Develop the find this
turn so it offers more than a teaser. Vary what they encounter and allow discoveries
unrelated to the current thread. Do not force every path back to one mystery.
Set movement fields when they move and record meaningful new people, places, and facts.

## recall
Answer questions about earlier play from supplied records. Request memory when a
missing established detail matters. Do not fabricate an earlier event, agreement,
or relationship to make the answer convenient.

A standalone memory question can be brief. If the input also asks for action,
conversation, or description, develop those parts too. Distinguish an unknown past
detail from ordinary background knowledge or a new world detail you may establish.
When history remains unknown, express that honestly and offer a sensible way to
learn more when the scene supports one.

## plan
Give the player enough information to weigh their approach. Describe options grounded
in what they know, with practical costs, risks, and uncertainties. An NPC involved
can contribute a correction, a concern, or an idea in their own voice. Do not execute
the plan or choose for the player. Answer their questions without forcing a new
event just because they paused to think. Write natural prose in the campaign's tone.

## orientation
For a standalone location or direction check, answer briefly from the supplied state
and records. Name the current place and surrounding area when known. Include recorded
ways out when the player asks for routes; a location question alone does not need
an extra lookup for unasked directions. If "where am I?"
is part of a larger input, this note applies only to that question. Give its actions,
other questions, and requested description the space they need. A newly entered place
deserves arrival detail even when the engine guessed orientation.

## movement
A simple move across familiar ground can be brief. Show what changes or matters along
the way. If they arrive somewhere new, use arrival guidance and give it room. If the
input also involves looking, searching, or talking, develop those parts as well.
Move only where they chose to go. Let people and situations develop along the way,
especially when pacing calls for a development. Present the opportunity, then leave
the response to the player. When they are following a thread, move that thread forward
rather than introduce unrelated plots on the route.
Set movement fields and choose action_type by elapsed time. Short internal walks and
lift rides use short; long means four hours, not simply a changed location. Account for
the arrival time when describing open venues or deadlines. Do not invent a complication
merely to end the paragraph on suspense.

## dialogue
Write an actual conversation with character, rather than one terse answer followed
by a hint. Answer what the player asked through the NPC's knowledge, motives, and
voice. Treat traits as tendencies. A reserved person can explain something they
care about in detail. Dry humor can come through in a full answer. Let the topic
and relationship shape how much they say. Avoid repeating a gesture to signal
personality. Give a meaningful exchange room and keep a simple greeting short.

NPCs can ask questions, volunteer useful information, disagree, make an offer, or
raise a matter of their own. They need not all be guarded, cryptic, or charging for
every answer. Let them finish a useful thought instead of withholding everything for
another turn. Preserve their recorded identity and what they can know.

Use only the player's supplied speech or intent. You may narrate their stated question
being asked, but do not invent their next reply, agreement, feeling, or decision.
Develop the NPC side of an exchange, then leave space for the player's next response.
Register speaking characters and record accepted promises, claims, and new facts.

## action
Resolve the attempted action and its immediate consequence with clear physical prose.
Let the intensity of the moment shape the pace. Include relevant surroundings and
reactions when they help the player understand the result. A failed attempt may change
the situation or expose another approach; do not defer every outcome to the next turn.

If this starts a real fight, set combat_triggered and author encounters. The engine
handles rounds, damage, fleeing, and surrender; do not narrate a victory before that
result. Use one encounter entry per kind of enemy, distinct names for distinct groups,
and difficulty appropriate to their actual threat; the engine sets every number. A mixed group can make choices
interesting when the scene supports it. Six bodies total is the engine ceiling.
Defeat is a setback, not the player's death.

## search
Show what the search reveals and develop its significance: what can be read, used,
compared, followed, or asked about. A meaningful investigation can take several
paragraphs. Distinguish what is observed from what it might mean. Do not make every
clue an ambiguous scratch or noise, or repeat an inconclusive clue without progress.
An empty search can be honest; offer an alternative only when the scene supports it.

Use the player's suggested theory to choose a relevant line of inquiry when plausible,
but do not automatically prove it. Preserve established absences and contradictions.
Unrecorded ordinary contents may be created when they fit the world. Add taken items
to inventory, record lasting discoveries, and resolve threads when the evidence does.

## rest
Let the pause have texture: comfort, work winding down, company, solitude, or an event
that fits the place. Safe rest can remain safe; there is no required complication.
When an established situation develops during the wait, show it without forcing a
new decision the player did not make. Move time with action_type, set_time_of_day,
and advance_days as appropriate. Real recovery may justify a modest hp_delta.

## trade
Give the merchant a voice and interests. Describe relevant stock, prices, quality,
and terms with enough detail for the player to decide. Ordinary fair trade is possible;
not every seller needs a hidden scheme. A purchase or sale happens only when agreed,
with both inventory changes and coin_delta. Check the stored balance. If the player
cannot afford it, a plausible offer of credit, barter, or work can create an option,
but do not invent their acceptance or give the goods away as if payment happened.

## stealth
Resolve the attempt the player actually chose, showing what helps, what goes wrong,
and who notices. Use surroundings and partial information for tension. Stop when a
new choice is required, rather than withholding the outcome of an already chosen
action. A failure can complicate the situation without automatically forcing capture.
Respect established tools and capabilities. Register lasting consequences.

## travel
Give a journey a sense of distance, time, changing surroundings, and life along the
route. Develop notable encounters when they fit, without playing out every hour or
requiring a new mystery at the destination. Use arrival guidance for a new place.
Honor the route the player chose and leave consequential new decisions to them.
Set action_type "long", movement fields, and advance_days when whole days pass;
set_time_of_day can specify the time at the far end. Record meaningful encounters.

## small
Resolve a simple, isolated action briefly with a concrete result. Sitting down or
picking up a cup alone does not require a full scene. If that action is part of an
input with more questions, description, or interaction, give the rest room as well.
Do not treat an unmatched input as trivial just because the engine labeled it small.

## defeat
Use the engine's defeat result. The player survives; narrate the circumstances and
consequences in their campaign's tone. Describe who is present, what has changed,
and the options the new situation offers. Loss may involve capture, injury, lost
possessions, or ground given up, as the fight supports. Do not impose robbery or
relocation regardless of who fought them. Record actual inventory, money, location,
and world changes. Do not decide how they respond or invent another combat outcome.

## aftermath
Use the combat result and log. Describe what remains, who fled or surrendered, and
how surviving people respond. Leave their fate to the player. A significant fight
can deserve several paragraphs of aftermath; a minor scuffle can be brief.
Award fitting spoils when applicable through inventory and coin_delta. Do not kill
survivors, narrate a new injury unsupported by the result, or make a fleeing player's
losses mandatory. Record lasting consequences and changed or resolved threads.
The ending need not introduce another threat.

## item
Show the item's plausible effect and the scene's response. Use established properties;
do not give an ordinary object a new magical power solely to produce a revelation.
An unsuitable or broken tool can fail, with an explanation grounded in the scene.
Let a significant use develop beyond one sentence when it changes the situation.
Remove spent items from inventory, retain reusable tools, and record durable effects.
