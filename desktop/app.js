// Draws what Python sends and reports what the player does. No game rules live here.
// All text goes in through textContent, never as HTML: a model wrote most of it.
"use strict";

const $ = id => document.getElementById(id);
const PAUSE = "\u0000pause", BACK = "__back__";
const LONGEST_WRITE = 8;  // seconds; long passages speed up to fit
const KEEP_TURNS = 400;   // older ones leave the page but stay in the save
const FADE = 14;  // letters still settling at the end of text being written

function make(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}
const answer = value => {
  if (!question) return;
  game.send({ t: "answer", id: question.id, value });
  if (question.kind !== "input") { question = null; }
};

let question = null, inCall = false, starting = "", note = "";
const onTitle = () => document.body.classList.contains("title");
let info = {}, themes = {}, commands = [], cps = 80;
const saved = (key, fallback) => JSON.parse(localStorage.getItem(key) ?? "null") ?? fallback;
const save = (key, value) => localStorage.setItem(key, JSON.stringify(value));

/* ── the story ─────────────────────────────────────────────────────────────── */

const story = $("story"), turns = $("turns"), blocks = new Map();
let queue = [], ticking = false, before = 0, loading = null, readerMoved = false;

function newTurn() {
  const turn = make("section", "turn");
  turns.append(turn);
  if (turns.children.length > KEEP_TURNS) {
    turns.firstElementChild.remove();
    for (const [id, block] of blocks) { if (block.el.isConnected) break; blocks.delete(id); }
  }
  return turn;
}
const currentTurn = () => turns.lastElementChild || newTurn();

function paragraphs(segments) {
  const out = [[]];
  for (const [text, role, key] of segments) {
    text.split(/\n+/).forEach((part, i) => {
      if (i) out.push([]);
      if (part) out.at(-1).push([part, role, key]);
    });
  }
  return out.filter(p => p.length);
}

function span(text, role, key) {
  if (!role) return document.createTextNode(text);
  const el = make("span", "r-" + role, text);
  if (key) { el.classList.add("known"); el.dataset.key = key; el.tabIndex = 0; el.setAttribute("role", "button"); }
  return el;
}

// Draw the first `limit` letters. Finished paragraphs are left alone.
function draw(block, limit) {
  const { el } = block;
  if (block.kind !== "narrative") {
    const target = block.kind === "panel" ? el.lastElementChild : el;
    target.textContent = block.segments[0][0].slice(0, limit);
    return;
  }
  let seen = 0;
  block.paragraphs.forEach((parts, i) => {
    const length = parts.reduce((n, [text]) => n + text.length, 0), start = seen;
    seen += length;
    if (start >= limit && start > 0) return;
    const p = el.children[i] || el.appendChild(make("p"));
    const whole = seen <= limit - FADE || limit === Infinity;
    if (p.dataset.whole === String(length)) return;
    p.replaceChildren();
    let at = start;
    for (const [text, role, key] of parts) {
      if (at >= limit) break;
      const piece = text.slice(0, limit - at), solid = whole ? piece.length : Math.max(0, limit - FADE - at);
      if (piece.slice(0, solid)) p.append(span(piece.slice(0, solid), role, key));
      [...piece.slice(solid)].forEach((letter, n) => {
        const f = make("span", "fresh" + (role ? " r-" + role : ""), letter);
        f.style.setProperty("--o", Math.max(.05, (limit - at - solid - n) / FADE));
        p.append(f);
      });
      at += text.length;
    }
    if (whole) p.dataset.whole = length;
  });
}

const lengthOf = block => block.kind === "narrative"
  ? block.paragraphs.reduce((n, p) => n + p.reduce((m, [text]) => m + text.length, 0), 0)
  : block.segments[0][0].length;

function setSegments(block, segments) {
  block.segments = segments;
  if (block.kind === "narrative") block.paragraphs = paragraphs(segments);
}

function redraw(block) {
  block.el.querySelectorAll("p").forEach(p => delete p.dataset.whole);
  draw(block, Infinity);
}

