// The panorama above the story: the campaign's hour, weather, season and kind of place.
// Its nearest hills are the page's own color, so the story sits under the land.
"use strict";

const Sky = (() => {
  const canvas = document.getElementById("sky"), ctx = canvas.getContext("2d");
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  // hour: [top, middle, horizon]
  const HOURS = [
    [0, "#060a1c", "#0d1533", "#1b2547"], [4.5, "#0b1230", "#1f2a55", "#4a4a74"],
    [6, "#2b3f74", "#8b7a9d", "#f0a878"], [8, "#4f86bd", "#93bdd8", "#f0dcb4"],
    [12, "#3f86c6", "#83b9de", "#cfe4ea"], [16, "#4c84b8", "#a3bccb", "#f1d6a2"],
    [18.5, "#35406f", "#a8627a", "#f79a5c"], [20, "#161d42", "#4b3a68", "#b0607a"],
    [22, "#080d22", "#111a3a", "#232d52"], [24, "#060a1c", "#0d1533", "#1b2547"],
  ];
  const SEASONS = [[/spring/i, [104, 150, 84], .16], [/summer/i, [128, 142, 62], .16], [/autumn/i, [168, 92, 48], .16]];
  const CITY = /city|cyber|metropol|urban|street|station|arcade|tower|skyscraper|district|office|plaza|megablock/i;
  const WOODS = /wood|forest|grove|jungle|orchard|thicket/i;
  const WATER = /sea|ocean|harbou?r|dock|quay|ship|boat|ferry|lake|island|beach|coast|marsh|river/i;

  const FIELD = 3200;  // the land is this wide whatever the window, so resizing only uncovers more
  let scene = { hour: 19.2, weather: "", season: "", place: "", kind: "", day: 1 };
  let shownHour = scene.hour, fromHour = scene.hour, moveStart = 0, moveFor = 0;
  let page = "#0b0c0f", lamp = "#e8b04e", danger = "#f07e72", fight = 0, fighting = false;
  let width = 0, height = 0, nap = 0, queued = false;

  const rgb = hex => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
  const mix = (a, b, t) => a.map((v, i) => v + (b[i] - v) * t);
  const css = (c, a = 1) => `rgba(${c.map(Math.round).join(",")},${a})`;
  const clamp = (v, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, v));
  const smooth = (lo, hi, v) => { const t = clamp((v - lo) / (hi - lo)); return t * t * (3 - 2 * t); };
  function randoms(text) {
    let a = 2166136261;
    for (const c of text) a = Math.imul(a ^ c.charCodeAt(0), 16777619);
    return () => {
      a = (a + 0x6D2B79F5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function colors(hour) {
    const i = Math.max(0, HOURS.findIndex((_, n) => HOURS[n + 1]?.[0] > hour));
    const [h0, ...a] = HOURS[i], [h1, ...b] = HOURS[i + 1] || HOURS[i];
    const t = h1 > h0 ? (hour - h0) / (h1 - h0) : 0;
    return a.map((c, n) => mix(rgb(c), rgb(b[n]), t));
  }

  function weatherOf(text) {
    const has = pattern => pattern.test(text);
    const rain = has(/rain|drizzle|storm|shower|downpour|sleet/i), snow = has(/snow|flurr|blizzard|sleet/i);
    const fog = has(/fog|mist|haze|smog|smoke/i);
    const cloud = rain || snow || has(/overcast|gr[ea]y/i) ? .85 : has(/cloud/i) ? .55 : fog ? .5 : .16;
    return { rain, snow, fog, cloud, wind: has(/wind|gust|gale|storm|blizzard/i) ? 1 : .25 };
  }

  function outline(random, kind, base, rise) {
    const points = [];
    if (kind === "city") {
      for (let x = -20; x < FIELD;) {
        const w = 16 + random() * 46, h = rise * (.25 + Math.pow(random(), 1.7) * 1.15);
        points.push([x, base - h], [x + w, base - h]);
        if (random() > .8) points.push([x + w / 2, base - h], [x + w / 2, base - h - 14], [x + w / 2 + 1, base - h]);
        x += w + (random() > .75 ? random() * 12 : 0);
      }
      return points;
    }
    const waves = [1, 2.3, 4.7, 9.1].map((f, i) => [f * (.8 + random() * .4), random() * 7, 1 / (1 + i * 1.5)]);
    const flat = kind === "water" ? .22 : 1;
    const land = x => base - rise * flat * (.5 + .34 * waves.reduce((s, [f, p, a]) => s + a * Math.sin(x / 1300 * f * 6 + p), 0));
    for (let x = 0; x <= FIELD; x += kind === "woods" ? 7 : 6) {
      points.push([x, land(x)]);
      if (kind === "woods") points.push([x + 3.5, land(x + 3.5) - 7 - random() * 13]);
    }
    return points;
  }

  function fill(points, color) {
    ctx.fillStyle = color;
    ctx.beginPath(); ctx.moveTo(-20, height);
    for (const [x, y] of points) ctx.lineTo(x, y);
    ctx.lineTo(width + 40, height); ctx.fill();
  }

  function draw(now) {
    const hour = shownHour % 24, w = weatherOf(scene.weather), random = randoms(scene.place + "|" + scene.kind);
    const night = 1 - smooth(5, 7, hour) + smooth(18.5, 20.5, hour), full = height > innerHeight * .9;
    // Above the story, the land ends just over the place name, at any size.
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize), room = height - 4.7 * rem;
    const u = full ? 1 : Math.min(rem / 16, room / 150), horizon = full ? height * .7 : room - 36 * u;
    const grey = mix([120, 128, 138], [26, 31, 44], clamp(night));
    const [top, middle, low] = colors(hour).map(c => {
      let shade = mix(c, grey, w.cloud * (w.cloud > .5 ? .72 : .1));
      return mix(shade, mix(rgb(danger), [20, 0, 4], .45), fight * .62);
    });
    const sky = ctx.createLinearGradient(0, 0, 0, horizon);
    sky.addColorStop(0, css(top)); sky.addColorStop(.55, css(middle)); sky.addColorStop(1, css(low));
    ctx.fillStyle = sky; ctx.fillRect(0, 0, width, height);

    const stars = randoms("stars");
    const starlight = clamp(night) * (1 - w.cloud);
    for (let i = 0; i < FIELD / 6 && starlight > .02; i++) {
      const x = stars() * FIELD, y = Math.pow(stars(), 1.4) * horizon, size = stars();
      ctx.fillStyle = `rgba(235,240,255,${starlight * (.2 + size * .75)})`;
      ctx.fillRect(x, y, size > .93 ? 2 : 1.2, size > .93 ? 2 : 1.2);
    }

    const day = hour >= 5.5 && hour <= 19.5, t = day ? (hour - 5.5) / 14 : ((hour + 24 - 19.5) % 24) / 10;
    const x = width * (.1 + .8 * t), y = horizon - Math.sin(Math.PI * t) * horizon * .74 + 6;
    const visible = 1 - w.cloud * .85, body = day ? [255, 226, 168] : [226, 232, 246];
    const glow = ctx.createRadialGradient(x, y, 0, x, y, day ? height * 1.1 : height * .4);
    glow.addColorStop(0, css(body, (day ? .5 : .22) * visible)); glow.addColorStop(1, css(body, 0));
    ctx.fillStyle = glow; ctx.fillRect(0, 0, width, height);
    ctx.fillStyle = css(body, visible); ctx.beginPath();
    if (day) ctx.arc(x, y, 15, 0, 7);
    else {        // the moon waxes and wanes with the campaign's days
      const age = ((scene.day + 6) % 28) / 28, waxing = age < .5, lit = Math.cos(age * 2 * Math.PI);
      const from = waxing ? -Math.PI / 2 : Math.PI / 2;
      ctx.arc(x, y, 11, from, from + Math.PI);
      ctx.ellipse(x, y, Math.abs(lit) * 11, 11, 0, from + Math.PI, from, lit > 0);
    }
    ctx.fill();

    const cloud = randoms("clouds" + scene.weather), drift = now / 1000 * (4 + w.wind * 16);
    const white = mix(mix(low, [255, 255, 255], .45), grey, w.cloud * .6);
    for (let i = 0; i < 5 + w.cloud * 16; i++) {
      const size = 60 + cloud() * 190, cx = (cloud() * (width + 500) + drift * (.4 + cloud())) % (width + 500) - 250;
      const cy = cloud() * horizon * .75;
      const puff = ctx.createRadialGradient(cx, cy, 0, cx, cy, size);
      puff.addColorStop(0, css(white, .1 + w.cloud * .16)); puff.addColorStop(1, css(white, 0));
      ctx.save(); ctx.translate(0, cy * .72); ctx.scale(1, .28); ctx.fillStyle = puff;
      ctx.fillRect(cx - size, cy - size, size * 2, size * 2); ctx.restore();
    }

    const ground = rgb(page), words = scene.kind + " " + scene.place;
    const kind = CITY.test(words) ? "city" : WOODS.test(words) ? "woods" : WATER.test(words) ? "water"
      : CITY.test(scene.setting || "") ? "city" : "hills";
    const light = ground[0] > 128, far = light ? .12 : .38, near = light ? .3 : .68;
    const [, tint, much] = SEASONS.find(([name]) => name.test(scene.season || "")) || [, low, 0];
    const cover = c => w.snow || /winter/i.test(scene.season || "") ? mix(c, mix([236, 241, 250], top, night * .8), .3) : mix(c, tint, much * (1 - night * .7));
    const tall = full ? 1.7 : 1;
    fill(outline(random, kind === "woods" ? "hills" : kind, horizon + 6 * u, 62 * tall * u), css(cover(mix(low, ground, far))));
    fill(outline(random, kind, horizon + 16 * u, 40 * tall * u), css(cover(mix(low, ground, near))));
    if (kind === "water") {
      const glints = randoms("glints");
      ctx.fillStyle = css(mix(low, ground, (far + near) / 2)); ctx.fillRect(0, horizon + 9 * u, width, 40 * u);
      for (let i = 0; i < 90; i++) {
        const near = (glints() + glints() + glints() - 1.5) * width * .3, gx = glints() > .4 ? x + near : glints() * width;
        ctx.fillStyle = css(mix(low, body, .5), (.12 + .3 * glints()) * (.65 + .35 * Math.sin(now / 700 + i)));
        ctx.fillRect(gx, horizon + (11 + glints() * 24) * u, 8 + glints() * 34, 1);
      }
    }
    if (kind === "city") {
      const lights = randoms("lights" + scene.place), glowing = clamp(night) * .8 + w.cloud * .2;
      for (let i = 0; i < FIELD / 9; i++) {
        const lx = lights() * FIELD, ly = horizon + (12 - lights() * 32 * tall) * u;
        ctx.fillStyle = css(lights() > .25 ? rgb(lamp) : rgb(danger), glowing * (.25 + lights() * .6));
        ctx.fillRect(lx, ly, 2, 2.5);
      }
    }
    if (w.fog) {
      const veil = ctx.createLinearGradient(0, horizon * .3, 0, height);
      veil.addColorStop(0, css(mix(low, grey, .5), 0)); veil.addColorStop(1, css(mix(low, grey, .4), .75));
      ctx.fillStyle = veil; ctx.fillRect(0, 0, width, height);
    }
    fill(outline(random, kind === "city" ? "hills" : kind, horizon + 34 * u, 26 * tall * u), css(ground));
    ctx.fillStyle = css(ground); ctx.fillRect(0, horizon + 36 * u, width, height);

    if (w.rain || w.snow) {
      const drops = randoms("drops"), count = width / (w.rain ? 5 : 8);
      ctx.strokeStyle = "rgba(200,215,235,.34)"; ctx.lineWidth = 1; ctx.beginPath();
      for (let i = 0; i < count; i++) {
        const speed = w.rain ? 420 + drops() * 240 : 26 + drops() * 34;
        const dy = (drops() * horizon + now / 1000 * speed) % (horizon + 24 * u);
        const dx = ((drops() * width * 1.2 + now / 1000 * speed * w.wind * .35 + (w.snow ? Math.sin(now / 900 + i) * 6 : 0)) % (width * 1.2)) - 20;
        if (w.rain) { ctx.moveTo(dx, dy); ctx.lineTo(dx + 3 * w.wind, dy + 11); }
        else { ctx.fillStyle = "rgba(240,245,255,.8)"; ctx.beginPath(); ctx.arc(dx, dy, 1 + (i % 3) * .5, 0, 7); ctx.fill(); }
      }
      if (w.rain) ctx.stroke();
    }
  }

  function frame(now) {
    queued = false;
    if (moveFor) {
      const t = clamp((now - moveStart) / moveFor);
      shownHour = fromHour + ((scene.hour - fromHour + 24) % 24) * (1 - Math.pow(1 - t, 3));
      if (t === 1) { shownHour = scene.hour; moveFor = 0; }
    }
    const target = fighting ? 1 : 0;
    fight = still.matches ? target : Math.abs(target - fight) < .01 ? target : fight + (target - fight) * .08;
    const busy = moveFor || fight !== target;
    draw(now);
    if (busy) return ask();
    if (still.matches) return;
    // Rain and snow need a steady 30 frames a second. Drifting clouds do not, and a
    // turn can sit unread for minutes, so the page mostly sleeps between them.
    const falling = /rain|drizzle|storm|shower|downpour|sleet|snow|flurr|blizzard/i.test(scene.weather);
    clearTimeout(nap);
    nap = setTimeout(ask, (falling ? 33 : 250) * (document.hasFocus() ? 1 : 3));
  }
  function ask() { if (!queued && !document.hidden) { queued = true; requestAnimationFrame(frame); } }

  function measure() {
    const box = canvas.getBoundingClientRect(), scale = devicePixelRatio;
    width = box.width; height = box.height;
    canvas.width = width * scale; canvas.height = height * scale;
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    if (width) draw(performance.now());   // now, or resizing flashes an empty sky
    ask();
  }
  new ResizeObserver(measure).observe(canvas);
  document.addEventListener("visibilitychange", ask);

  return {
    set(next) {
      const before = scene; scene = { ...scene, ...next };
      if (scene.hour !== before.hour || scene.day !== before.day) {
        fromHour = shownHour % 24; moveStart = performance.now(); moveFor = still.matches ? 0 : 1600;
        if (!moveFor) shownHour = scene.hour;
      }
      ask();
    },
    paint(colors) { page = colors.INPUT_BG; lamp = colors.PROMPT_COLOR; danger = colors.HIGHLIGHT_DANGER; ask(); },
    fight(on) { fighting = on; ask(); },
  };
})();
