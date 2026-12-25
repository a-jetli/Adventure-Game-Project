"use strict";

const overlay = $("overlay");
let closing = null, saves = [], onSaves = null, begun = {}, deleting = false;

function openMenu(el, onClose, className = "") {
  hideCard();
  closing = onClose; onSaves = null;
  overlay.className = className;
  overlay.replaceChildren(el);
  overlay.hidden = false;
  (el.querySelector("input, textarea") || el.querySelector("button"))?.focus();
}
function closeMenu() {
  overlay.hidden = true; overlay.replaceChildren(); closing = null; onSaves = null;
  if (question?.kind === "input") $("input").focus();
}
function backOut() { if (closing) closing(); }
overlay.addEventListener("pointerdown", event => { if (event.target === overlay && !onTitle()) backOut(); });

function menu(title, choices, back, ...above) {
  const el = make("div", "menu tile", cap(title), ...above);
  el.append(make("div", "options", choices.map(([label, act, about]) => button([label, about ? make("small", "", about) : ""], act, ""))));
  openMenu(el, back);
}

const when = stamp => {
  const date = new Date(typeof stamp === "number" ? stamp * 1000 : stamp), days = Math.floor((Date.now() - date) / 86400000);
  return isNaN(date) ? "" : days < 1 ? "today" : days < 2 ? "yesterday" : days < 30 ? `${days} days ago` : date.toLocaleDateString();
};
const saveName = save => sentence(save.copy) || save.name;
const saveLabel = save => `${save.copy ? save.name + ". " : ""}${save.location}, turn ${save.turn}, ${when(save.saved_at)}`;

let titleAsk = null;
function showTitle(ask) {
  titleAsk = ask; saves = ask.saves; world = null;
  document.body.classList.add("title");
  document.title = "The Game";
  const now = new Date();
  Scene.set({ hour: now.getHours() + now.getMinutes() / 60, day: now.getDate(), weather: "", season: ["winter", "winter", "spring", "spring", "spring", "summer", "summer", "summer", "autumn", "autumn", "autumn", "winter"][now.getMonth()], place: "Title", type: "village", setting: "" });
  Scene.hang($("front"));
  titleMenu();
  if (deleting && saves.length) loadGame(titleMenu);
  deleting = false;
}
function titleMenu() {
  const keyed = act => () => titleAsk.needs_key ? askKey(titleMenu) : act(), last = saves[0];
  const choices = [
    ...last ? [["Continue", keyed(() => answer({ do: "load", slot: last.slot })), `${saveName(last)}. ${saveLabel(last)}`]] : [],
    ["New game", keyed(newGame)], ...saves.length > 1 || last ? [["Load game", keyed(() => loadGame(titleMenu))]] : [],
    ["How to play", () => howToPlay(titleMenu)], ["Settings", () => openSettings(titleMenu)], ["Change provider key", () => askKey(titleMenu)], ["Quit", () => answer({ do: "quit" })]];
  const el = make("div", "opening tile", cap("Welcome"), make("div", "options", choices.map(([label, act, about]) => button([label, about ? make("small", "", about) : ""], act, ""))));
  openMenu(el, null);
}
function openingScene(name) {
  const stop = button("Stop", () => { stop.disabled = true; stop.textContent = "Stopping"; game.send({ t: "stop" }); });
  openMenu(make("div", "opening tile", cap(name), make("p", "waiting", "Writing your opening scene"), stop), null);
}
function openingFailed(note) {
  openMenu(make("div", "opening tile", cap("No opening yet"), make("p", "", note || "The opening scene could not be written."),
    make("div", "options", button("Try again", () => answer("again"), ""), button("Back to the start", () => answer("back"), ""))), null);
}