function add(message) {
  const { id, kind } = message;
  // What follows a fight gets its own place on the page, clear of the blow-by-blow.
  const afterFight = kind === "narrative" && currentTurn().lastElementChild?.classList.contains("combat");
  const turn = kind === "player" || afterFight ? newTurn() : currentTurn();
  const el = make("div", "block " + kind);
  if (kind === "panel") el.append(make("h3", "", message.title), make("pre"));
  if (kind === "system" && onTitle()) note = message.segments[0][0];
  if (kind === "combat") {
    const start = message.segments[0][0].match(/^═+ (?:COMBAT|BRAWL) — (.*) ═+$/);
    if (start) {
      const brawl = message.segments[0][0].includes("BRAWL");
      message.segments = [[`${brawl ? "A brawl" : "A fight"}: ${start[1]}.${brawl ? " Nobody here means to kill." : ""}`, "", ""]];
      el.classList.add("start");
    }
    else if (/^You\b/.test(message.segments[0][0])) el.classList.add("yours");
  }
  // A big first letter needs a paragraph tall enough to sit in.
  if (message.arrival && message.segments.map(s => s[0]).join("").split("\n")[0].length > 110) el.classList.add("arrival");
  const block = { id, kind, el, shown: 0, ended: !message.open };
  setSegments(block, message.segments);
  blocks.set(id, block);
  turn.append(el);
  if (loading) turn.append(loading);
  if (message.animate && cps) { queue.push(block); tick(); }
  else { draw(block, Infinity); block.shown = Infinity; }
  if (kind === "player" || afterFight) toTurn(turn, afterFight ? .32 : .14);
  else follow(el);
}

function stream(message) {
  let block = blocks.get(message.id);
  if (!block) {
    add({ ...message, t: "block", kind: "narrative", animate: false, open: true });
    block = blocks.get(message.id);
    block.el.replaceChildren(); block.shown = 0; block.ended = false;
    queue.push(block);
  } else setSegments(block, message.segments);
  if (message.done) block.ended = true;
  if (message.segments.length) setLoading(false);
  tick();
}

// Nobody is watching a hidden window, and Python waits for text to finish appearing.
function flush() {
  while (queue.length) {
    const item = queue[0];
    if (item.run) item.run(0, true);
    else if (!item.ended) return;
    else { item.shown = Infinity; redraw(item); }
    queue.shift();
  }
}
document.addEventListener("visibilitychange", () => { if (document.hidden) flush(); else tick(); });

function tick() {
  if (document.hidden) return flush();
  if (ticking) return;
  ticking = true; before = performance.now();
  requestAnimationFrame(step);
}

function step(now) {
  const elapsed = Math.min(100, now - before); before = now;
  const item = queue[0];
  if (!item || document.hidden) { ticking = false; return; }
  if (item.run) { if (item.run(now)) queue.shift(); }
  else {
    const length = lengthOf(item);
    item.shown = cps ? item.shown + elapsed / 1000 * Math.max(cps, length / LONGEST_WRITE) : length + FADE;
    const finished = item.shown >= length + (item.ended ? FADE : 0);
    if (!item.ended) item.shown = Math.min(item.shown, length);
    if (finished && item.ended) { queue.shift(); item.shown = Infinity; redraw(item); }
    else draw(item, Math.floor(item.shown));
    follow(item.el);
  }
  requestAnimationFrame(step);
}

const writing = () => queue.some(item => !item.run && (item.ended || item.shown < lengthOf(item) - 1));
function finishText() {
  for (const item of queue) if (!item.run) item.shown = lengthOf(item) + (item.ended ? FADE : 0);
  tick();
}

