"use strict";

let resumed = false, question = null, calling = false, providers = {}, note = "", targets = [], marked = "";
let typed = [], typedAt = 0, unsent = "", picked = 0;
let recent = "", recentAt = 0;
const input = $("input"), commands = $("commands"), foes = new Map();

function answer(value) {
  if (!question) return false;
  const { id } = question;
  question = null;
  game.send({ t: "answer", id, value });
  return true;
}
function move(value) {
  if (question?.kind === "input") return answer(value);
  toast(question?.kind === "fight" ? "Finish the fight first." : "Wait for this turn to finish.");
  return false;
}

function setInput(text) {
  input.value = text;
  input.setSelectionRange(text.length, text.length);
  suggest();
}
function draft(text) {
  if (document.body.classList.contains("narrow")) showPanels(false);
  setInput(text);
  input.focus();
}

const COMMANDS = {
  ...Object.fromEntries(Object.entries(PANELS).map(([name, { label }]) => [name, [`Panel: ${label.toLowerCase()}`, () => openPanel(name)]])),
  save: ["Save a copy of this moment", saveCopy], load: ["Open another game", () => loadGame(closeMenu)],
  settings: ["Colors, text and speed", () => openSettings(closeMenu)], help: ["How to play", () => howToPlay(closeMenu)], menu: ["Pause", pause],
};
function suggest() {
  const match = input.value.match(/^\/(\w*)$/), found = match ? Object.keys(COMMANDS).filter(name => name.startsWith(match[1].toLowerCase())) : [];
  commands.hidden = !found.length;
  picked = 0;
  commands.replaceChildren(...found.map((name, i) => {
    const el = make("li", "", make("b", "", "/" + name), COMMANDS[name][0]);
    el.dataset.name = name; el.setAttribute("role", "option"); el.setAttribute("aria-selected", i === 0);
    el.onmousedown = event => { event.preventDefault(); runCommand(name); };
    return el;
  }));
}
function runCommand(name) { setInput(""); COMMANDS[name][1](); }
function highlight(step) {
  const rows = [...commands.children];
  picked = (picked + step + rows.length) % rows.length;
  rows.forEach((row, i) => row.setAttribute("aria-selected", i === picked));
  rows[picked].scrollIntoView({ block: "nearest" });
}

function submit() {
  const text = input.value.trim();
  if (revealing()) skipReveal();
  if (!text) return;
  if (text[0] === "/") {
    const name = Object.keys(COMMANDS).find(name => name === text.slice(1).toLowerCase());
    if (name) runCommand(name); else toast(`There is no command called ${text}.`);
    return;
  }
  if (question?.kind === "fight") { act({ do: "act", text }); setWaiting("Seeing how that goes"); }
  else if (question?.kind !== "input") return toast("Wait for this turn to finish.");
  else answer(text);
  if (typed.at(-1) !== text) typed.push(text);
  typedAt = typed.length; unsent = "";
  setInput("");
}
$("composer").onsubmit = event => { event.preventDefault(); submit(); };
$("stop").onclick = () => game.send({ t: "stop" });
input.oninput = suggest;
input.onblur = () => { commands.hidden = true; };
input.onkeydown = event => {
  const open = !commands.hidden, press = act => { event.preventDefault(); act(); };
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) press(() => open ? runCommand(commands.children[picked].dataset.name) : submit());
  else if (event.key === "Tab" && open) press(() => runCommand(commands.children[picked].dataset.name));
  else if (event.key === "ArrowDown" && open) press(() => highlight(1));
  else if (event.key === "ArrowUp" && open) press(() => highlight(-1));
  else if (event.key === "ArrowUp" && typedAt > 0 && !input.value.slice(0, input.selectionStart).includes("\n"))
    press(() => { if (typedAt === typed.length) unsent = input.value; setInput(typed[--typedAt]); });
  else if (event.key === "ArrowDown" && typedAt < typed.length && !input.value.slice(input.selectionEnd).includes("\n"))
    press(() => { typedAt++; setInput(typedAt === typed.length ? unsent : typed[typedAt]); });
};

const INTENTS = { attack: "Closing in", guard: "Guarding", wind_up: "Winding up a heavy blow" };
const GONE = { down: "Down", fled: "Ran", surrendered: "Gave up" };

function setFight(on) {
  $("fight").hidden = !on;
  document.body.classList.toggle("fighting", on);
  input.placeholder = on ? "Or type what you try" : "What do you do?";
  if (on) readerMoved = false;
  else { foes.clear(); $("foes").replaceChildren(); $("allies").replaceChildren(); $("choices").replaceChildren(); }
}
function drawFight({ enemies, allies, hp, max_hp, weapon, armor, effects }) {
  $("allies").replaceChildren(...allies.length ? ["Beside you: ", ...allies.flatMap(({ name, grit }, i) =>
    [i ? ", " : "", make("span", "person", name), grit > 0 ? grit < 3 ? " (hurt)" : "" : " (fell back)"])] : []);
  for (const foe of enemies) {
    let el = foes.get(foe.id);
    if (!el) {
      el = button("", () => act({ do: "attack", target: foe.id }), "foe");
      el.health = bar(1);
      foes.set(foe.id, el);
      $("foes").append(el);
    }
    el.classList.toggle("out", Boolean(foe.status));
    el.classList.toggle("heavy", !foe.status && foe.intent === "wind_up");
    el.health.set(foe.max_hp ? foe.hp / foe.max_hp : 0);
    el.replaceChildren(make("strong", "", make("kbd"), foe.name), el.health, make("span", "side", `${foe.hp} of ${foe.max_hp}`), make("span", "intent", GONE[foe.status] || INTENTS[foe.intent] || ""),
      make("small", "", [...foe.traits, ...foe.effects].join(", ")));
  }
  world = { ...world, hp, max_hp, weapon, armor, effects };
  drawVitals();
}
function askFight(ask) {
  targets = ask.targets; marked = ask.last_target;
  for (const [id, el] of foes) {
    const number = targets.indexOf(id) + 1;
    el.disabled = !number;
    el.querySelector("kbd").textContent = number || "";
  }
  const show = choices => $("choices").replaceChildren(...choices.map(([label, act, about], i) =>
    button([make("kbd", "", targets.length + i + 1), label, about ? make("small", "", about) : ""], act)));
  const main = [["Brace", () => act({ do: "brace" }), "Take half damage"],
    ...ask.items.length ? [["Use something", () => show([...alike(ask.items, item => item.name + item.detail).map(([item, ...more]) => [item.name + tally(more), () => act({ do: "item", item: item.index }), item.detail]), ["Back", () => show(main)]])]] : [],
    ["Run", () => act({ do: "flee" }), `${ask.odds}% chance`]];
  show(main);
  setWaiting("");
  if (overlay.hidden && !document.activeElement.value) (foes.get(marked)?.disabled === false ? foes.get(marked) : foes.get(targets[0]))?.focus({ preventScroll: true });
}
function act(value) {
  if (question?.kind !== "fight") return;
  answer(value);
  $("choices").replaceChildren();
  for (const el of foes.values()) el.disabled = true;
}