function form(title, intro, fields, action, submit, back, kept = {}) {
  const inputs = {}, el = make("form", "menu tile", cap(title), intro && make("p", "dim", intro)), body = make("div", "fields");
  for (const [name, label, hint, kind = "text"] of fields) {
    const field = Array.isArray(kind) ? make("select", "", kind.map(([value, text]) => { const option = make("option", "", text); option.value = value; return option; })) : make(kind === "long" ? "textarea" : "input");
    if (kind === "long") field.rows = 2; else if (typeof kind === "string") field.type = kind;
    if (kept[name]) field.value = kept[name];
    field.oninput = () => { kept[name] = field.value; };
    inputs[name] = field;
    body.append(make("label", "", label, hint ? make("small", "", hint) : "", field));
  }
  const all = Object.values(inputs), send = button(action, null); send.type = "submit"; send.classList.add("main");
  body.onkeydown = event => {
    const next = all[all.indexOf(event.target) + 1];
    if (event.key === "Enter" && event.target.tagName === "INPUT" && next) { event.preventDefault(); next.focus(); }
  };
  el.append(body, make("div", "actions", button("Back", back), send));
  el.onsubmit = event => { event.preventDefault(); submit(Object.fromEntries(all.map((field, i) => [Object.keys(inputs)[i], field.value]))); };
  openMenu(el, back);
}
const newGame = () => form("New game", "Fill in as much or as little as you like. Nothing here is picked from a list, so write anything.", [
  ["name", "Your name", "Blank means Wanderer."],
  ["setting", "The world", "A steampunk city, a space frontier, a drowned kingdom. Blank means medieval fantasy."],
  ["background", "Who you are", "Your history, what you are good at, and any gear you start with.", "long"],
  ["tone", "How it should read", "Wry, warm, a little hardboiled."],
  ["notes", "Anything else", "No magic. Start aboard a failing airship.", "long"]], "Begin", character => {
  openingScene(character.name.trim() || "Wanderer");
  answer({ do: "new", character });
}, titleMenu, begun);
const askKey = back => form("Connect a storyteller", "The game needs a key from an AI provider, who charges you for use. The key stays in the game's own settings file on this Mac.", [
  ["provider", "Provider", "", Object.entries(providers)], ["key", "Key", "Leave it blank for a local model.", "password"]], "Save key", value => {
  if (onTitle()) answer({ do: "key", ...value }); else { closeMenu(); move({ do: "key", ...value }); }
}, back);

function loadGame(back) {
  const draw = () => {
    const rows = saves.map(save => {
      const remove = button("Delete", () => {
        if (remove.textContent === "Delete") { remove.textContent = "Delete for good?"; return; }
        deleting = true;
        answer({ do: "delete", slot: save.slot });
      }, "text");
      const open = button([saveName(save), make("small", "", saveLabel(save))], () => {
        if (onTitle()) answer({ do: "load", slot: save.slot }); else { closeMenu(); move({ do: "load", slot: save.slot }); }
      }, "");
      return make("div", "save", open, onTitle() ? remove : "");
    });
    openMenu(make("div", "menu tile", cap("Load game"), make("div", "options scroll", rows.length ? rows : nothing("No saved games yet.")), make("div", "actions", button("Back", back))), back);
  };
  draw();
  if (!onTitle()) { onSaves = draw; game.send({ t: "get", what: "saves" }); }
}
const saveCopy = () => form("Save a copy", "The game saves itself after every turn. A copy lets you come back to this moment.", [["name", "Name", "Blank uses your name and the turn number."]],
  "Save copy", ({ name }) => { closeMenu(); move({ do: "save", name }); }, pause);

function pause() {
  if (onTitle()) return;
  const act = value => () => { closeMenu(); move(value); };
  menu("Paused", [["Keep playing", closeMenu], ["Save a copy", saveCopy], ["Load game", () => loadGame(pause)], ["Settings", () => openSettings(pause)],
    ["How to play", () => howToPlay(pause)], ["Change provider key", () => askKey(pause)], ["Main menu", act({ do: "menu" })], ["Quit", () => game.send({ t: "quit" })]],
    closeMenu, question?.kind === "input" ? "" : make("p", "dim", "Loading, saving and leaving wait until this turn is done."));
}
$("open-menu").onclick = pause;