// A new turn starts near the top and fills downward, so the text you are reading stays put.
function toTurn(turn, share = .14) {
  readerMoved = false;
  const top = turn.offsetTop - turns.offsetTop - story.clientHeight * share;
  story.scrollTo({ top, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}
// Fight lines are short and need an answer, so those are kept in view.
function follow(el) {
  if (!$("fight").hidden && !readerMoved) {
    const over = el.getBoundingClientRect().bottom + 14 - story.getBoundingClientRect().bottom;
    if (over > 0) story.scrollTop += over;
  }
  showMore();
}
function showMore() {
  const el = currentTurn().lastElementChild;
  const below = el && el.getBoundingClientRect().bottom - story.getBoundingClientRect().bottom > 8;
  $("more").hidden = !below;
  if (below) $("more").textContent = blocks.size && readerMoved && story.scrollTop < currentTurn().offsetTop - story.clientHeight ? "Back to the latest" : "Continue reading";
}
$("more").onclick = () => {
  const latest = currentTurn();
  if ($("more").textContent === "Continue reading") story.scrollBy({ top: story.clientHeight * .82, behavior: "smooth" });
  else toTurn(latest);
};
// Remember what sits at the top, so resizing the window keeps your place.
let place = null;
function notePlace() {
  const box = story.getBoundingClientRect();
  const el = document.elementFromPoint(turns.getBoundingClientRect().left + turns.clientWidth / 2, box.top + 40)?.closest?.(".block");
  if (!el) return;
  const at = el.getBoundingClientRect();
  place = { el, share: (box.top - at.top) / (at.height || 1) };
}
new ResizeObserver(() => {
  if (!place?.el.isConnected) return;
  const at = place.el.getBoundingClientRect();
  story.scrollTop += at.top + place.share * at.height - story.getBoundingClientRect().top;
}).observe(story);
story.addEventListener("scroll", () => {
  notePlace();
  if (story.scrollHeight - story.scrollTop - story.clientHeight < 4) readerMoved = false;
  showMore();
});
// Pressing on the story itself, not its text, means the scroll bar.
story.addEventListener("pointerdown", event => { if (event.target === story) readerMoved = true; });
story.addEventListener("click", event => { if (writing() && !event.target.closest(".known") && getSelection().isCollapsed) finishText(); });
story.addEventListener("wheel", () => { readerMoved = true; }, { passive: true });

function setLoading(on) {
  loading?.remove(); loading = null;
  if (onTitle()) {
    if (!on) return closeMenu();
    const el = make("div", "menu opening");
    const stop = make("button", "stop", "Stop");
    stop.onclick = () => { stop.disabled = true; stop.textContent = "Stopping"; game.send({ t: "command", text: "/cancel" }); };
    note = "";
    el.append(make("h2", "", starting), make("p", "thinking", "Writing your opening scene"), stop);
    return openMenu(el);
  }
  if (on) { loading = make("p", "thinking", "The narrator is writing"); currentTurn().append(loading); follow(loading); }
}

/* ── looking something up ──────────────────────────────────────────────────── */

const card = $("card");
let opener = null, pinned = false, hoverTimer = 0, aliases = {};

function showCard(el, pin) {
  const text = info[el.dataset.key];
  if (!text) return;
  hideCard();
  const [head, ...lines] = text.split("\n"), [name, ...rest] = head.split(" — "), about = rest.join(", ");
  if (aliases[el.dataset.key]) lines.push("Also called " + aliases[el.dataset.key].join(", ") + ".");
  if (about) lines.unshift(about[0].toUpperCase() + about.slice(1) + ".");
  card.replaceChildren(make("h3", "", name), ...lines.filter(Boolean).map(line => make("p", "", line)));
  card.setAttribute("aria-label", name);
  card.hidden = false; opener = el; pinned = pin; el.classList.add("open");
  const at = el.getClientRects()[0], box = card.getBoundingClientRect();
  const under = at.bottom + 8 + box.height < innerHeight - 12;
  card.style.left = Math.max(12, Math.min(at.left - 18, innerWidth - box.width - 12)) + "px";
  card.style.top = Math.max(12, under ? at.bottom + 8 : at.top - box.height - 8) + "px";
}
function hideCard() { clearTimeout(hoverTimer); opener?.classList.remove("open"); card.hidden = true; opener = null; pinned = false; }

document.addEventListener("click", event => {
  const known = event.target.closest(".known");
  if (known) { const again = pinned && opener === known; hideCard(); if (!again) showCard(known, true); }
  else if (!card.contains(event.target)) hideCard();
  if (!event.target.closest("#reading, #open-reading")) toggleReading(false);
});
document.addEventListener("mouseover", event => {
  const known = event.target.closest(".known");
  if (known && !pinned) { clearTimeout(hoverTimer); hoverTimer = setTimeout(() => showCard(known, false), 260); }
});
document.addEventListener("focusin", event => { if (event.target.matches(".known:focus-visible")) showCard(event.target, false); });
document.addEventListener("focusout", event => { if (event.target === opener && !pinned) hideCard(); });
document.addEventListener("mouseout", event => { if (event.target.closest(".known") && !pinned) hideCard(); });
story.addEventListener("scroll", () => { if (!card.hidden && opener && story.contains(opener)) hideCard(); });

/* ── around the story ──────────────────────────────────────────────────────── */

const WIDGETS = { people: "Here with you", ways: "Ways on", quests: "Quests", items: "Carrying", known: "People and places met" };
const side = $("side"), lists = {};
for (const name of [...new Set([...saved("widgets", []), ...Object.keys(WIDGETS)])]) {
  if (!WIDGETS[name]) continue;
  const widget = make("details", "widget"), summary = make("summary", "", WIDGETS[name]);
  widget.dataset.name = name; widget.open = !saved("closed", ["known"]).includes(name);
  lists[name] = make("div"); widget.append(summary, lists[name]); side.append(widget);
  summary.draggable = true; summary.title = "Drag to reorder";
  summary.ondragstart = event => { event.dataTransfer.setData("text/plain", name); widget.classList.add("dragging"); };
  summary.ondragend = () => { widget.classList.remove("dragging"); saveWidgets(); };
  widget.ondragover = event => {
    const moving = side.querySelector(".dragging");
    if (!moving) return;
    event.preventDefault();
    const box = widget.getBoundingClientRect();
    if (moving !== widget) widget[event.clientY < box.top + box.height / 2 ? "before" : "after"](moving);
  };
  widget.ontoggle = saveWidgets;
  summary.onkeydown = event => {
    if (!event.altKey || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    if (event.key === "ArrowUp") widget.previousElementSibling?.before(widget); else widget.nextElementSibling?.after(widget);
    summary.focus(); saveWidgets();
  };
}
function saveWidgets() {
  const all = [...side.children];
  save("widgets", all.map(w => w.dataset.name));
  save("closed", all.filter(w => !w.open).map(w => w.dataset.name));
}

function list(name, rows, empty) {
  const ul = make("ul");
  ul.append(...rows.map(row => { const li = make("li"); li.append(...[row].flat()); return li; }));
  lists[name].replaceChildren(rows.length ? ul : make("p", "none", empty));
}
function known(name, role) {
  const key = name.toLowerCase();
  return span(name, role, info[key] ? key : "");
}

let met = [];   // [name, role] for everyone and everywhere, not only what is here
const search = make("input"); search.placeholder = "Find a name"; search.setAttribute("aria-label", "Find a name");
search.oninput = drawKnown;
function drawKnown() {
  const wanted = search.value.trim().toLowerCase();
  const rows = met.filter(([name]) => name.toLowerCase().includes(wanted)
    || (aliases[name.toLowerCase()] || []).some(other => other.toLowerCase().includes(wanted)));
  const typing = document.activeElement === search;
  list("known", rows.map(([name, role]) => known(name, role)), wanted ? "No name like that." : "Nobody and nowhere yet.");
  if (met.length > 8) { lists.known.prepend(search); if (typing) search.focus(); }
}

let status = {}, world = {}, items = [];
function drawAround() {
  $("place").textContent = status.location && status.location !== "unknown" ? status.location : "";
  $("when").textContent = [world.day && `Day ${world.day}`, status.time, world.season, world.weather].filter(Boolean).join(", ");
  const share = status.max_hp ? Math.max(0, status.hp / status.max_hp) : 1;
  $("hp-label").textContent = status.max_hp ? `Health ${status.hp} of ${status.max_hp}` : "";
  setBar($("hp-bar"), share);
  $("coin").textContent = world.coin == null ? "" : `${world.coin} coin`;
  const bare = value => !value || value === "none";
  $("gear").textContent = [status.weapon, status.armor].filter(v => !bare(v)).join(", ");
  $("buffs").textContent = world.buffs || "";
  const row = (left, right) => { const r = make("div", "row"); r.append(left, right); return r; };
  list("people", (world.people || []).map(([name, mood]) => row(known(name, "npc"), make("span", "m-" + mood, mood))), "Nobody you know.");
  list("ways", (world.exits || []).map(([way, place]) => [known(place, "location"), make("div", "", way)]), "No paths found yet.");
  list("items", items.map(name => known(name, "item")), "Nothing yet.");
}
function setBar(bar, share) {
  bar.style.setProperty("--hp-color", `color-mix(in srgb, var(--STATUS_HP_GOOD) ${Math.round(share * 100)}%, var(--STATUS_HP_FILL))`);
  for (const part of bar.children) part.style.width = share * 100 + "%";
}

/* ── writing a move ────────────────────────────────────────────────────────── */

const input = $("input"), menu = $("commands");
let history = [], historyAt = 0, draft = "", picked = 0;

function grow() { input.style.height = "auto"; if (input.scrollHeight) input.style.height = input.scrollHeight + 1 + "px"; }
function setInput(text) { input.value = text; grow(); input.setSelectionRange(text.length, text.length); suggest(); }

function suggest() {
  const typed = input.value.toLowerCase();
  const matches = /^\/\S*$/.test(typed) ? commands.filter(([name]) => name.startsWith(typed)) : [];
  menu.hidden = !matches.length || (matches.length === 1 && matches[0][0] === typed);
  picked = 0;
  menu.replaceChildren(...matches.map(([name, what], i) => {
    const li = make("li"); li.setAttribute("role", "option"); li.setAttribute("aria-selected", i === 0);
    li.append(make("b", "", name), make("span", "", what));
    li.onmousedown = event => { event.preventDefault(); setInput(name + " "); };
    return li;
  }));
}
function pick(step) {
  const rows = [...menu.children];
  picked = (picked + step + rows.length) % rows.length;
  rows.forEach((row, i) => row.setAttribute("aria-selected", i === picked));
  rows[picked].scrollIntoView({ block: "nearest" });
}
function submit() {
  const text = input.value.trim();
  if (writing()) finishText();
  if (question?.kind === "input") { if (text || question.allow_empty) answer(text); }
  else if (inCall && text) game.send({ t: "command", text });
}
function accepted({ text }) {
  if (question?.kind === "input" && !inCall) question = null;
  if (input.value.trim() !== text) return;   // something newer is being written
  if (text && history.at(-1) !== text) history.push(text);
  historyAt = history.length; draft = "";
  setInput("");
}
$("composer").onsubmit = event => { event.preventDefault(); submit(); };
$("stop").onclick = () => game.send({ t: "command", text: "/cancel" });
input.oninput = () => { grow(); suggest(); };
input.onblur = () => { menu.hidden = true; };
input.onkeydown = event => {
  const open = !menu.hidden;
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (open) {
      const [name, , needsMore] = commands.find(([name]) => name === menu.children[picked].firstChild.textContent);
      setInput(name + (needsMore ? " " : ""));
      if (needsMore) return;
    }
    submit();
  } else if ((event.key === "Tab" || (event.key === "ArrowRight" && input.selectionStart === input.value.length)) && open) { event.preventDefault(); setInput(menu.children[picked].firstChild.textContent + " "); }
  else if (event.key === "ArrowDown" && open) { event.preventDefault(); pick(1); }
  else if (event.key === "ArrowUp" && open) { event.preventDefault(); pick(-1); }
  else if (event.key === "ArrowUp" && historyAt > 0 && !input.value.slice(0, input.selectionStart).includes("\n")) {
    event.preventDefault(); if (historyAt === history.length) draft = input.value; setInput(history[--historyAt]);
  } else if (event.key === "ArrowDown" && historyAt < history.length && !input.value.slice(input.selectionEnd).includes("\n")) {
    event.preventDefault(); historyAt++; setInput(historyAt === history.length ? draft : history[historyAt]);
  }
};

/* ── fights ────────────────────────────────────────────────────────────────── */

const INTENT = { attack: "Closing in", guard: "Guarding", wind_up: "Winding up a heavy blow" };
const GONE = { down: "Down", fled: "Ran", surrendered: "Gave up" };
const foes = new Map();

function drawFight(message) {
  for (const id of [...foes.keys()]) if (!message.enemies.some(e => e.id === id)) { foes.get(id).remove(); foes.delete(id); }
  for (const enemy of message.enemies) {
    let el = foes.get(enemy.id);
    if (!el) {
      el = make("div"); el.append(make("strong"), make("span", "bar"), make("p"));
      el.children[1].append(make("i"), make("b"));
      foes.set(enemy.id, el); $("foes").append(el);
    }
    el.className = "foe " + (enemy.status ? "out" : enemy.intent);
    el.children[0].textContent = enemy.name;
    setBar(el.children[1], enemy.max_hp ? enemy.hp / enemy.max_hp : 0);
    el.children[2].replaceChildren(make("span", "intent", GONE[enemy.status] || INTENT[enemy.intent] || ""),
      make("span", "", `${enemy.hp} of ${enemy.max_hp}`), ...(enemy.effects ? [make("span", "effects", enemy.effects)] : []));
  }
  const { player } = message;
  status = { ...status, hp: player.hp, max_hp: player.max_hp, weapon: player.weapon, armor: player.armor === "none" ? "" : `${player.armor} armor` };
  world = { ...world, buffs: player.buffs };
  drawAround();
}
function askFight(message) {
  const targets = message.values.every(value => foes.has(value));
  $("choices").replaceChildren(...message.options.map((label, i) => {
    const button = make("button"); button.append(make("kbd", "", i + 1), label);
    button.onclick = () => choose(i);
    return button;
  }));
  if (targets) message.values.forEach((value, i) => { const el = foes.get(value); el.classList.add("pick"); el.onclick = () => choose(i); });
  if (targets) { const back = make("button", "", "Back"); back.onclick = () => choose(-1); $("choices").append(back); }
  $("choices").children[message.focus || 0]?.focus();
}
function choose(index) {
  if (question?.kind !== "fight") return;
  answer(index);
  $("choices").replaceChildren();
  for (const el of foes.values()) { el.classList.remove("pick"); el.onclick = null; }
}
function askFightText(message) {
  $("fight-form").hidden = false;
  $("fight-text").placeholder = "Describe what you do"; $("fight-text").value = ""; $("fight-text").focus();
}
$("fight-back").onclick = () => fightText("");
function fightText(value) { $("fight-form").hidden = true; answer(value); }
$("fight-form").onsubmit = event => { event.preventDefault(); fightText($("fight-text").value); };

function setFight(on) {
  $("fight").hidden = !on; $("composer").hidden = on;
  if (on) readerMoved = false;
  else { foes.clear(); $("foes").replaceChildren(); $("choices").replaceChildren(); $("fight-form").hidden = true; }
  Sky.fight(on);
  requestAnimationFrame(() => { const el = currentTurn().lastElementChild; if (el) follow(el); });
}

/* ── menus ─────────────────────────────────────────────────────────────────── */

const overlay = $("overlay");
function closeMenu() { overlay.className = ""; overlay.hidden = true; overlay.replaceChildren(); }
function openMenu(el) { hideCard(); toggleReading(false); overlay.replaceChildren(el); overlay.hidden = false; el.querySelector("input, .options button")?.focus(); }
function answerMenu(value) { closeMenu(); answer(value); }

function askMenu({ title, subtitle, options, body, layout }) {
  const opening = title === "THE GAME";
  if (opening) { document.body.classList.add("title"); note = ""; }
  const el = make("div", "menu" + (opening ? " opening" : ""));
  el.append(make("h2", "", opening ? "The Game" : title));
  if (subtitle) el.append(make("p", "subtitle", subtitle));
  if (onTitle() && note && !opening) el.append(make("p", "subtitle", note));
  if (body) el.append(make("div", "body", body));
  const row = make("div", "options " + layout);
  options.forEach((label, i) => {
    const [name, ...rest] = label.split(" — "), button = make("button", "", name);
    if (rest.length) button.append(make("small", "", rest.join(", ")));
    button.onclick = () => answerMenu(i);
    row.append(button);
  });
  el.append(row); openMenu(el);
}
function askTheme() {
  const el = make("div", "menu"), row = make("div", "options"), current = document.body.dataset.theme;
  el.append(make("h2", "", "Theme"), make("p", "subtitle", "Each one shows as you move over it."), row);
  for (const { key, label, colors } of Object.values(themes)) {
    const button = make("button", "", label), dots = make("span", "swatches");
    for (const name of ["BG_COLOR", "PROMPT_COLOR", "HIGHLIGHT_LOCATION", "HIGHLIGHT_NPC"]) { const dot = make("i"); dot.style.background = colors[name]; dots.append(dot); }
    button.append(dots);
    button.onfocus = () => setTheme(key);
    button.onmouseenter = () => { button.focus(); setTheme(key); };   // so Enter always picks what is showing
    button.onclick = () => answerMenu(key);
    row.append(button);
    if (key === current) requestAnimationFrame(() => button.focus());
  }
  const back = make("button", "", "Back"); back.onclick = () => answerMenu(BACK); row.append(back);
  openMenu(el); overlay.classList.add("preview");
}
function askForm(title, intro, fields, action, cancel) {
  const el = make("form", "menu"), body = make("div", "fields"), inputs = {};
  el.append(make("h2", "", title), make("p", "subtitle", intro));
  for (const [name, label, hint, big, type] of fields) {
    const field = make("label", "", label); field.append(make("span", "", hint));
    inputs[name] = make(big ? "textarea" : "input"); if (big) inputs[name].rows = 3; else inputs[name].type = type || "text";
    field.append(inputs[name]); body.append(field);
  }
  el.append(body);
  // Enter in a one-line field moves on. Only the last one, or the button, begins.
  const all = Object.values(inputs);
  body.onkeydown = event => {
    const next = all[all.indexOf(event.target) + 1];
    if (event.key === "Enter" && event.target.tagName === "INPUT" && next) { event.preventDefault(); next.focus(); }
  };
  const back = make("button", "", "Back"), go = make("button", "main", action);
  back.type = "button"; back.onclick = () => answerMenu(cancel);
  const row = make("div", "actions"); row.append(back, go); el.append(row);
  el.onsubmit = event => { event.preventDefault(); if (inputs.name) starting = inputs.name.value.trim() || "Wanderer"; answerMenu(Object.fromEntries(Object.entries(inputs).map(([k, v]) => [k, v.value]))); };
  openMenu(el);
}
const askNewGame = () => askForm("New game", "Fill in as much or as little as you like.", [
  ["name", "Name", "Blank means Wanderer."],
  ["setting", "Setting", "A steampunk city, a space frontier. Blank means medieval fantasy."],
  ["background", "Who you are", "Your history, and any gear you start with.", true],
  ["tone", "How it should read", "Wry, warm, a little hardboiled."],
  ["notes", "Anything else", "No magic, start aboard a failing airship.", true]], "Begin", null);
const askKey = () => askForm("API key", "It is saved in the game's own settings file on this Mac.",
  [["api_key", "Key", "Paste it here.", false, "password"]], "Save key", null);

function pause() {
  if (question?.kind !== "input") return;
  const { id } = question; question = null;
  game.send({ t: "answer", id, value: PAUSE });
}
$("open-menu").onclick = pause;

/* ── keys, text settings, themes ───────────────────────────────────────────── */

document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    event.preventDefault();
    if (!card.hidden) return hideCard();
    if (!$("reading").hidden) return toggleReading(false);
    if (!menu.hidden) { menu.hidden = true; return; }
    if (!overlay.hidden) return question && answerMenu(question?.kind === "newgame" || question?.kind === "key" ? null : question?.kind === "theme" ? BACK : -1);
    if (writing()) return finishText();
    if (question?.kind === "fight_text") return fightText("");
    if (question?.kind === "fight") return choose(-1);
    return pause();
  }
  const typing = /^(INPUT|TEXTAREA)$/.test(document.activeElement?.tagName);
  if ((event.key === "Enter" || event.key === " ") && event.target.classList?.contains("known")) { event.preventDefault(); event.target.click(); return; }
  if (typing || event.metaKey || event.ctrlKey || event.altKey) return;
  const row = !overlay.hidden ? overlay.querySelector(".options") : question?.kind === "fight" ? $("choices") : null;
  if (row) {
    const buttons = [...row.children], at = buttons.indexOf(document.activeElement);
    const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1, s: 1, d: 1, w: -1, a: -1 }[event.key];
    if (step) { event.preventDefault(); buttons[(at + step + buttons.length) % buttons.length]?.focus(); }
    else if (row.id === "choices" && question.options[event.key - 1]) choose(event.key - 1);
  } else if (event.key.length === 1 && overlay.hidden && !$("composer").hidden) input.focus();
});

