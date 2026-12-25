"use strict";

let world = null, journal = [];
const card = $("card"), columns = [...document.querySelectorAll(".column")];
const STANDINGS = { hostile: "bad", wary: "warn", neutral: "", friendly: "good", loyal: "good" };

const heading = text => make("h3", "", text);
const nothing = text => make("p", "none", text);
const list = (rows, empty) => rows.length ? make("ul", "", rows.map(row => make("li", "", row))) : nothing(empty);
const line = (left, right) => make("div", "line", make("span", "", left), make("span", "side", right));
const link = name => { const found = lookUp(name); return found ? nameLink(name, found) : name; };
const words = text => curl(text);
const section = (title, items, row) => items.length ? [heading(title), list(items.map(row))] : [];
const healing = day => day - world.day <= 0 ? "Nearly healed" : `Heals in ${count(day - world.day, "day")}`;
const dueText = ({ day, time, late }) => `${late ? "Was due" : "Due"} ${day === world.day ? "today" : day === world.day + 1 ? "tomorrow" : `on day ${day}`} at ${time}`;
const personRow = person => [line(link(person.name), make("span", STANDINGS[person.standing], person.standing)),
  make("span", "dim", [person.role, person.here ? "" : person.place && `last seen at ${person.place}`].filter(Boolean).join(", "))];
const here = () => world.people.filter(person => person.here);
const rumors = () => world.rumors.filter(rumor => rumor.status === "open" && rumor.local);
const quests = status => world.quests.filter(quest => quest.status === status);

const wanted = {};
const matches = (name, ...texts) => !wanted[name] || texts.some(text => (text || "").toLowerCase().includes(wanted[name].trim().toLowerCase()));
function finder(name, label) {
  const el = make("input", "finder");
  el.type = "search"; el.placeholder = label; el.value = wanted[name] || ""; el.setAttribute("aria-label", label);
  el.oninput = () => { wanted[name] = el.value; drawPanel(name); };
  return el;
}