function openSettings(back) {
  const pick = (name, choices) => make("div", "picks", Object.entries(choices).map(([key, [label]]) => {
    const el = button(label, () => { change(name, key); el.parentElement.querySelectorAll("button").forEach(other => other.setAttribute("aria-pressed", other === el)); });
    el.setAttribute("aria-pressed", settings[name] === key);
    if (name === "theme") { const colors = THEMES[key][1].split(" "); el.prepend(make("span", "swatch", [0, 6, 7, 8].map(i => { const dot = make("i"); dot.style.background = colors[i]; return dot; }))); }
    return el;
  }));
  const slide = (name, label, min, max, step) => {
    const el = make("input"); Object.assign(el, { type: "range", min, max, step, value: settings[name] });
    el.oninput = () => change(name, Number(el.value));
    return make("label", "", label, el);
  };
  const tick = (name, label) => {
    const el = make("input"); el.type = "checkbox"; el.checked = settings[name];
    el.onchange = () => change(name, el.checked);
    return make("label", "tick", el, label);
  };
  openMenu(make("div", "menu tile settings", cap("Settings"), make("div", "fields",
    heading("Colors"), pick("theme", THEMES), heading("Text"), pick("face", FACES),
    slide("size", "Size", 15, 28, 1), slide("width", "Line width", 44, 92, 2), slide("lead", "Line spacing", 1.35, 2, .05),
    heading("How fast words appear"), pick("speed", SPEEDS), heading("Window"), slide("scale", "Size of everything", .7, 1.6, .1),
    tick("motion", "Moving scenery"), tick("lines", "Old screen lines"), tick("names", "Color names in the story")), make("div", "actions", button("Done", back))), back, "aside");
}

function howToPlay(back) {
  const parts = [
    ["Say what you do", "Type anything a person could try, in your own words. Talk, search, lie, climb, haggle, run. There is no list of right answers."],
    ["The world keeps count", "Money, time, wounds, promises and who likes you are tracked for you. The narrator cannot hand you things you cannot pay for."],
    ["Look things up freely", "Click a colored name to see what you know. The panels hold your bag, the people you have met and everything that has happened. None of it uses a turn."],
    ["Move the panels around", "Click a panel's title to fold or open it. Drag the title to put it somewhere else. The window remembers."],
    ["Fights", "Click an enemy to strike, or type what you want to try. Watch what each one is about to do. Brace against a heavy blow. You can always run or give up."],
    ["Saving", "Every turn saves itself, even in the middle of a fight. Save a copy when you want to come back to a moment."],
    ["Keys", "Enter sends. The up arrow brings back what you typed. Esc opens the menu. Command 1 to 9 opens a panel. Type / for commands. In a fight, press the number on a choice, or move with the arrow keys or WASD."]];
  openMenu(make("div", "menu tile reader", cap("How to play"), make("div", "fields", parts.flatMap(([title, text]) => [heading(title), make("p", "", text)])), make("div", "actions", button("Back", back))), back);
}

function readTurn(number) {
  const at = journal.findIndex(entry => entry.turn === number), entry = journal[at], step = by => { const next = journal[at + by]; return next ? () => readTurn(next.turn) : null; };
  const turnButton = (label, act) => { const el = button(label, act); el.disabled = !act; return el; };
  openMenu(make("div", "menu tile reader", cap(`Turn ${entry.turn}`, `of ${journal.at(-1).turn}`), make("div", "fields narrative", entry.turn > 1 ? make("p", "player", words(entry.input)) : "",
    entry.text.split(/\n+/).filter(Boolean).map(text => make("p", "", prose(text)))),
    make("div", "actions", turnButton("Earlier", step(-1)), turnButton("Later", step(1)), button("Close", closeMenu))), closeMenu);
}
const readPaper = item => openMenu(make("div", "menu tile reader", cap(item.name),
  make("div", "fields paper", item.writing), make("div", "actions", button("Close", closeMenu))), closeMenu);
