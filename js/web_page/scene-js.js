import { clamp, lumi, mixc, SCENES } from './world.js';
// js.ans: two fat letters standing in the dark, one edge lit. Now and then the light walks along that edge.
function inside(poly, px, py) {
  let d = 1e9, nx = 0, ny = 0, c = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const [ax, ay] = poly[j], [bx, by] = poly[i];
    if (ay > py !== by > py && px < (bx - ax) * (py - ay) / (by - ay) + ax) c = !c;
    const ex = bx - ax,
      ey = by - ay,
      l = ex * ex + ey * ey,
      t = l ? clamp(((px - ax) * ex + (py - ay) * ey) / l, 0, 1) : 0,
      qx = px - ax - ex * t,
      qy = py - ay - ey * t,
      m = Math.hypot(qx, qy);
    if (m < d) {
      d = m;
      const L = Math.sqrt(l) || 1;
      nx = ey / L;
      ny = -ex / L;
    }
  }
  return { d: c ? d : -d, nx, ny };
}
SCENES.js = {
  // j stands behind the chats, s behind the changes. Under the glass they are soft, below it they are blocks
  letters: {
    j: [[[9, 0], [20, 0], [18, 9], [7, 9]], [
      [4, 14],
      [20, 14],
      [20, 51],
      [14, 60],
      [-2, 60],
      [2, 50],
      [7, 50],
      [9, 48],
      [9, 24],
      [4, 24],
    ]],
    s: [[
      [5, 0],
      [25, 0],
      [22, 9],
      [11, 9],
      [9, 11],
      [9, 14],
      [11, 16],
      [20, 16],
      [24, 20],
      [25, 22],
      [25, 38],
      [19, 45],
      [0, 45],
      [3, 35],
      [13, 35],
      [16, 32],
      [16, 28],
      [14, 26],
      [5, 26],
      [0, 20],
      [0, 5],
    ]],
  },
  glow: {
    1: 1.7,
    2: 1.9,
    3: 2.1,
    8: 2.4,
    9: 2.4,
    10: 2.4,
    ...Object.fromEntries(Array.from({ length: 16 }, (_, i) => [16 + i, 2.6])),
  },
  word: [
    '.......XXXXX...............',
    '......XXXXX................',
    '...........................',
    '....XXXXXXX....XXXXXXXXXXX.',
    '......XXXXX...XXXXXXXXXXX..',
    '......XXXXX...XXXX.........',
    '......XXXXX...XXXXXXXXXX...',
    '......XXXXX....XXXXXXXXXX..',
    '......XXXXX..........XXXX..',
    'XXX..XXXXXX..XXXXXXXXXXXX..',
    'XXXXXXXXXX..XXXXXXXXXXXX...',
  ],
  small(S, cols, rows, floor) {
    const w = this.word,
      W = w[0].length,
      x0 = rows > 30 ? cols - W - 3 : Math.round((cols - W) / 2) - 1,
      on = (x, y) => w[y - 1]?.[x - x0] === 'X';
    const ink = (x, y) =>
      on(x, y)
        ? (!on(x, y - 1) || !on(x - 1, y) && x > x0
          ? 16 + clamp(Math.floor((x - x0 + y * .6) / (W + 7) * 16), 0, 15)
          : 3 - Math.min(2, (y - 1) >> 2) - (on(x + 1, y) ? 0 : 1) | 0)
        : on(x - 1, y - 1)
        ? 6
        : 0;
    for (let y = 0; y < floor; y++) {
      for (let x = 0; x < cols; x++) S.pair(x, y, Math.max(0, ink(x, y * 2)), Math.max(0, ink(x, y * 2 + 1)));
    }
    if (rows > 30) {
      for (let y = rows - 16; y < rows; y++) {
        for (let x = 0; x < cols; x++) {
          const v = 3.1 - Math.hypot((x - cols * .5) / (cols * .27), (rows - 5 - y) / 3.6) + Math.sin(x * .4 + y) * .12;
          if (v > .12) S.tone(x, y, [0, 8, 9, 10], v);
        }
      }
    }
  },
  draw(S, { wide, band, cols, rows, left, right, floor }) {
    const H = rows * 2,
      parts = [],
      place = (l, x, y, kx, ky) =>
        this.letters[l].forEach((p) => parts.push(p.map(([a, b]) => [Math.round(a * kx + x), Math.round(b * ky + y)])));
    if (band) {
      const ky = (H - 9) / 60, kx = ky * 3.1, x = Math.round(cols * .5 - 24 * kx);
      place('j', x, 3, kx, ky);
      place('s', x + 24 * kx, 3 + 14 * ky, kx, ky);
    } else if (wide) {
      const w = cols - right.x - 2, ky = (H - 10) / 62;
      place('j', Math.max(1, left.w * .06), H - 4 - 60 * ky, left.w * .92 / 20, ky);
      place('s', right.x + 1, H - 4 - 45 * ky * 1.02, w / 25, ky * 1.02);
    } else this.small(S, cols, rows, floor);
    if (!wide) return;
    const hit = (x, y) => {
      let r = null;
      for (const p of parts) {
        const q = inside(p, x, y);
        if (q.d > 0 && (!r || q.d > r.d)) r = q;
      }
      return r;
    };
    const drop = 2, ys = parts.flat().map((p) => p[1]), lo = Math.min(...ys), hi = Math.max(...ys);
    // ink 0 the dark, 1 to 3 the face from shade to light, 5 the far side, 6 the cast shadow, 16 to 31 the lit edge in the order the light walks it
    const ink = (x, y) => {
      const q = hit(x + .5, y + .5);
      if (!q) return { k: hit(x + .5 - drop, y + .5 - drop) ? 6 : 0 };
      const lit = -(q.nx * .55 + q.ny * .84), e = q.d < 1;
      if (e && lit > .3) return { k: 16 + clamp(Math.floor((x + y * .6) / (cols + H * .6) * 16), 0, 15) };
      return e && lit < -.3 ? { k: 5 } : { face: 1 + Math.max(0, 1 - q.d / 6) * (lit > 0 ? .8 : -.55) };
    };
    // the face: lighter near the lit edge, and at the foot it goes back into the dark
    for (let y = 0; y < rows; y++) {
      for (let x = 0; x < cols; x++) {
        const a = ink(x, y * 2),
          b = ink(x, y * 2 + 1),
          foot = clamp((hi - y * 2 - 1) / ((hi - lo) * .2), 0, 1),
          v = clamp(.35 + 2.05 * foot + ((a.face || 1) - 1) * 1.1 + Math.sin(x * .17 + y * .45) * .2, 0, 3);
        if (a.face && b.face) S.tone(x, y, [0, 1, 2, 3], v);
        else {
          const s = Math.max(1, Math.round(v));
          S.pair(x, y, a.face ? s : a.k, b.face ? s : b.k);
        }
      }
    }
    if (wide) {
      for (let y = rows - 10; y < rows; y++) {
        for (let x = 0; x < cols; x++) {
          const i = y * cols + x;
          if (S.g[i] || S.f[i] || S.b[i]) continue;
          const v = 2.9 - Math.hypot((x - cols / 2) / (cols * .115), (H + 1 - y * 2) / 5.6) +
            Math.sin(x * .3 + y) * .12;
          if (v > .12) S.tone(x, y, [0, 8, 9, 10], v);
        }
      }
    }
  },
  inks(R, t, wake) {
    const bg = R.COLOR_BACKGROUND,
      fr = R.COLOR_SUMMARY_FRAME,
      hi = R.COLOR_SUMMARY_LABEL,
      o = Array(32).fill(bg),
      face = mixc(fr, hi, .2);
    [0, .11, .23, .35].forEach((k, i) => o[i] = mixc(bg, face, k));
    o[5] = mixc(bg, fr, .05);
    [.08, .17, .28].forEach((k, i) => o[8 + i] = mixc(bg, mixc(fr, hi, .25), k));
    o[6] = lumi(...bg) < .2 ? bg.map((v) => v * .4) : mixc(bg, fr, .3);
    const at = (t / (16 - 5 * wake) % 1) * 34 - 9;
    for (let i = 0; i < 16; i++) {
      const g = Math.exp(-((i - at) ** 2) / 5);
      o[16 + i] = mixc(mixc(bg, fr, .66), hi, g * .85);
    }
    return o;
  },
};
