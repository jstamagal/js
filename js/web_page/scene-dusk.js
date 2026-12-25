import { clamp, mixc, Paint, rnd, SCENES } from './world.js';
// dusk.ans: the sun going into the sea, a town on the far shore, palms close by
SCENES.dusk = {
  // inks: 0-7 sky from night to the horizon, 8-15 the sun, 16-23 light on the water, 24-31 windows, 32-35 stars, 36 far town, 37 near town, 38 palms, 39 their lit side, 40 cloud, 41 its lit edge, 42-45 the sea, 48 49 the sea near the sun
  glow: {
    ...Object.fromEntries([...Array(8)].map((_, i) => [8 + i, 1.15])),
    ...Object.fromEntries([...Array(8)].map((_, i) => [24 + i, 2.4])),
  },
  // the palms are set dot by dot, there is no other way at this size. o is where the last light catches a leaf
  crowns: [[
    '.........XX...............',
    '....XXX...XX.....XXXX.....',
    '..XXXXXXX..XX..XXXXXXXo...',
    '.XXX...XXXX.XXXXX....XXXo.',
    'XX..XXXXXXXXXXX..XXXX..XX.',
    'X.XXXXo..XXXXXXXXXXXXXX.XX',
    '.XXX...XXXXXXXXX....XXXo.X',
    'XX...XXXX.XXX.XXXX....XX..',
    'X...XXXo..XXX...XXX....XX.',
    '...XXX...XXXX....XXX....X.',
    '...XX....XX.X.....XXo.....',
    '..XX.....X..X......XX.....',
    '..X.........X.......X.....',
  ], [
    '...........X..................',
    '......XXXX..XX......XXXX......',
    '....XXXXXXXX.XX..XXXXXXXXo....',
    '..XXXX....XXX.XXXXXX...XXXXo..',
    '.XXX..XXXXXXXXXXXX..XXXX..XXX.',
    '.X..XXXXXXXoXXXXXXXXXXXXXX..XX',
    'X..XXX....XXXXXXXXX....XXXX..X',
    '..XXo..XXXXXX.XXXXXXX....XXo..',
    '.XX..XXXXX...XXXX.XXXXX...XX..',
    '.X..XXXo....XXXX.....XXXo..XX.',
    '...XXX.....XXX.X......XXX...X.',
    '..XXo.....XXX..X.......XXo....',
    '..XX......XX...X........XX....',
    '..X......XX.............XX....',
    '.........X...............X....',
  ], [
    '....XX....XX....',
    '.XXXXXX.XXXXXXo.',
    'XX..XXXXXXX..XXo',
    'X.XXXXXXXXXXX..X',
    '.XXo.XXXX.XXXX..',
    'XX..XX.X....XXo.',
    'X..XX..X.....XX.',
    '...X...X......X.',
  ]],
  // x is the foot of the trunk, y where the leaves meet. The trunk bends a little and is thicker at the foot
  palm(P, x, y, foot, which) {
    const c = this.crowns[which],
      w = c[0].length,
      mid = [12, 14, 7][which],
      at = [5, 6, 3][which],
      lean = [-3, 2, -2][which],
      n = foot - y;
    for (let i = 0; i <= n; i++) {
      const t = i / n, px = Math.round(x - lean * (1 - t) * (1 - t) * 1.0);
      P.dot(px, y + i, 38);
      if (t > .42) P.dot(px + 1, y + i, 38);
      if (i > 3 && i % 4 === 0) P.dot(px + (t > .42 ? 1 : 0), y + i, 39);
    }
    const cx = Math.round(x - lean);
    c.forEach((r, j) => {
      for (let i = 0; i < w; i++) if (r[i] !== '.') P.dot(cx - mid + i, y - at + j, r[i] === 'o' ? 39 : 38);
    });
  },
  town(P, x0, x1, base, seed, ink, lo, hi, lit, k, n) {
    const r = rnd(seed);
    let x = x0;
    while (x < x1) {
      const w = Math.max(2, Math.round((2 + r() * 3.4) * k)),
        h = Math.round((lo + (hi - lo) * Math.pow(r(), 1.8)) * k),
        t = base - h;
      P.box(x, t, w, h, ink);
      const top = r();
      if (top < .25) P.dot(x + (w >> 1), t - 1, ink);
      else if (top < .36) P.box(x + (w >> 1), t - 3, 1, 3, ink);
      if (lit) {
        for (let j = t + 1; j < base - 1; j += 2) {
          for (let i = x + (w > 3 ? 1 : 0); i < x + w - (w > 3 ? 1 : 0); i += 2) {
            if (r() < lit) P.dot(i, j, 24 + (n.v++ * 3) % 8);
          }
        }
      }
      x += w + (r() < .35 ? 1 : 0);
    }
  },
  draw(S, { wide, band, cols, rows, left, right, floor }) {
    const P = new Paint(S),
      H = rows * 2,
      k = wide ? clamp((H - right.y) / 24.5, .5, 1.5) : .8,
      R = wide ? Math.round(Math.min(8 * k, left.w * .42)) : 6,
      hz = wide ? Math.max(H - Math.round(16.5 * k), band ? 0 : Math.min(left.y + R + 2, H - 6)) & ~1 : floor - 1 & ~1,
      sx = wide ? Math.round(left.w * .5) : Math.round(cols * .68),
      sy = hz - Math.round(2 * k),
      r = rnd(11);
    for (let y = 0; y < hz / 2; y++) {
      for (let x = 0; x < cols; x++) {
        const d = Math.hypot((x - sx) * .6, (y * 2 - hz) * 1.1) / H,
          v = 7.3 - Math.pow((hz - y * 2) / hz, .6) * (wide ? 7.5 : 4.6) - Math.min(d, .55) * 1.25 +
            Math.sin(x * .11 + y * .6) * .12;
        P.tone(x, y, [0, 1, 2, 3, 4, 5, 6, 7], v);
      }
    }
    for (let i = 0; i < cols * rows / 70; i++) {
      const x = Math.floor(r() * cols), y = Math.floor(Math.pow(r(), 1.6) * hz * .24);
      if (P.at(x, y * 2) < 2 && !P.t.has(y * cols + x)) P.glyph(x, y, '·', 32 + (i & 3), P.at(x, y * 2));
    }
    // long thin clouds, lit from below, and the light breaks up as it runs
    const line = '▄▄▄▄▄▄▄▄▄ ▄▄▄ ▄▄  ▄▄ ▄   ▄';
    for (
      const [cx, cy, w, dir] of wide
        ? [[sx + R * 1.15, hz - 14 * k, 16, 1], [cols * .3, hz - 27 * k, 20, 1], [cols * .985, hz - 21 * k, 26, -1], [
          cols * .7,
          hz - 33 * k,
          16,
          1,
        ]]
        : [[2, hz - 8, 13, 1], [cols - 1, hz - 5, 12, -1]]
    ) {
      const W = Math.round(w * k);
      for (let i = 0; i < W; i++) {
        const on = line[Math.floor(i / W * line.length)] === '▄', px = cx + dir * i;
        if (on) P.dot(px, Math.round(cy), 41);
        if (i < W * .62 && i > W * .05) P.dot(px, Math.round(cy) - 1, 40);
        if (i < W * .36 && i > W * .16) P.dot(px, Math.round(cy) - 2, 40);
      }
    }
    // the sun: eight bands that roll
    for (let y = sy - R; y < hz; y++) {
      for (let x = sx - R; x <= sx + R; x++) {
        if ((x - sx) ** 2 + (y - sy) ** 2 <= (R + .4) ** 2) P.dot(x, y, 8 + ((y - sy + R) >> 0) % 8);
      }
    }
    const n = { v: 0 }, t0 = wide ? Math.round(sx + R * 1.9) : Math.round(cols * .2);
    if (wide) {
      this.town(P, t0, cols + 2, hz, 31, 36, 1, 5, 0, k, n);
      this.town(P, t0 + Math.round(3 * k), cols + 2, hz, 8, 37, 1, 4, .42, k, n);
    } else {
      this.town(P, t0, sx - R - 3, hz, 31, 36, 1, 4, 0, k, n);
      this.town(P, t0 + 3, sx - R - 5, hz, 8, 37, 1, 3, .5, k, n);
      this.town(P, sx + R + 3, cols + 2, hz, 5, 37, 1, 3, .4, k, n);
    }
    // the sea
    for (let y = hz >> 1; y < rows; y++) {
      for (let x = 0; x < cols; x++) {
        const v = 3.1 - (y * 2 - hz) / (H - hz) * 3.4 + Math.sin(x * .23 + y * 1.9) * .18;
        const w = 1.5 - Math.abs(x - sx) / (cols * .27) - (y * 2 - hz) / (H - hz) * .35 +
          Math.sin(x * .31 + y * 2.3) * .12;
        w > .1 ? P.tone(x, y, [43, 48, 49], w * 1.5) : P.tone(x, y, [45, 44, 43, 42], v);
      }
    }
    for (let y = hz; y < H; y++) {
      const t = (y - hz) / (H - hz), w = R * (1.02 - t * .3) + t * 2 * k;
      let x = sx - w + r() * 3;
      while (x < sx + w) {
        const m = 1 + Math.floor(r() * (4 - t * 1.5) * k + (1 - t) * 2), off = Math.abs(x + m / 2 - sx) / w;
        if (r() < 1.02 - off * .75 - t * .45) {
          for (let i = 0; i < m; i++) P.dot(x + i, y, 16 + Math.floor(y * 2.3 + r() * 2) % 8);
        }
        x += m + 1 + Math.floor(r() * (1 + t * 4));
      }
    }
    for (let i = 0; i < cols * .3; i++) {
      const x = t0 + r() * (cols - t0), y = hz + 1 + r() * r() * 9 * k, m = 1 + Math.floor(r() * 2.4);
      for (let q = 0; q < m; q++) P.dot(x + q, y, 46 + (i & 1));
    }
    if (wide) {
      const g = cols - right.x;
      this.palm(P, cols - Math.round(g * .17), Math.max(7, Math.round(right.y * .42)), H, 1);
      this.palm(P, right.x + Math.round(g * .42), Math.max(right.y + 4, H - Math.round(21 * k)), H, 0);
      for (let x = Math.floor(right.x + g * .12); x < cols; x++) {
        const h = 1 + (x - right.x - g * .12) * .11 + Math.sin(x * 1.7) * .6;
        for (let q = 0; q < h; q++) P.dot(x, H - 1 - q, 38);
      }
    } else {
      this.palm(P, 6, 5, hz + 9, 2);
      if (H > 40) {
        for (let x = 0; x < cols; x++) {
          const h = 3.4 + Math.sin(x * .5) * 1.2 + Math.sin(x * 1.7);
          for (let q = 0; q < h; q++) P.dot(x, H - 1 - q, 38);
        }
      }
    }
    P.done();
  },
  inks(R, t, wake) {
    const bg = R.COLOR_BACKGROUND,
      fr = R.COLOR_SUMMARY_FRAME,
      sun = R.COLOR_SUMMARY_MONEY,
      o = Array(50).fill(bg),
      rose = mixc(fr, sun, .5),
      wave = (p, s) => .5 + .5 * Math.sin(p * 6.2832 + s);
    [0, .09, .17, .26, .36].forEach((k, i) => o[i] = mixc(bg, fr, k));
    o[5] = mixc(mixc(bg, fr, .42), rose, .2);
    o[6] = mixc(mixc(bg, fr, .46), rose, .44);
    o[7] = mixc(mixc(bg, rose, .62), sun, .14);
    for (let i = 0; i < 8; i++) {
      const k = wave(i / 8 - t / 11, 0);
      o[8 + i] = mixc(mixc(rose, sun, .5), sun, .2 + .8 * k).map((v) => v * (.88 + .08 * k));
      const g = Math.pow(wave(i / 8 + t / (4.6 - 1.4 * wake), i * 2.4), 2);
      o[16 + i] = mixc(mixc(bg, fr, .26), mixc(rose, sun, .55), .06 + .62 * g);
      const on = ((t / (13 + i * 4.7) + i * .37) % 1) < .74 ? 1 : 0;
      o[24 + i] = on ? mixc(bg, sun, .62 + .12 * (i & 1)) : mixc(bg, fr, .12);
    }
    for (let i = 0; i < 4; i++) o[32 + i] = mixc(bg, R.COLOR_SUMMARY_TITLE, .25 + .5 * wave(t / (7 + i * 2), i * 1.7));
    o[36] = mixc(bg, fr, .24);
    o[37] = mixc(bg, fr, .08);
    o[38] = bg.map((v) => v * .55);
    o[39] = mixc(bg, rose, .26);
    o[40] = mixc(bg, fr, .34);
    o[41] = mixc(mixc(bg, fr, .4), rose, .5);
    [.2, .13, .07, .02].forEach((k, i) => o[42 + i] = mixc(bg, fr, k));
    const warm = mixc(rose, sun, -.35);
    warm[1] *= .8;
    o[48] = mixc(mixc(bg, fr, .17), warm, .11);
    o[49] = mixc(mixc(bg, fr, .2), warm, .25);
    o[46] = mixc(mixc(bg, fr, .24), rose, .12 + .3 * wave(t / 5, 0));
    o[47] = mixc(mixc(bg, fr, .24), rose, .12 + .3 * wave(t / 6.3, 2));
    return o;
  },
};
