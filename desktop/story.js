"use strict";

const LONGEST_WRITE = 8, KEEP_TURNS = 300, FIGHT_LINE_MS = 240;
const story = $("story"), turns = $("turns"), blocks = new Map();
let queue = [], ticking = false, before = 0, waiting = null, readerMoved = false, names = new Map(), namePattern = null;

function curl(text) {
  return text.replace(/(^|[\s([{\u2014\u2013-])"/g, "$1\u201c").replace(/"/g, "\u201d")
    .replace(/(^|[\s([{\u2014\u2013\u201c-])'/g, "$1\u2018").replace(/'/g, "\u2019");
}

function setNames(world) {
  names = new Map();
  const add = (name, kind, entry) => { if (name && !names.has(name.toLowerCase())) names.set(name.toLowerCase(), { kind, entry, name }); };
  world.people.forEach(person => add(person.name, "person", person));
  world.places.forEach(place => add(place.name, "place", place));
  world.items.forEach(item => add(item.name, "item", item));
  world.people.forEach(person => person.aliases.forEach(alias => add(alias, "person", person)));
  const words = [...names.keys()].sort((a, b) => b.length - a.length).map(name => curl(name).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  namePattern = words.length ? new RegExp(`(?<![\\p{L}\\p{N}])(${words.join("|")})(?![\\p{L}\\p{N}])`, "giu") : null;
}
const lookUp = text => names.get(text.toLowerCase().replace(/[\u2018\u2019]/g, "'").replace(/[\u201c\u201d]/g, '"'));

function nameLink(text, found) {
  const el = make("span", "name " + found.kind, text);
  el.tabIndex = 0;
  el.setAttribute("role", "button");
  el.dataset.name = found.name.toLowerCase();
  return el;
}
function withNames(text) {
  if (!namePattern) return [text];
  const parts = [];
  let at = 0;
  for (const match of text.matchAll(namePattern)) {
    const found = lookUp(match[0]);
    if (!found || (found.kind !== "item" && found.name[0] !== found.name[0].toLowerCase() && match[0][0] === match[0][0].toLowerCase())) continue;
    parts.push(text.slice(at, match.index), nameLink(match[0], found));
    at = match.index + match[0].length;
  }
  return [...parts, text.slice(at)];
}
function prose(text) {
  return curl(text).split(/(\u201c[^\u201d]*\u201d?)/).filter(Boolean)
    .map(part => part[0] === "\u201c" ? make("span", "speech", withNames(part)) : withNames(part)).flat();
}

function fill(block, text) {
  const { el } = block;
  if (block.kind !== "narrative") {
    el.querySelector(".text").replaceChildren(...withNames(curl(text)));
    return;
  }
  const paragraphs = text.split(/\n+/).filter(part => part.trim());
  paragraphs.forEach((part, i) => {
    const old = el.children[i];
    if (old?.source === part && old.namePattern === namePattern?.source) return;
    const p = make("p", "", prose(part));
    p.source = part; p.namePattern = namePattern?.source;
    if (old) old.replaceWith(p); else el.append(p);
  });
  while (el.children.length > paragraphs.length) el.lastElementChild.remove();
}

function newTurn() {
  const turn = make("section", "turn");
  turns.append(turn);
  if (turns.children.length > KEEP_TURNS) {
    turns.firstElementChild.remove();
    for (const [id, block] of blocks) { if (block.el.isConnected) break; blocks.delete(id); }
  }
  return turn;
}
const latest = () => turns.lastElementChild || newTurn();

function addBlock({ id, kind, text, label, arrival, instant }, open = false) {
  const afterFight = kind === "narrative" && latest().querySelector(".combat");
  const turn = kind === "player" || afterFight ? newTurn() : latest();
  const el = make("div", "block " + kind);
  if (kind !== "narrative") el.append(...label ? [make("strong", "", label), " "] : [], make("span", "text"));
  if (kind === "combat" && /^You\b/.test(text)) el.classList.add("yours");
  const block = { id, kind, el, shown: 0, ended: !open };
  blocks.set(id, block);
  fill(block, text);
  if (arrival) el.classList.add("arrival");
  turn.append(el);
  if (waiting) turn.append(waiting);
  if (instant) return showMore();
  if (kind === "player") return toTurn(turn);
  el.hidden = true;
  if (afterFight) queue.push({ run() { toTurn(turn, .3); return true; } });
  queue.push(kind === "narrative" ? block : revealLine(block));
  tick();
}

function revealLine(block) {
  let start = 0;
  return { id: block.id, run(now, skip) {
    if (!start) { block.el.hidden = false; follow(waiting || block.el); start = now || 1; }
    return skip || block.kind !== "combat" || !typingSpeed() || now - start > FIGHT_LINE_MS;
  } };
}

function streamBlock({ id, add, text, done, arrival }) {
  let block = blocks.get(id);
  if (!block) { addBlock({ id, kind: "narrative", text: "" }, true); block = blocks.get(id); block.text = ""; }
  block.text = text ?? block.text + add;
  fill(block, block.text);
  if (arrival) block.el.classList.add("arrival");
  block.ended = Boolean(done);
  setWaiting("");
  tick();
}

const faint = new Highlight(), unseen = new Highlight();
unseen.priority = 1;
CSS.highlights.set("unseen", unseen); CSS.highlights.set("faint", faint);
function hideRest(el, shown) {
  unseen.clear(); faint.clear();
  if (shown === Infinity) return;
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), stops = [shown, shown + 5].map(at => [at, new Range()]);
  let seen = 0;
  for (let node; stops.length && (node = walker.nextNode()); seen += node.length) {
    while (stops.length && seen + node.length >= stops[0][0]) {
      const [at, range] = stops.shift();
      range.setStart(node, at - seen);
      range.setEndAfter(el.lastChild);
      (stops.length ? faint : unseen).add(range);
    }
  }
}
const lengthOf = block => block.el.textContent.length;
function finish(block) { block.shown = Infinity; block.el.hidden = false; hideRest(block.el, Infinity); }

function tick() {
  if (document.hidden) return flush();
  if (ticking) return;
  ticking = true; before = performance.now();
  requestAnimationFrame(step);
}
function step(now) {
  const elapsed = Math.max(0, Math.min(100, now - before)), item = queue[0], speed = typingSpeed();
  before = now;
  if (!item || document.hidden) { ticking = false; return; }
  if (item.run) { if (item.run(now)) queue.shift(); }
  else {
    const length = lengthOf(item);
    item.el.hidden = false;
    item.shown = speed ? Math.min(length, item.shown + elapsed / 1000 * Math.max(speed, length / LONGEST_WRITE)) : length;
    if (item.shown >= length && item.ended) { finish(item); queue.shift(); }
    else hideRest(item.el, Math.floor(item.shown));
    follow(item.el);
  }
  requestAnimationFrame(step);
}
function flush() {
  while (queue.length && (queue[0].run || queue[0].ended)) { const item = queue.shift(); if (item.run) item.run(0, true); else finish(item); }
}
document.addEventListener("visibilitychange", tick);

const revealing = () => queue.some(item => !item.run && item.shown < lengthOf(item));
function skipReveal() {
  for (const item of queue) if (!item.run) item.shown = lengthOf(item);
  tick();
}

function removeBlocks(ids) {
  for (const id of ids) {
    const el = blocks.get(id)?.el, turn = el?.parentElement;
    el?.remove();
    if (turn && !turn.querySelector(".block")) turn.remove();
    queue = queue.filter(item => item.id !== id);
    blocks.delete(id);
  }
  hideRest(turns, Infinity);
  showMore();
}
function clearStory() {
  queue = []; blocks.clear(); turns.replaceChildren(); waiting = null;
  showMore();
}
function setWaiting(text) {
  waiting?.remove(); waiting = null;
  if (!text) return;
  waiting = make("p", "waiting", text);
  latest().append(waiting);
  follow(waiting);
}

function toTurn(turn, share = .1, smooth = true) {
  readerMoved = false;
  const top = turn.offsetTop - story.clientHeight * share;
  story.scrollTo({ top, behavior: smooth && !still.matches ? "smooth" : "instant" });
  showMore();
}
function follow(el) {
  if (!$("fight").hidden && !readerMoved) {
    const over = el.getBoundingClientRect().bottom + 14 - story.getBoundingClientRect().bottom;
    if (over > 0) story.scrollTop += over;
  }
  showMore();
}
function showMore() {
  const last = [...latest().children].findLast(el => !el.hidden), edge = story.getBoundingClientRect().bottom;
  const below = last && last.getBoundingClientRect().bottom - edge > 8;
  $("more").hidden = !below;
  $("more").textContent = below && latest().getBoundingClientRect().top > edge ? "Back to the latest" : "Continue reading";
}
$("more").onclick = () => {
  if ($("more").textContent === "Continue reading") story.scrollBy({ top: story.clientHeight * .8, behavior: "smooth" });
  else toTurn(latest());
};
let held = null;
function notePlace() {
  const box = story.getBoundingClientRect();
  const el = document.elementFromPoint(box.left + box.width / 2, box.top + 50)?.closest?.(".block > p, .block");
  if (!el || !story.contains(el)) return;
  const at = el.getBoundingClientRect();
  held = { el, share: (box.top - at.top) / (at.height || 1) };
}
new ResizeObserver(() => {
  if (held?.el.isConnected) {
    const at = held.el.getBoundingClientRect();
    story.scrollTop += at.top + held.share * at.height - story.getBoundingClientRect().top;
  }
  showMore();
}).observe(story);
story.addEventListener("scroll", () => {
  notePlace();
  if (story.scrollHeight - story.scrollTop - story.clientHeight < 4) readerMoved = false;
  showMore();
});
story.addEventListener("wheel", () => { readerMoved = true; }, { passive: true });
story.addEventListener("pointerdown", event => { if (event.target === story) readerMoved = true; });
story.addEventListener("click", event => {
  if (revealing() && !event.target.closest(".name") && getSelection().isCollapsed) skipReveal();
});