const reading = { size: 19, width: 66, lead: 1.62, ...saved("reading", {}) };
function applyReading() {
  const root = document.documentElement.style;
  root.setProperty("--size", reading.size / 16 + "rem"); root.setProperty("--measure", reading.width); root.setProperty("--lead", reading.lead);
  $("r-size").value = reading.size; $("r-width").value = reading.width; $("r-lead").value = reading.lead;
  save("reading", reading); showMore();
}
$("r-size").oninput = event => { reading.size = +event.target.value; applyReading(); };
$("r-width").oninput = event => { reading.width = +event.target.value; applyReading(); };
$("r-lead").oninput = event => { reading.lead = +event.target.value; applyReading(); };
function toggleReading(on) { $("reading").hidden = !on; $("open-reading").setAttribute("aria-expanded", on); }
$("open-reading").onclick = () => toggleReading($("reading").hidden);

function setSide(on) { document.body.classList.toggle("no-side", !on); $("open-side").setAttribute("aria-expanded", on); }
function toggleSide() { const on = document.body.classList.contains("no-side"); setSide(on); if (!document.body.classList.contains("narrow")) save("side", on); }
$("open-side").onclick = toggleSide;

let scale = saved("scale", 1);
function layout() {
  document.documentElement.style.setProperty("--scale", scale);
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize), body = document.body.classList;
  const wasNarrow = body.contains("narrow"), narrow = innerWidth / rem < 57;
  body.toggle("narrow", narrow); body.toggle("short", innerHeight / rem < 45 || innerWidth / rem < 39); body.toggle("tiny", innerHeight / rem < 41);
  if (narrow !== wasNarrow) setSide(!narrow && saved("side", true));
  grow();
}
addEventListener("resize", layout);
game.onView(action => {
  if (action === "side") return toggleSide();
  scale = action === "normal" ? 1 : Math.max(.7, Math.min(2, Math.round((scale + (action === "bigger" ? .1 : -.1)) * 10) / 10));
  save("scale", scale); layout();
});

