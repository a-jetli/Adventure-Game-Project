"use strict";

const Scene = (() => {
  const canvas = document.getElementById("scene"), out = canvas.getContext("2d");
  const still = matchMedia("(prefers-reduced-motion: reduce)"), sheet = () => document.createElement("canvas").getContext("2d", { willReadFrequently: true });
  const plate = sheet(), land = sheet();
  const HORIZON = 68, REACH = 230;
  const LIGHT = [[0, .09, .27], [4.8, .1, .32], [6.3, .3, .86], [9, .5, .9], [12, .58, .94], [16, .5, .93], [18.4, .26, .88], [19.8, .15, .52], [21.5, .1, .29], [24, .09, .27]];
  const KINDS = [
    ["below", /cave|cavern|dungeon|crypt|tomb|\bmine|tunnel|sewer|catacomb|depths|underground|vault|burrow|\bden\b/i],
    ["inside", /tavern|\binn\b|house\b|\bhome|cottage|room|shop|store|library|archive|\bhall\b|kitchen|cellar|workshop|smithy|forge|temple|chapel|church|shrine|sanctum|office|apartment|[ -]bar\b|\bbar\b|caf[eé]|cabin|study|dwelling|barracks|clinic|interior|indoor|parlou?r|bunk|gathering/i],
    ["space", /\bspace|orbit|starship|asteroid|airlock|spaceport|spacecraft/i],
    ["water", /\bsea\b|ocean|harbou?r|dock|quay|\bport\b|pier|ship\b|boat|ferry|\blake|island|beach|coast|marsh|swamp|river|causeway|shore|bridge/i],
    ["city", /city|cyber|metropol|urban|arcade|skyscraper|district|plaza|megablock|\bstation|rooftop/i],
    ["woods", /wood|forest|grove|jungle|orchard|thicket|garden/i],
    ["ruin", /ruin|monolith|standing stones|barrow|graveyard|cemetery|abandoned/i],
    ["sand", /desert|dune|\bsand|wasteland|badland/i],
    ["town", /village|town|hamlet|market|square|settlement|street|farm|\bmill|stronghold|castle|keep\b|fort/i],
  ];
  const HARBOR = /harbou?r|dock|quay|\bport\b|pier|ferry/i, MODERN = /cyber|space|neon|sci-?fi|robot|android|futur|corporat|starship/i;

  let look = { hour: 19, day: 1, weather: "", season: "summer", place: "", type: "", setting: "" };
  let shown = 19, from = 19, moveStart = 0, moving = false, paused = false, timer = 0;
  let W = 0, H = 0, unit = 1, wide = 100, inks = [], sky = {}, kind = "hills", lamps = [], smoke = [], pane = null;

  const mix = (a, b, t) => a + (b - a) * t, clamp = (v, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, v));
  const tone = (v, alpha = 1) => { const c = Math.round(clamp(v) * 255); return `rgb(${c} ${c} ${c} / ${alpha})`; };
  function dice(text) {
    let a = 2166136261;
    for (const c of text) a = Math.imul(a ^ c.charCodeAt(0), 16777619);
    return () => {
      a = (a + 0x6D2B79F5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function shape(g, v, draw, alpha = 1) { g.fillStyle = typeof v === "number" ? tone(v, alpha) : v; g.beginPath(); draw(g); g.fill(); }
  const box = (g, x, y, w, h, v, alpha) => shape(g, v, () => g.rect(x, y, w, h), alpha);
  const round = (g, x, y, rx, ry, v, alpha) => shape(g, v, () => g.ellipse(x, y, rx, ry, 0, 0, 7), alpha);
  function glow(g, x, y, r, strength) {
    const light = g.createRadialGradient(x, y, 0, x, y, r);
    light.addColorStop(0, tone(1, strength)); light.addColorStop(.35, tone(1, strength * .4)); light.addColorStop(1, tone(1, 0));
    g.fillStyle = light; g.fillRect(x - r, y - r, r * 2, r * 2);
  }
  function fade(g, x0, y0, x1, y1, a, b) { const f = g.createLinearGradient(x0, y0, x1, y1); f.addColorStop(0, tone(a)); f.addColorStop(1, tone(b)); return f; }

  function readSky() {
    const hour = shown % 24, has = pattern => pattern.test(look.weather), at = Math.max(1, LIGHT.findIndex(row => row[0] > hour));
    const [h0, t0, l0] = LIGHT[at - 1], [h1, t1, l1] = LIGHT[at], t = (hour - h0) / (h1 - h0);
    const rain = has(/rain|drizzle|storm|shower|downpour/i), snow = has(/snow|flurr|blizzard|sleet/i), fog = has(/fog|mist|haze|smog|smoke/i);
    const cloud = rain || snow || has(/overcast|gr[ea]y/i) ? .8 : has(/cloud/i) ? .55 : fog ? .45 : .2;
    const low = mix(l0, l1, t), top = mix(t0, t1, t), flat = cloud > .5 ? .55 : 0;
    const day = hour > 5.6 && hour < 19.4, across = day ? (hour - 5.6) / 13.8 : ((hour + 4.6) % 24) / 10.2;
    sky = { rain, snow, fog, cloud, day, across, wind: has(/wind|gust|gale|storm|blizzard|breez/i) ? 1 : .2, top: mix(top, low * .6, flat), low: mix(low, low * .72, flat),
      dark: clamp(1 - (low - .2) / .6), white: snow || (/winter/i.test(look.season) && !/sand|city/.test(kind)) };
  }
  const kindOf = () => {
    const find = text => KINDS.find(([, words]) => words.test(text))?.[0];
    return find(look.type) || find(look.place) || (/\bspace|starship/i.test(look.setting) ? "space" : MODERN.test(look.setting) ? "city" : "hills");
  };

  function ridge(g, roll, base, rise, v, foot = v) {
    const waves = [.9, 2.1, 4.3, 9].map((f, i) => [f * (.8 + roll() * .4), roll() * 7, 1 / (1 + i * 1.7)]);
    const top = x => base - rise * (.5 + .32 * waves.reduce((sum, [f, p, a]) => sum + a * Math.sin(x / 90 * f + p), 0));
    shape(g, fade(g, 0, base - rise, 0, base + 14, v, foot), () => { g.moveTo(-REACH, 101); for (let x = -REACH; x <= REACH; x += 1) g.lineTo(x, top(x)); g.lineTo(REACH, 101); });
    return top;
  }
  function pine(g, x, y, size, v) {
    box(g, x - size * .03, y - size * .15, size * .06, size * .18, v * .6);
    for (let i = 0; i < 4; i++) {
      const top = y - size + i * size * .2, half = size * (.13 + i * .065), foot = top + size * .34;
      shape(g, v * (1 - i * .08), () => { g.moveTo(x, top); g.quadraticCurveTo(x + half * .3, foot - size * .08, x + half, foot); g.quadraticCurveTo(x, foot - size * .06, x - half, foot); g.quadraticCurveTo(x - half * .3, foot - size * .08, x, top); });
      if (sky.white) shape(g, v + .4, () => { g.moveTo(x, top); g.quadraticCurveTo(x - half * .3, foot - size * .08, x - half, foot); g.quadraticCurveTo(x - half * .2, foot - size * .12, x, top); });
    }
  }
  function branch(g, x, y, length, angle, width, roll) {
    if (length < 1.1) return;
    const x2 = x + Math.cos(angle) * length, y2 = y + Math.sin(angle) * length;
    g.lineWidth = width; g.beginPath(); g.moveTo(x, y); g.lineTo(x2, y2); g.stroke();
    for (const side of [-1, 1]) branch(g, x2, y2, length * (.62 + roll() * .16), angle + side * (.3 + roll() * .35), width * .66, roll);
  }
  function tree(g, x, y, size, v, roll) {
    g.strokeStyle = tone(v * .5); g.lineCap = "round";
    if (/winter/i.test(look.season)) return branch(g, x, y, size * .32, -Math.PI / 2 + (roll() - .5) * .2, size * .07, roll);
    g.lineWidth = size * .08; g.beginPath(); g.moveTo(x, y); g.quadraticCurveTo(x + size * .05, y - size * .3, x, y - size * .5); g.stroke();
    const puffs = Array.from({ length: 11 }, () => [x + (roll() - .5) * size * .62, y - size * (.5 + roll() * .4), size * (.13 + roll() * .1)]);
    for (const [px, py, r] of puffs) round(g, px, py + r * .25, r * 1.1, r, v * .72);
    for (const [px, py, r] of puffs) round(g, px - r * .2, py - r * .15, r * .72, r * .6, v * 1.3);
  }
  function house(g, x, y, roll, v) {
    const w = 9 + roll() * 8, h = 5.5 + roll() * 4, roof = 5 + roll() * 4, lean = (roll() - .5) * .8, over = 1;
    if (roll() > .3) {
      const cx = x + w * (.22 + roll() * .5);
      box(g, cx, y - h - roof - 1.4, 1.7, roof, v * .55); box(g, cx - .3, y - h - roof - 1.8, 2.3, .8, v * .7);
      smoke.push([cx + .8, y - h - roof - 2, roll() * 9]);
    }
    shape(g, fade(g, x, 0, x + w, 0, v * 1.25, v * .85), () => g.rect(x, y - h, w, h + 3));
    shape(g, fade(g, 0, y - h - roof, 0, y - h, v * .75, v * .42), () => {
      g.moveTo(x - over, y - h + .7); g.quadraticCurveTo(x + w * .24, y - h - roof * .47, x + w / 2 + lean, y - h - roof); g.quadraticCurveTo(x + w * .76, y - h - roof * .47, x + w + over, y - h + .7);
    });
    if (sky.white) shape(g, .5 + v * .7, () => {
      g.moveTo(x - over, y - h + .5); g.quadraticCurveTo(x + w * .24, y - h - roof * .47, x + w / 2 + lean, y - h - roof - .3); g.quadraticCurveTo(x + w * .76, y - h - roof * .47, x + w + over, y - h + .5);
      g.quadraticCurveTo(x + w * .74, y - h - roof * .28, x + w / 2 + lean, y - h - roof + 1.6); g.quadraticCurveTo(x + w * .26, y - h - roof * .28, x - over, y - h + .5);
    });
    const door = x + w * (roll() > .5 ? .16 : .62);
    shape(g, v * .3, () => { g.roundRect(door, y - 3.6, 2.1, 3.8, [1, 1, 0, 0]); });
    for (const at of [.12, .4, .68]) if (Math.abs(x + w * at - door) > 2 && x + w * at + 2 < x + w) window_(g, x + w * at, y - h + 1.4, 1.9, 2.2, roll());
    return w;
  }
  function window_(g, x, y, w, h, mood) { box(g, x, y, w, h, .08); if (mood > .22) lamps.push([x, y, w, h, mood]); }
  function tower(g, x, roll, v, tall) {
    const w = 7 + roll() * 13, h = 14 + Math.pow(roll(), 1.4) * tall, y = HORIZON + 8 - h;
    if (roll() > .6) { box(g, x + w / 2, y - 7, .5, 8, v); lamps.push([x + w / 2 - .3, y - 7.6, 1, 1, 9]); }
    shape(g, fade(g, x, 0, x + w, 0, v * 1.35, v * .8), () => g.rect(x, y, w, h + 4));
    for (let wy = y + 2.5; wy < HORIZON + 3; wy += 2.9) for (let wx = x + 1.4; wx < x + w - 1.6; wx += 2.3) if (roll() > .55) lamps.push([wx, wy, 1.1, 1.3, .3 + roll() * .7]);
    if (roll() > .7) lamps.push([x + w * .3, y + 5, 1.5, 8 + roll() * 6, 5 + roll()]);
    return w;
  }
  const along = (roll, step, place, from = -REACH, to = REACH) => { for (let x = from + roll() * 8; x < to;) x += (place(x) || 0) + step(); };

  function paintOutside(g) {
    const roll = dice(look.place + kind), near = mix(.44, .17, sky.dark) * (sky.white ? 1.7 : 1), far = t => mix(near, sky.low, t);
    if (kind !== "water" || roll() > .4) ridge(g, roll, HORIZON + 1, kind === "city" || kind === "space" ? 8 : kind === "water" ? 9 : 32, far(.62), far(.86));
    if (kind !== "water") ridge(g, roll, HORIZON + 4, kind === "city" || kind === "space" ? 6 : 18, far(.36), far(.6));
    if (kind === "water") return paintWater(g, roll, near);
    if (kind === "woods") along(roll, () => 2 + roll() * 4, x => pine(g, x, HORIZON + 5, 17 + roll() * 15, far(.3)));
    if (kind === "city") along(roll, () => -2, x => tower(g, x, roll, far(.36), 34));
    const flat = kind === "town" || kind === "city", front = ridge(g, roll, HORIZON + 9, flat ? 1 : 6, near, near * .55);
    if (kind === "hills") along(roll, () => 14 + roll() * 34, x => roll() > .4 ? tree(g, x, front(x) + 1, 15 + roll() * 11, near * .8, roll) : pine(g, x, front(x) + 1, 15 + roll() * 10, near * .7));
    if (kind === "woods") along(roll, () => 9 + roll() * 17, x => roll() > .5 ? tree(g, x, front(x) + 2, 24 + roll() * 14, near * .75, roll) : pine(g, x, front(x) + 2, 27 + roll() * 18, near * .6));
    if (kind === "town") along(roll, () => roll() > .75 ? 6 + roll() * 12 : 1 + roll() * 2, x => roll() > .86 ? (tree(g, x + 5, HORIZON + 9, 17, near * .8, roll), 11) : house(g, x, HORIZON + 8.5, roll, near * .95));
    if (kind === "city") along(roll, () => 3 + roll() * 9, x => tower(g, x, roll, near * .55, 24));
    if (kind === "ruin") along(roll, () => 8 + roll() * 20, x => {
      const h = 9 + roll() * 17, y = front(x) + 1, stone = near * 1.25;
      const column = (at, high) => { shape(g, fade(g, at, 0, at + 4, 0, stone * 1.2, stone * .6), () => { g.moveTo(at, y); g.lineTo(at + .4, y - high); g.lineTo(at + 2, y - high - roll() * 2); g.lineTo(at + 3.6, y - high + roll()); g.lineTo(at + 4, y); }); };
      column(x, h);
      if (roll() < .6) return;
      column(x + 13, h);
      shape(g, stone * .8, () => { g.moveTo(x - 1, y - h - 4); g.lineTo(x + 18, y - h - 4); g.lineTo(x + 18, y - h); g.lineTo(x + 13, y - h); g.quadraticCurveTo(x + 8.5, y - h - 6, x + 4, y - h); g.lineTo(x - 1, y - h); });
      return 14;
    });
    if (kind === "sand") for (let i = 0; i < 9; i++) {
      const x = -REACH + i * 55 + roll() * 30, y = HORIZON + 5 + roll() * 9, s = 30 + roll() * 34;
      shape(g, fade(g, x - s, 0, x + s, 0, near * 1.5, near * .75), () => { g.moveTo(x - s, y + 9); g.quadraticCurveTo(x - s * .3, y - 9, x, y - 10); g.quadraticCurveTo(x + s * .12, y, x + s, y + 9); });
      shape(g, near * .5, () => { g.moveTo(x, y - 10); g.quadraticCurveTo(x + s * .12, y, x + s, y + 9); g.lineTo(x - s * .1, y + 9); g.quadraticCurveTo(x + s * .1, y - 1, x, y - 10); });
    }
    if (kind === "space") along(roll, () => 16 + roll() * 30, x => {
      const r = 6 + roll() * 9, y = HORIZON + 8;
      shape(g, fade(g, x - r, 0, x + r, 0, near * 1.9, near * .7), () => g.ellipse(x, y, r, r * .8, 0, Math.PI, 0));
      for (let i = -2; i <= 2; i++) lamps.push([x + i * r * .3 - .4, y - r * .3, 1, 1, 9]);
      return r * 2;
    });
    if (["hills", "woods", "ruin", "sand"].includes(kind) && sky.dark > .6) { const x = 16 + roll() * 12; lamps.push([x, front(x) + 4, 0, 0, "fire"]); }
  }

  function paintWater(g, roll, near) {
    const y = HORIZON;
    shape(g, fade(g, 0, y, 0, 100, sky.low * .82, mix(.3, .08, sky.dark)), () => g.rect(-REACH, y, REACH * 2, 40));
    const boat = (x, by, s) => {
      shape(g, near * .5, () => { g.moveTo(x - 5 * s, by - 1.4 * s); g.quadraticCurveTo(x, by + 2.4 * s, x + 6 * s, by - 2 * s); g.quadraticCurveTo(x, by - .4 * s, x - 5 * s, by - 1.4 * s); });
      box(g, x - .2 * s, by - 13 * s, .45 * s, 13 * s, near * .4);
      shape(g, mix(.85, .4, sky.dark), () => { g.moveTo(x + .6 * s, by - 12.5 * s); g.quadraticCurveTo(x + 6 * s, by - 6 * s, x + 5 * s, by - 2.6 * s); g.lineTo(x + .6 * s, by - 2 * s); });
      shape(g, mix(.65, .3, sky.dark), () => { g.moveTo(x - .6 * s, by - 11 * s); g.quadraticCurveTo(x - 4 * s, by - 5 * s, x - 3.8 * s, by - 2.6 * s); g.lineTo(x - .6 * s, by - 2 * s); });
    };
    boat(-6 + roll() * 60, y + 6 + roll() * 4, .7 + roll() * .4); boat(60 + roll() * 60, y + 4, .6); boat(-120 + roll() * 50, y + 5, .7);
    if (HARBOR.test(look.type + look.place)) {
      const shore = edge => shape(g, fade(g, 0, y + 4, 0, 100, near * .9, near * .4), () => { g.moveTo(edge * REACH, 101); g.lineTo(edge * REACH, y + 5); g.lineTo(edge * 34, y + 6); g.quadraticCurveTo(edge * 20, y + 15, edge * 26, 101); });
      shore(-1); along(roll, () => .6 + roll() * 2, x => house(g, x, y + 7, roll, near), -REACH, -44);
      shore(1.9); along(roll, () => .6 + roll() * 2, x => house(g, x, y + 7, roll, near), 78, REACH);
      for (let i = 0; i < 4; i++) { const x = -27 + i * 5.5; box(g, x, y + 7 + i * 1.6, .9, 9, near * .35); }
      shape(g, near * .5, () => { g.moveTo(-38, y + 7); g.lineTo(-30, y + 6.4); g.lineTo(-7, y + 12.6); g.lineTo(-9, y + 14.4); });
      box(g, -9.6, y - 1, .7, 14, near * .3); lamps.push([-10, y - 2.4, 1.6, 2, 1]);
    } else shape(g, fade(g, 0, y + 17, 0, 100, near, near * .45), () => { g.moveTo(-REACH, 101); for (let x = -REACH; x < REACH; x += 4) g.lineTo(x, y + 24 + Math.sin(x / 26) * 2 + Math.sin(x / 9) * .5); g.lineTo(REACH, 101); });
  }

  function paintInside(g) {
    const roll = dice(look.place + "in"), modern = MODERN.test(look.setting), holy = /temple|chapel|church|shrine|sanctum/i.test(look.type + look.place), wall = mix(.42, .31, sky.dark), floor = 82, half = wide / 2;
    box(g, -REACH, 0, REACH * 2, 101, fade(g, 0, 0, 0, floor, wall * .7, wall * 1.15));
    if (!modern) for (let x = -REACH; x < REACH; x += holy ? 14 : 5.5) box(g, x, 0, .35, floor, wall * .62);
    shape(g, fade(g, 0, floor, 0, 100, wall * .95, wall * .4), () => g.rect(-REACH, floor, REACH * 2, 20));
    for (let x = -REACH; x < REACH; x += 11) shape(g, wall * .45, () => { g.moveTo(x, floor); g.lineTo(x + .3, floor); g.lineTo(x * 1.7 + .6, 101); g.lineTo(x * 1.7, 101); });
    box(g, -REACH, floor - 1.6, REACH * 2, 1.6, wall * .5); box(g, -REACH, 0, REACH * 2, 5, wall * .42); box(g, -REACH, 5, REACH * 2, .7, wall * 1.3);
    const w = holy ? 22 : 34, h = holy ? 50 : 36, x = -w / 2 - 6, y = 16;
    pane = () => { if (holy) { g.moveTo(x, y + h); g.lineTo(x, y + 14); g.quadraticCurveTo(x, y + 2, x + w / 2, y - 4); g.quadraticCurveTo(x + w, y + 2, x + w, y + 14); g.lineTo(x + w, y + h); } else g.roundRect(x, y, w, h, [5, 5, 0, 0]); };
    g.save(); g.lineWidth = 3; g.strokeStyle = tone(wall * .4); g.beginPath(); pane(); g.stroke(); g.globalCompositeOperation = "destination-out"; g.beginPath(); pane(); g.fill(); g.restore();
    box(g, x + w / 2 - .5, y - 3, 1, h + 3, wall * .4); for (const at of holy ? [.3, .5, .7] : [.5]) box(g, x, y + h * at, w, .9, wall * .4);
    box(g, x - 4, y + h, w + 8, 2.2, wall * 1.6);
    if (!holy) for (const side of [-1, 1]) for (let i = 0; i < 5; i++) {
      const cx = side < 0 ? x - 6 + i * 1.9 : x + w - 3.6 + i * 1.9, sway = side * (i - (side < 0 ? 4 : 0)) * .5;
      shape(g, wall * (i % 2 ? .75 : 1.25), () => { g.moveTo(cx, y - 5); g.lineTo(cx + 2, y - 5); g.quadraticCurveTo(cx + 1 + sway, y + h * .6, cx + 2 + sway, y + h + 5); g.lineTo(cx + sway, y + h + 5); g.quadraticCurveTo(cx - 1 + sway, y + h * .6, cx, y - 5); });
    }
    if (!holy) { box(g, x - 9, y - 6, w + 18, 1, wall * .35); }
    const jar = [x + 7, y + h]; if (!modern && !holy) { shape(g, wall * .5, () => g.ellipse(jar[0], jar[1] - 2.4, 2.2, 2.6, 0, 0, 7)); for (const lean of [-2.4, 0, 2.2]) round(g, jar[0] + lean, jar[1] - 7 + Math.abs(lean) * .4, 1.6, 1.9, wall * .8); }
    if (!holy) for (const at of [-half * .82, half * .98 + 14]) shelf(g, at - 13, floor, wall, roll);
    if (modern) { const at = x + w + 10; box(g, at, floor - 14, 30, 14, wall * .5); for (let i = 0; i < 2; i++) { box(g, at + 2 + i * 14, floor - 27, 12, 10, .06); for (let n = 0; n < 4; n++) lamps.push([at + 3.4 + i * 14, floor - 25 + n * 2.1, 3 + roll() * 6, .8, 5 + roll()]); } }
    else if (holy) for (const at of [x + w + 12, x + w + 20, x - 20]) { box(g, at - .6, floor - 16, 1.2, 16, wall * .5); box(g, at - .9, floor - 20, 1.8, 4, .75); lamps.push([at, floor - 20.4, 0, 0, "candle"]); }
    else {
      const at = x + w + 11;
      shape(g, fade(g, at, 0, at + 28, 0, wall * 1.5, wall), () => { g.moveTo(at, floor); g.lineTo(at, floor - 27); g.lineTo(at + 5, floor - 34); g.lineTo(at + 5, 5); g.lineTo(at + 23, 5); g.lineTo(at + 23, floor - 34); g.lineTo(at + 28, floor - 27); g.lineTo(at + 28, floor); });
      for (let i = 0; i < 26; i++) { const by = 7 + roll() * 72, bx = at + 6 + roll() * 13; if (by < floor - 36 || by > floor - 26 && (roll() > .5)) box(g, by < floor - 36 ? bx : at + (roll() > .5 ? .8 : 23.5), by, 3.6, 1.8, wall * (.8 + roll() * .5)); }
      box(g, at - 2, floor - 29, 32, 2.4, wall * .5);
      shape(g, .03, () => { g.moveTo(at + 5, floor); g.lineTo(at + 5, floor - 13); g.quadraticCurveTo(at + 14, floor - 23, at + 23, floor - 13); g.lineTo(at + 23, floor); });
      box(g, at + 8.5, floor - 2.4, 11, 1.7, wall * .7); lamps.push([at + 14, floor - 2, 0, 0, "fire"]);
    }
    const hang = x - 12; box(g, hang - .2, 5, .4, 13, wall * .3); shape(g, wall * .4, () => { g.moveTo(hang - 3.4, 21); g.lineTo(hang + 3.4, 21); g.lineTo(hang + 1, 17.4); g.lineTo(hang - 1, 17.4); }); lamps.push([hang - 1.4, 21, 2.8, 1.5, 1]);
  }
  function shelf(g, x, floor, wall, roll) {
    box(g, x, floor - 50, 26, 50, wall * .38);
    for (let row = 0; row < 4; row++) {
      const y = floor - 38.5 + row * 12;
      box(g, x, y, 26, 1.2, wall * .95);
      for (let bx = x + 1.6; bx < x + 23;) { const w = 1.1 + roll() * 1.5, h = 6 + roll() * 3.6; if (roll() > .13) { box(g, bx, y - h, w, h, wall * (.7 + roll() * 1.5)); box(g, bx, y - h + 1.2, w, .5, wall * .5); } bx += w + .35 + (roll() > .85 ? 2 : 0); }
    }
    for (const side of [x - .8, x + 25.4]) box(g, side, floor - 51, 1.4, 51, wall * .8);
    box(g, x - 1.6, floor - 52, 29.2, 1.7, wall);
  }
  function paintBelow(g) {
    const roll = dice(look.place + "below");
    box(g, -REACH, 0, REACH * 2, 101, .2); glow(g, 6, 58, 75, .5);
    for (const [base, rise, v] of [[36, 16, .3], [22, 14, .15]]) {
      const waves = [roll() * 7, roll() * 7, roll() * 7], top = x => base * (.45 + Math.min(1.6, Math.pow(Math.abs(x) / 70, 2))) + rise * (.4 * Math.sin(x / 17 + waves[0]) + .25 * Math.sin(x / 6 + waves[1]) + .1 * Math.sin(x / 2.3 + waves[2]));
      shape(g, v, () => { g.moveTo(-REACH, 0); for (let x = -REACH; x <= REACH; x += 1) g.lineTo(x, top(x)); g.lineTo(REACH, 0); });
      along(roll, () => 5 + roll() * 13, x => { const h = 5 + roll() * 15, w = 1.5 + roll() * 2, y = top(x) - 2; shape(g, v, () => { g.moveTo(x - w, y); g.quadraticCurveTo(x - .3, y + h * .4, x, y + h); g.quadraticCurveTo(x + .3, y + h * .4, x + w, y); }); });
    }
    for (const [base, v] of [[80, .32], [90, .14]]) {
      const top = ridge(g, roll, base, 9, v, v * .5);
      along(roll, () => 9 + roll() * 24, x => { const h = 5 + roll() * 12, w = 2 + roll() * 2; shape(g, v * .9, () => { g.moveTo(x - w, top(x) + 2); g.quadraticCurveTo(x - .4, top(x) - h * .4, x, top(x) - h); g.quadraticCurveTo(x + .4, top(x) - h * .4, x + w, top(x) + 2); }); });
    }
    box(g, 5.4, 64, 1.2, 18, .05); lamps.push([6, 64, 0, 0, "fire"]);
  }

  function paint() {
    if (!W) return;
    const g = land;
    kind = kindOf(); readSky(); lamps = []; smoke = []; pane = null;
    g.setTransform(1, 0, 0, 1, 0, 0); g.clearRect(0, 0, W, H); g.setTransform(unit, 0, 0, unit, W / 2, 0);
    if (kind === "inside") paintInside(g); else if (kind === "below") paintBelow(g); else paintOutside(g);
  }

  function drawSky(g, t) {
    const roll = dice("sky" + look.day), space = kind === "space", dark = space ? 1 : sky.dark, top = space ? .03 : sky.top, low = space ? .16 : sky.low;
    box(g, -REACH, 0, REACH * 2, 101, fade(g, 0, 0, 0, HORIZON + 4, top, low));
    if (dark > .35) for (let i = 0; i < 190; i++) {
      const x = (roll() - .5) * REACH * 1.5, y = Math.pow(roll(), 1.4) * HORIZON, big = roll(), phase = roll() * 40;
      const v = (dark - .35) * 1.6 * (1 - (space ? 0 : sky.cloud)) * (.45 + big * .55) * (.75 + .25 * Math.sin(t * (.5 + big) + phase));
      if (big > .95) { box(g, x - 1.1, y - .12, 2.4, .3, 1, v); box(g, x - .05, y - 1.1, .3, 2.4, 1, v); } else round(g, x, y, .22 + big * .25, .22 + big * .25, 1, v);
    }
    if (space) {
      const x = wide * .2, y = 30, r = 19, light = g.createRadialGradient(x - 9, y - 8, 2, x, y, r * 1.1);
      light.addColorStop(0, tone(.95)); light.addColorStop(.6, tone(.5)); light.addColorStop(1, tone(.06));
      const ring = (a, b) => { g.strokeStyle = tone(.75); g.lineWidth = 1.6; g.beginPath(); g.ellipse(x, y, r * 1.75, r * .34, -.25, a, b); g.stroke(); };
      ring(Math.PI, 0); shape(g, light, () => g.arc(x, y, r, 0, 7)); ring(0, Math.PI);
    } else {
      const x = (sky.across - .5) * wide * .8, y = HORIZON - Math.sin(Math.PI * sky.across) * 52 + 3, clear = 1 - sky.cloud * .75;
      glow(g, x, y, sky.day ? 46 : 26, (sky.day ? .75 : .4) * clear);
      if (sky.day) round(g, x, y, 6, 6, 1, .25 + clear * .75);
      else {
        const age = ((look.day + 6) % 28) / 28, side = age < .5 ? 1 : -1, bulge = Math.cos(age * 2 * Math.PI) * side;
        shape(g, .97, () => { g.arc(x, y, 5.4, -Math.PI / 2, Math.PI / 2, side < 0); g.ellipse(x, y, Math.abs(bulge) * 5.4, 5.4, 0, Math.PI / 2, -Math.PI / 2, bulge > 0); }, clear);
      }
      const count = Math.round(3 + sky.cloud * 13), span = wide + 90;
      for (let i = 0; i < count; i++) {
        const s = 5 + roll() * 9, cy = 6 + roll() * 38, cx = ((roll() * span + t * (.25 + sky.wind * 2.4) * (.5 + roll())) % span) - span / 2, puffs = Array.from({ length: 6 }, (_, n) => [cx + (n - 2.5) * s * .55, cy - roll() * s * .35, s * (.36 + roll() * .3) * (1 - Math.abs(n - 2.5) * .16)]);
        const lit = clamp(mix(sky.low * 1.08, sky.low * 1.5, sky.dark)), v = mix(lit, sky.top, .22 + sky.cloud * .25);
        for (const [px, py, r] of puffs) round(g, px, py + r * .22, r * 1.15, r * .72, v * .84, .8);
        for (const [px, py, r] of puffs) round(g, px - r * .1, py - r * .12, r * .85, r * .5, lit, .75);
      }
    }
  }
  function falling(g, t) {
    if (!sky.rain && !sky.snow) return;
    for (let i = 0; i < wide * (sky.rain ? 1.1 : .9); i++) {
      const share = Math.abs(Math.sin(i * 127.1) * 43758.5) % 1, y = (share * 977 + t * (sky.rain ? 95 + share * 50 : 5 + share * 7)) % 104, drift = sky.rain ? sky.wind * y * .35 : t * sky.wind * 14 + Math.sin(t * .8 + i) * 2.4;
      const x = ((i * 53.7 + share * 91 + drift) % wide + wide) % wide - wide / 2, size = .28 + share * .42;
      if (sky.rain) shape(g, 1, () => { g.moveTo(x, y); g.lineTo(x + .3, y); g.lineTo(x + .3 + sky.wind * 1.8, y + 5); g.lineTo(x + sky.wind * 1.8, y + 5); }, .45);
      else round(g, x, y, size, size, 1, .9);
    }
  }
  function fire(g, x, y, t, size) {
    glow(g, x, y - 3 * size, 34 * size * (1 + Math.sin(t * 7) * .04 + Math.sin(t * 11.3) * .03), .62);
    for (const [scale, v] of [[1, .7], [.62, 1]]) for (let i = -1; i <= 1; i++) {
      const h = (9 - Math.abs(i) * 3) * scale * size * (.85 + .2 * Math.sin(t * 8 + i * 2)), w = 2.6 * scale * size, fx = x + i * 2.4 * size, lean = Math.sin(t * 5 + i) * size;
      shape(g, v, () => { g.moveTo(fx - w, y); g.quadraticCurveTo(fx - w, y - h * .5, fx + lean, y - h); g.quadraticCurveTo(fx + w, y - h * .5, fx + w, y); });
    }
    for (let i = 0; i < 4; i++) { const age = (t * .5 + i / 4) % 1; round(g, x + Math.sin(i * 9 + t * 2) * 3 * size, y - 7 * size - age * 16 * size, .35, .35, 1, 1 - age); }
  }

  function draw(now) {
    const g = plate, t = still.matches || paused ? 4 : now / 1000, on = kind === "inside" || kind === "below" || kind === "space" ? 1 : clamp(sky.dark * 1.7 - .15);
    g.setTransform(unit, 0, 0, unit, W / 2, 0);
    if (kind !== "below") drawSky(g, t);
    if (pane) falling(g, t);
    g.setTransform(1, 0, 0, 1, 0, 0); g.drawImage(land.canvas, 0, 0); g.setTransform(unit, 0, 0, unit, W / 2, 0);
    if (kind === "water") for (let i = 0; i < 80; i++) {
      const share = Math.abs(Math.sin(i * 91.7) * 43758.5) % 1, depth = Math.pow((i % 20) / 20, 1.5) * 24, x = i % 3 ? (sky.across - .5) * wide * .8 + (share - .5) * (12 + depth * 1.8) : (share - .5) * wide;
      const v = Math.sin(t * 1.2 + i * 2.1); if (v > -.2 && (x > -20 || !HARBOR.test(look.type + look.place)) && (x < 64 || !HARBOR.test(look.type + look.place))) round(g, x, HORIZON + 1.5 + depth, 1 + depth * .12, .2 + depth * .012, clamp(sky.low * 1.35 + .1), .4 + v * .5);
    }
    for (const [x, y, phase] of smoke) for (let i = 0; i < 7; i++) { const age = (t * .22 + phase + i / 7) % 1; round(g, x + Math.sin(age * 5 + phase) * 1.1 + age * (2 + sky.wind * 16), y - age * 15, .6 + age * 2.4, .5 + age * 1.9, mix(sky.low, .8, .35), .42 * (1 - age)); }
    for (const [x, y, w, h, mood] of lamps) {
      if (mood === "fire") { fire(g, x, y, t, kind === "inside" ? 1.05 : .75); continue; }
      if (mood === "candle") { fire(g, x, y + .4, t, .28); continue; }
      const power = mood >= 9 ? (t % 2.4 < 1.5 ? 1 : .2) : mood >= 5 ? (Math.sin(t * 2.3 + mood * 50) > -.94 ? .9 : .4) : mood < .25 + on ? on : 0;
      if (power < .06) continue;
      if (kind !== "city" || mood >= 5) glow(g, x + w / 2, y + h / 2, 4 + Math.max(w, h) * 2.6 + (mood === 1 ? 16 : 0), power * (mood === 1 ? .6 : .3));
      box(g, x, y, w, h, 1, power);
    }
    if (sky.fog && kind !== "below" && kind !== "inside") for (let i = 0; i < 5; i++) { const y = HORIZON - 10 + i * 6, f = g.createLinearGradient(0, y - 8, 0, y + 8), a = .34 + .12 * Math.sin(t * .2 + i * 2); f.addColorStop(0, tone(sky.low, 0)); f.addColorStop(.5, tone(sky.low * .95, a)); f.addColorStop(1, tone(sky.low, 0)); g.fillStyle = f; g.fillRect(-REACH, y - 8, REACH * 2, 16); }
    if (!pane && kind !== "below" && kind !== "space") falling(g, t);
    print();
  }

  const order = n => {
    if (n === 1) return [[0]];
    const size = n / 2, small = order(size);
    return Array.from({ length: n }, (_, y) => Array.from({ length: n }, (_, x) => small[y % size][x % size] * 4 + [[0, 2], [3, 1]][+(y >= size)][+(x >= size)]));
  };
  const DOTS = order(8).map(row => row.map(n => (n + .5) / 64));
  function print() {
    const image = plate.getImageData(0, 0, W, H), data = image.data, steps = inks.length - 1;
    for (let i = 0, p = 0; i < data.length; i += 4, p++) {
      const v = data[i] / 255 * steps, low = Math.floor(v), ink = inks[Math.min(steps, low + (v - low > DOTS[Math.floor(p / W) & 7][p % W & 7] ? 1 : 0))];
      data[i] = ink[0]; data[i + 1] = ink[1]; data[i + 2] = ink[2];
    }
    out.putImageData(image, 0, 0);
  }

  function tick() {
    clearTimeout(timer);
    if (document.hidden || !W || !inks.length) return;
    const now = performance.now();
    if (moving) {
      const t = still.matches ? 1 : clamp((now - moveStart) / 1800);
      shown = from + ((look.hour - from + 24) % 24) * (1 - Math.pow(1 - t, 3));
      if (t === 1) { shown = look.hour; moving = false; }
      paint();
    }
    draw(now);
    if (moving || !(still.matches || paused)) timer = setTimeout(tick, (moving ? 60 : 100) * (document.hasFocus() ? 1 : 3));
  }
  function measure() {
    const room = canvas.parentElement;
    W = room.clientWidth; H = room.clientHeight; unit = H / 100; wide = W / unit || 1;
    for (const c of [canvas, plate.canvas, land.canvas]) { c.width = W; c.height = H; }
    if (!W) return;
    paint(); tick();
  }
  const watcher = new ResizeObserver(measure);
  document.addEventListener("visibilitychange", tick);

  return {
    hang(room) { room.prepend(canvas); watcher.disconnect(); watcher.observe(room); },
    set(next) {
      const before = look; look = { ...look, ...next };
      if (look.hour !== before.hour || look.day !== before.day) { from = shown % 24; moveStart = performance.now(); moving = true; }
      paint(); tick();
    },
    ink(colors) { inks = colors.map(hex => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16))); tick(); },
    pause(on) { paused = on; tick(); },
  };
})();