const PANELS = {
  world: { label: "World", note: () => "", draw() {
    const place = world.places.find(item => item.name === world.place);
    return [world.weather && make("p", "item", sentence(world.weather)), place?.text ? make("p", "", words(sentence(place.text))) : nothing("Nothing noted about this place yet."),
      world.region && make("p", "dim", `In ${world.region}`), ...(place?.facts || []).map(fact => make("p", "fact", words(fact)))];
  } },
  you: { label: "You", note: () => world.conditions.length ? count(world.conditions.length, "condition") : "", draw: () => [
    make("p", "person", world.player.name), world.player.background && make("p", "dim", words(world.player.background)),
    ...section("Conditions", world.conditions, item => [make("strong", "", item.name), " ",
      make("span", "dim", words(item.text)), make("p", "warn", [sentence(item.tags.replace("saps", "lowers your full health")), item.heals_day ? healing(item.heals_day) : ""].filter(Boolean).join(". "))]),
    ...section("Abilities", world.capabilities, item => [line(make("strong", "", item.name), item.max_charges ? "●".repeat(item.charges) + "○".repeat(item.max_charges - item.charges) : `Level ${item.level}`),
      make("span", "dim", words(item.text))]),
    ...section("Skills", world.skills, item => [make("strong", "", item.name), " ", make("span", "dim", words(item.text))])] },
  exits: { label: "Exits", note: () => world.exits.length, draw: () => [list(world.exits.map(([way, place]) =>
    make("div", "way", button(sentence(way), () => draft(`I go ${way} to ${place}.`), "text"), " → ", link(place))), "No exits known yet.")] },
  nearby: { label: "People here", note: () => here().length, draw: () => [list(here().map(personRow), "Nobody you know.")] },
  quests: { label: "Quests", note: () => quests("active").length, draw() {
    const row = quest => [make("strong", "", quest.title), " ", make("span", "dim", words(quest.text)), ...quest.stages.map(stage => make("p", "fact", words(stage)))];
    const due = item => [words(item.text), make("p", item.late ? "bad" : "dim", dueText(item))];
    return [list([...quests("active").map(row), ...world.promises.map(due)], "No active quests."), ...section("Completed", quests("completed"), row), ...section("Failed", quests("failed"), row)];
  } },
  rumors: { label: "Rumors", note: () => rumors().length, draw: () => [list(rumors().map(rumor =>
    [words(rumor.text), rumor.source ? make("span", "dim", ` From ${rumor.source}.`) : ""]), "None heard around here.")] },
  bag: { label: "Bag", note: () => world.items.length, draw() {
    const kinds = { weapon: "Weapons", armor: "Armor", consumable: "Consumables", writing: "Documents", trinket: "Other" };
    return [...Object.entries(kinds).flatMap(([kind, title]) => {
      const items = world.items.filter(item => item.kind === kind);
      return items.length ? [heading(title), make("ul", "", alike(items, JSON.stringify).map(([item, ...more]) => make("li", item.equipped ? "ready" : "",
        line([link(item.name), tally(more)], item.equipped ? "Ready" : item.detail), item.text && make("span", "dim", words(item.text)), itemActions(item))))] : [];
    }), world.items.length ? "" : nothing("Your bag is empty.")];
  } },
  journal: { label: "Journal", note: () => world.turn, draw() {
    const rows = journal.filter(entry => matches("journal", entry.recap, entry.text, entry.input)).toReversed();
    return [finder("journal", "Search the whole story"), rows.length ? make("ul", "entries", rows.map(entry => make("li", "",
      button([make("span", "side", String(entry.turn)), words(entry.recap || entry.text.slice(0, 110))], () => readTurn(entry.turn), "entry")))) : nothing(wanted.journal ? "Nothing matches." : "Nothing written yet.")];
  } },
  people: { label: "People", note: () => world.people.length, draw: () => [finder("people", "Find someone"),
    list(world.people.filter(person => matches("people", person.name, person.role, ...person.aliases)).map(personRow), wanted.people ? "Nobody by that name." : "You have met nobody yet."),
    ...section("Lore", world.lore.filter(item => matches("people", item.name)), item => [make("strong", "", item.name), ...item.facts.map(fact => make("p", "fact", words(fact)))])] },
  places: { label: "Places", note: () => world.places.length, draw() {
    const regions = Map.groupBy(world.places.filter(place => matches("places", place.name, place.region)), place => place.region || "Elsewhere");
    return [finder("places", "Find a place"), ...[...regions].sort(([a], [b]) => (b === world.region) - (a === world.region)).flatMap(([region, places]) => [heading(region),
      list(places.map(place => line(link(place.name), place.name === world.place ? "You are here" : place.visited ? "" : "Not visited")))]),
      world.places.length ? "" : nothing("Nowhere yet.")];
  } },
};

const START = { order: [["world", "you", "exits"], ["nearby", "quests", "rumors", "bag", "people", "places", "journal"]], shut: ["people", "places", "journal"] };
const shut = new Set(saved("panels", START).shut), keepPanels = () => save("panels", { order: columns.map(column => [...column.children].map(tile => tile.dataset.name)), shut: [...shut] });

