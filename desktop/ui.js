"use strict";

const $ = id => document.getElementById(id);
const saved = (key, fallback) => JSON.parse(localStorage.getItem(key) ?? "null") ?? fallback;
const save = (key, value) => localStorage.setItem(key, JSON.stringify(value));
const still = matchMedia("(prefers-reduced-motion: reduce)");
const onTitle = () => document.body.classList.contains("title");

function make(tag, className = "", ...children) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  el.append(...children.flat().filter(child => child !== null && child !== undefined && child !== ""));
  return el;
}
function button(label, act, className = "button") {
  const el = make("button", className, label);
  el.type = "button";
  el.onclick = act;
  return el;
}
const sentence = text => text ? text[0].toUpperCase() + text.slice(1) : "";
const alike = (items, key) => Object.values(Object.groupBy(items, key));
const tally = more => more.length ? `, ${more.length + 1}` : "";
const count = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;

const THEMES = {
  hearth: ["Hearth", "#2a211a #3e3127 #5f4c3b #17110c #efe2cc #b8a68e #e8a93e #e58f52 #a3c078 #dcb76e #9cba6a #e8745a #f5dcab"],
  ink: ["Ink and brass", "#17191e #262a33 #414856 #0b0c0f #e2e4e8 #98a1ad #e8b04e #dd9450 #6fd3b2 #d9c27a #7fc68c #f07e72 #f0dcb0"],
  lamplight: ["Lamplight", "#2a2236 #362c44 #473a58 #171220 #f3e6d3 #b9a7bd #f5b963 #f0a08c #9fc7dc #e9cf7c #a6ca86 #ee7d6d #fbdcae"],
  ember: ["Ember", "#33211d #422b25 #573a30 #1c100e #f6e4d2 #c4a394 #f59a54 #f2b49b #a9c6bd #edc96a #b3c47d #f0705c #ffd9ad"],
  matcha: ["Matcha", "#22302a #2c3d35 #3b5147 #121c18 #eaf0dd #a3b8a5 #b9d676 #f0b490 #97cfc6 #e6cf7f #a5d182 #ee8472 #f3e9b8"],
  wisteria: ["Wisteria", "#2b2745 #383358 #4b4573 #171430 #ece6fa #aea6cf #c5a3f4 #f3a5c5 #98c4ee #ecd08a #a2d3a4 #f3808f #f3dcf6"],
  harbor: ["Harbor", "#1b2b3e #243850 #324b69 #0d1826 #e3edf4 #98afc4 #78c6d8 #f2ad95 #8fd0c2 #e8cd80 #9ccf93 #ef7f76 #f6e4bf"],
  daybook: ["Daybook", "#e4eae1 #d5ddd4 #bccabf #7c8f86 #263034 #4a5857 #8c4021 #8a3049 #1b5668 #674a06 #2d5a29 #9a2a21 #213c70"],
  parchment: ["Parchment", "#f0e5cc #e3d5b5 #c0aa80 #a8926b #33261a #655239 #95420f #8f2f3f #2a5e51 #6a4a00 #41601d #9e2a1c #573067"],
  phosphor: ["Green screen", "#0c1911 #152a1c #2c4f36 #050b07 #b9f3c2 #74b182 #4dfa86 #dcf07c #7eeed6 #c9e58c #5fdc7e #ff8d6a #dfffe3"],
  neon: ["Neon", "#17152b #211d3d #322b5a #0a0817 #e8e6ff #9b95c9 #5ee6dc #ff86b8 #6fc3ff #ffd166 #7df0a0 #ff5f7a #ffe3f4"],
  terminal: ["Terminal", "#1d1608 #2a200c #3f3114 #0d0a03 #ffcf70 #b98f45 #ffb52e #ffdf9e #f5c25a #ffe08a #d8d26a #ff8a4c #ffe9b8"],
};
const LIGHT = { daybook: "#f7f8f2", parchment: "#fcf6e6" };
const COLORS = ["panel", "raise", "press", "line", "text", "dim", "lamp", "person", "place", "item", "good", "bad", "speech"];
const FACES = {
  terminal: ["Terminal", '"PT Mono", Menlo, Consolas, monospace', .6],
  typewriter: ["Typewriter", '"American Typewriter", "Courier New", serif', .52],
  book: ["Book", 'Charter, "Iowan Old Style", Georgia, serif', .5],
  plain: ["Plain", '"Avenir Next", "Segoe UI", system-ui, sans-serif', .5],
};
const SPEEDS = { instant: ["Instant", 0], quick: ["Quick", 160], steady: ["Steady", 80], slow: ["Slow", 40] };

const settings = {
  theme: "hearth", face: "terminal", speed: "quick", size: 17, width: 66, lead: 1.6,
  motion: true, names: true, panels: true, lines: true, scale: 1, ...saved("look", {}),
};
const typingSpeed = () => still.matches ? 0 : SPEEDS[settings.speed][1];

const column = () => settings.width * FACES[settings.face][2] * settings.size / 16 + 5;
function applySettings() {
  const root = document.documentElement.style, colors = THEMES[settings.theme][1].split(" "), light = LIGHT[settings.theme];
  COLORS.forEach((name, i) => root.setProperty("--" + name, colors[i]));
  root.setProperty("--well", light || colors[3]);
  root.setProperty("--prose", FACES[settings.face][1]);
  root.setProperty("--size", settings.size / 16 + "rem");
  root.setProperty("--column", column() + "rem");
  root.setProperty("--lead", settings.lead);
  root.setProperty("--scale", settings.scale);
  document.body.classList.toggle("plain-names", !settings.names);
  document.body.classList.toggle("lines", settings.lines);
  document.body.classList.toggle("light", Boolean(light));
  Scene.ink(light ? [colors[4], colors[5], colors[2], light] : [colors[3], colors[2], colors[6], colors[12]]);
  Scene.pause(!settings.motion);
  game.look({ color: colors[3], light: Boolean(light) });
  save("look", settings);
  layout();
}
function change(name, value) {
  settings[name] = value;
  applySettings();
}

let wasNarrow = null;
function layout() {
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize), body = document.body.classList;
  const wide = innerWidth / rem, narrow = wide < 57;
  body.toggle("wide", wide >= Math.min(column(), 42) + 38);
  body.toggle("narrow", narrow);
  body.toggle("short", innerHeight / rem < 45);
  if (narrow !== wasNarrow) showPanels(narrow ? false : settings.panels);
  wasNarrow = narrow;
}
addEventListener("resize", layout);

let toastTimer = 0;
function toast(text) {
  $("toast").textContent = text;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4200);
}

const cap = (title, side = "") => make("div", "cap", make("h2", "", title), side && make("span", "side", side));
function bar(share) {
  const fill = make("i"), trail = make("b"), el = make("span", "bar", "[", make("span", "", trail, fill), "]");
  el.set = value => {
    const part = Math.max(0, Math.min(1, value)) * 100;
    fill.style.width = trail.style.width = part + "%";
    fill.style.background = `color-mix(in oklab, var(--good) ${part}%, var(--bad))`;
  };
  el.set(share);
  return el;
}