function setTheme(key) {
  document.body.dataset.theme = key;
  for (const [name, color] of Object.entries(themes[key].colors)) document.documentElement.style.setProperty("--" + name, color);
  Sky.paint(themes[key].colors);
  const color = themes[key].colors.INPUT_BG;
  game.look({ color, light: parseInt(color.slice(1, 3), 16) > 128 });
}

/* ── messages from Python ──────────────────────────────────────────────────── */

const ASK = { input: () => { if (!onTitle()) input.focus(); }, menu: askMenu, theme: askTheme, newgame: askNewGame, key: askKey, fight: askFight, fight_text: askFightText };

const HANDLE = {
  setup(m) { themes = Object.fromEntries(m.themes.map(t => [t.key, t])); commands = m.commands; cps = m.cps; setTheme(m.theme); },
  ask(m) { question = m; ASK[m.kind](m); },
  accepted, block: add, stream,
  remove(m) { for (const id of m.ids) { const el = blocks.get(id)?.el, turn = el?.parentElement; el?.remove(); if (turn && !turn.children.length) turn.remove(); queue = queue.filter(item => item.id !== id); blocks.delete(id); } showMore(); },
  clear() { queue = []; blocks.clear(); turns.replaceChildren(); loading = null; history = []; setFight(false); setInput(""); showMore(); },
  loading(m) { setLoading(m.on); },
  drain(m) { queue.push({ run() { game.send({ t: "drained", id: m.id }); return true; } }); tick(); },
  call(m) { inCall = m.active; $("stop").hidden = !m.active; $("send").hidden = m.active; },
  restore(m) { if (!input.value) setInput(m.text); },
  context(m) {
    info = m.info; items = m.items; aliases = {};
    met = [[m.player, "name"], ...m.people.map(name => [name, "npc"]), ...m.places.map(name => [name, "location"])].filter(([name]) => name);
    document.title = m.player ? `${m.player}'s Tale` : "The Game";
    if (opener && !info[opener.dataset.key]) hideCard();
    drawAround(); drawKnown();
  },
  aliases(m) { aliases = m.names; drawKnown(); },
  status(m) {
    if (onTitle()) {   // the campaign is open: leave the opening screen
      document.body.classList.remove("title");
      if (starting) { queue = []; blocks.clear(); turns.replaceChildren(); starting = ""; }
    }
    status = m; Sky.set({ place: m.location }); drawAround();
  },
  world(m) { world = m; Sky.set({ hour: m.hour, weather: m.weather || "", season: m.season, day: m.day, kind: m.place_type || "", setting: m.setting }); drawAround(); },
  quests(m) { list("quests", m.quests.map(([title, detail]) => { const q = make("div", "quest"); q.append(make("strong", "", title), detail); return q; }), "Nothing taken on yet."); },
  theme(m) { setTheme(m.name); }, speed(m) { cps = m.cps; },
  fight_intro() { Sky.fight(true); let start = 0; queue.push({ run(now, skip) { start ||= now; return skip || now - start > 900; } }); tick(); },
  fight_open() { setFight(true); }, fight: drawFight, fight_close() { setFight(false); },
};

game.onMessage(message => HANDLE[message.t]?.(message));
applyReading();
setSide(saved("side", true));
layout();
{ const now = new Date(); Sky.set({ hour: now.getHours() + now.getMinutes() / 60 }); }
new ResizeObserver(([entry]) => { document.documentElement.style.setProperty("--dock", entry.target.offsetHeight + "px"); const el = currentTurn().lastElementChild; if (el) follow(el); }).observe($("dock"));
game.start();