function addPanel(name) {
  const panel = PANELS[name], mark = make("span", "mark"), note = make("span", "side"), title = button([make("h2", "", mark, panel.label), note], null, "cap");
  const page = make("div", "body"), tile = make("section", "tile panel", title, page);
  let dragged = false;
  Object.assign(panel, { tile, title, page, note, count: panel.note, show() { mark.textContent = shut.has(name) ? "▸ " : "▾ "; title.setAttribute("aria-expanded", !shut.has(name)); tile.classList.toggle("shut", shut.has(name)); } });
  tile.dataset.name = name;
  title.title = "Click to fold. Drag to move, or hold Option and press an arrow key.";
  title.onclick = () => { if (!dragged) setShut(name, !shut.has(name)); };
  title.onpointerdown = down => {
    dragged = false;
    if (down.button) return;
    const stop = new AbortController(), on = (type, act) => document.addEventListener(type, act, { signal: stop.signal });
    const end = () => { stop.abort(); tile.classList.remove("held"); if (dragged) keepPanels(); };
    on("pointermove", event => {
      if (!dragged && Math.hypot(event.clientX - down.clientX, event.clientY - down.clientY) < 6) return;
      dragged = true;
      tile.classList.add("held");
      dropAt(tile, event.clientX, event.clientY);
    });
    on("pointerup", end); on("pointercancel", end);
  };
  title.onkeydown = event => {
    if (!event.altKey || !event.key.startsWith("Arrow")) return;
    event.preventDefault();
    const { previousElementSibling: above, nextElementSibling: below, parentElement: column } = tile;
    if (event.key === "ArrowUp") above?.before(tile);
    else if (event.key === "ArrowDown") below?.after(tile);
    else columns[event.key === "ArrowLeft" ? 0 : 1] !== column && columns[event.key === "ArrowLeft" ? 0 : 1].append(tile);
    title.focus();
    keepPanels();
  };
  return tile;
}
function dropAt(tile, x, y) {
  const under = document.elementsFromPoint(x, y), other = under.find(el => el.matches(".panel") && el !== tile), column = under.find(el => el.matches(".column"));
  if (other) {
    const box = other.getBoundingClientRect(), before = y < box.top + box.height / 2;
    if (before ? other.previousElementSibling !== tile : other.nextElementSibling !== tile) other[before ? "before" : "after"](tile);
  } else if (column && !under.includes(tile) && column.lastElementChild !== tile) column.append(tile);
}
const kept = saved("panels", START).order, placed = kept.flat();
columns.forEach((column, side) => column.append(...[...kept[side], ...START.order[side].filter(name => !placed.includes(name))].filter(name => PANELS[name]).map(addPanel)));
PANELS.world.view = make("div", "view");
PANELS.world.title.after(PANELS.world.view);
Scene.hang($("front"));

function setShut(name, on) {
  if (on) shut.add(name); else shut.delete(name);
  if (!on && name === "journal" && world) game.send({ t: "get", what: "history" });
  drawPanel(name);
  keepPanels();
}
function openPanel(name) {
  showPanels(true);
  setShut(name, false);
  const { tile } = PANELS[name];
  tile.scrollIntoView({ block: "nearest" });
  if (!still.matches) tile.animate([{ filter: "brightness(1.5)" }, { filter: "none" }], 400);
}
function showPanels(on) {
  const body = document.body.classList;
  body.toggle("no-panels", !on);
  $("open-panels").setAttribute("aria-expanded", on);
  if (!body.contains("narrow") && settings.panels !== on) { settings.panels = on; save("look", settings); }
}
$("open-panels").onclick = () => showPanels(document.body.classList.contains("no-panels"));

function drawPanel(name) {
  const panel = PANELS[name], old = panel.page.querySelector(".finder"), at = old && document.activeElement === old ? old.selectionStart : null;
  panel.show();
  if (!world) return;
  panel.note.textContent = panel.count() || "";
  if (shut.has(name)) return;
  panel.page.replaceChildren(...panel.draw().filter(Boolean));
  if (at !== null) { const next = panel.page.querySelector(".finder"); next.focus(); next.setSelectionRange(at, at); }
}
function setWorld(next) {
  world = next;
  setNames(world);
  $("place").textContent = world.place === "unknown" ? "Story" : world.place;
  $("when").textContent = [`Day ${world.day}`, world.time, world.season].filter(Boolean).join(", ");
  document.title = `${world.player.name}'s tale`;
  Scene.set({ hour: world.hour, day: world.day, weather: world.weather, season: world.season, place: world.place, type: world.place_type, setting: world.player.setting });
  hideCard();
  drawVitals();
  Object.keys(PANELS).forEach(drawPanel);
  if (!shut.has("journal")) game.send({ t: "get", what: "history" });
}