const STEPS = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1, s: 1, d: 1, w: -1, a: -1 };
document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    event.preventDefault();
    if (!card.hidden) return hideCard();
    if (!commands.hidden) { commands.hidden = true; return; }
    if (!overlay.hidden) return backOut();
    if (revealing()) return skipReveal();
    if (document.body.classList.contains("fighting") && document.activeElement === input) return input.blur();
    return pause();
  }
  if (event.target.matches?.(".name") && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); event.target.click(); return; }
  if (event.target.matches?.("input:not([type=checkbox]), textarea, select") || event.metaKey || event.ctrlKey || event.altKey) return;
  const inFight = overlay.hidden && question?.kind === "fight", key = event.key.toLowerCase();
  const buttons = !overlay.hidden ? [...overlay.querySelectorAll("button:not(:disabled), input")] : inFight ? [...$("fight").querySelectorAll("button:not(:disabled)")] : [];
  const step = STEPS[event.key.length === 1 ? key : event.key];
  const before = inFight && event.timeStamp - recentAt < 500 ? recent : "";
  if (inFight && event.key >= "1" && event.key <= "9") [...buttons].find(el => el.querySelector("kbd").textContent === event.key)?.click();
  else if (before && !step && event.key.length === 1) { event.preventDefault(); recent = ""; setInput(input.value + before + event.key); input.focus(); }
  else if (buttons.length && step) { event.preventDefault(); if (event.key.length === 1) { recent = before + event.key; recentAt = event.timeStamp; } buttons[(buttons.indexOf(document.activeElement) + step + buttons.length) % buttons.length].focus(); }
  else if (event.key.length === 1 && event.key !== " " && overlay.hidden && !onTitle()) input.focus();
});
game.onView(action => {
  if (action === "panels") return showPanels(document.body.classList.contains("no-panels"));
  if (action.startsWith("panel:")) return world && openPanel(Object.keys(PANELS)[action.slice(6) - 1]);
  if (action === "settings") return openSettings(onTitle() ? titleMenu : closeMenu);
  change("scale", action === "normal" ? 1 : Math.max(.7, Math.min(1.6, Math.round((settings.scale + (action === "bigger" ? .1 : -.1)) * 10) / 10)));
});

function leaveTitle() {
  if (!onTitle()) return;
  document.body.classList.remove("title");
  Scene.hang(PANELS.world.view);
  closeMenu();
  layout();
}
const ASK = {
  title(ask) { providers = ask.providers; showTitle(ask); if (note) toast(note); note = ""; },
  retry() { openingFailed(note); note = ""; },
  input() {
    if (resumed) for (const frame of [0, 1]) setTimeout(() => toTurn(latest(), .1, false), frame * 60);
    resumed = false;
    if (overlay.hidden) input.focus();
  },
  fight: askFight,
};
const HANDLE = {
  ask(m) { question = m; ASK[m.kind](m); },
  block(m) {
    if (onTitle() && !world) { note = m.text; return; }
    if (m.kind === "combat") setWaiting("");
    addBlock(m);
  },
  stream: streamBlock,
  remove: m => removeBlocks(m.ids),
  clear(m) { resumed = Boolean(m.resumed); clearStory(); setFight(false); setInput(""); typed = []; typedAt = 0; world = null; journal = []; },
  writing(m) {
    calling = m.on;
    $("stop").hidden = !calling; $("send").hidden = calling;
    if (!onTitle()) setWaiting(calling ? "The narrator is writing" : "");
  },
  drain(m) { queue.push({ run() { game.send({ t: "drained", id: m.id }); return true; } }); tick(); },
  restore(m) { if (!input.value) setInput(m.text); },
  toast: m => toast(m.text),
  world(m) { if (onTitle() && m.turn === 1) begun = {}; leaveTitle(); setWorld(m); },
  fight_open(m) {
    setWaiting("");
    addBlock({ id: "fight" + Date.now(), kind: "versus", label: m.stakes === "beating" ? "A brawl" : "A fight", text: m.title + (m.stakes === "beating" ? ". Nobody here means to kill." : "") });
    setFight(true);
  },
  fight: drawFight,
  fight_close: () => setFight(false),
  saves(m) { saves = m.saves; onSaves?.(); },
  history(m) { journal = m.turns || []; drawPanel("journal"); },
};

game.onMessage(message => HANDLE[message.t]?.(message));
applySettings();
game.start();