const gear = (name, none) => /^(none|fists)$/i.test(name) ? none : name;
const health = bar(1), healthText = make("span");
$("vitals").append(make("span", "", make("span", "dim", "Health "), health, " ", healthText), make("span"));
function drawVitals() {
  requestAnimationFrame(() => health.set(world.hp / world.max_hp));
  healthText.textContent = `${world.hp} of ${world.max_hp}`;
  $("vitals").replaceChildren($("vitals").firstChild, make("span", "item", make("span", "dim", "¤ "), String(world.coin)),
    make("span", "", link(gear(world.weapon, "Bare hands")), make("span", "dim", " / "), link(gear(world.armor, "No armor"))),
    world.effects ? make("span", "warn", "✦ " + sentence(world.effects)) : "");
}

function itemActions(item) {
  const acts = [];
  if ((item.kind === "weapon" || item.kind === "armor") && !item.equipped) acts.push(["Ready it", () => move({ do: "equip", item: item.name })]);
  if (item.kind === "consumable") acts.push(["Use it", () => move({ do: "use", item: item.name })]);
  if (item.writing) acts.push(["Read it", () => readPaper(item)]);
  return acts.length ? make("span", "acts", acts.map(([label, act]) => button(label, act, "text"))) : "";
}

let opener = null, pinned = false, hoverTimer = 0;
const ABOUT = {
  person: person => [make("p", "dim", [sentence(person.role), person.standing].filter(Boolean).join(", ")), words(person.looks || ""),
    person.here ? "" : person.place && `Last seen at ${person.place}.`, ...person.ties.map(sentence),
    ...world.rumors.filter(rumor => rumor.status !== "open" && rumor.source.toLowerCase() === person.name.toLowerCase())
      .map(rumor => make("p", rumor.status === "true" ? "good" : "bad", `Told you “${words(rumor.text)}” It was ${rumor.status}. ${words(rumor.note)}`)),
    person.aliases.length ? `Also called ${person.aliases.join(", ")}.` : "", ...person.facts.map(fact => make("p", "fact", words(fact)))],
  place: place => [make("p", "dim", [sentence(place.kind), place.region].filter(Boolean).join(", ")), words(place.text || ""),
    ...place.exits.map(([way, to]) => `${sentence(way)} to ${to}.`), ...place.facts.map(fact => make("p", "fact", words(fact)))],
  item: item => [make("p", "dim", sentence(item.detail)), words(item.text || ""), itemActions(item)],
};
function showCard(el, pin) {
  const found = names.get(el.dataset.name);
  if (!found) return;
  hideCard();
  const lines = ABOUT[found.kind](found.entry).filter(part => part && (typeof part === "string" || part.textContent));
  card.replaceChildren(cap(found.entry.name), ...lines.map(part => typeof part === "string" ? make("p", "", part) : part));
  card.setAttribute("aria-label", found.entry.name);
  card.hidden = false; opener = el; pinned = pin; el.classList.add("open");
  const at = el.getClientRects()[0], box = card.getBoundingClientRect(), under = at.bottom + 12 + box.height < innerHeight - 12;
  card.style.left = Math.max(12, Math.min(at.left - 18, innerWidth - box.width - 12)) + "px";
  card.style.top = Math.max(12, under ? at.bottom + 12 : at.top - box.height - 12) + "px";
}
function hideCard() {
  clearTimeout(hoverTimer);
  opener?.classList.remove("open");
  card.hidden = true; opener = null; pinned = false;
}
document.addEventListener("click", event => {
  const name = event.target.closest?.(".name");
  if (name) { const again = pinned && opener === name; hideCard(); if (!again) showCard(name, true); }
  else if (!card.contains(event.target)) hideCard();
});
document.addEventListener("mouseover", event => {
  const name = event.target.closest?.(".name");
  if (name && !pinned) { clearTimeout(hoverTimer); hoverTimer = setTimeout(() => showCard(name, false), 280); }
});
document.addEventListener("mouseout", event => { if (event.target.closest?.(".name") && !pinned) hideCard(); });
document.addEventListener("focusin", event => { if (event.target.matches?.(".name:focus-visible")) showCard(event.target, false); });
document.addEventListener("focusout", event => { if (event.target === opener && !pinned) hideCard(); });
story.addEventListener("scroll", () => { if (opener && story.contains(opener)) hideCard(); });
