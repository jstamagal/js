import { clamp, mixc, Paint, rnd, SCENES } from './world.js';
// fog.ans: hills one behind the other, each a little paler, and a hut with a light on
SCENES.fog = {
  // inks: 0-2 the sky, 8-13 16-21 24-29 32-37 40-45 five ridges from the crest down into the mist, 48 near pines, 49 pines behind, 50 the hut, 51 its roof, 52 the window, 53-55 smoke, 56 pale sun, 57 birds
  glow: { 52: 1.4 },
  // a pine: a tip, then tiers that each start narrow and end a little wider than the last
  pine(P, x, base, h, ink) {
    const rows = [0, 0, 1];
    for (let t = 0; rows.length < h; t++) {
      for (let w = Math.floor(t * .5); w <= Math.floor(t * .75) + 2; w++) rows.push(w);
    }
    for (let j = 0; j < h; j++) {
      const w = rows[j], end = rows[j + 1] < w;
      for (let i = -w; i <= w; i++) if (!(end && Math.abs(i) === w && (j + x + i) % 2)) P.dot(x + i, base - h + j, ink);
    }
  },
  draw(S, { wide, cols, rows, left, right, floor }) {
    const P = new Paint(S),
      H = rows * 2,
      k = wide ? clamp((H - right.y) / 24.5, .5, 1.5) : .8,
      mid = cols * .5;
    const at = (x, s) => {
      const i = Math.floor(x),
        f = x - i,
        a = rnd(i * 7919 + s)(),
        b = rnd((i + 1) * 7919 + s)(),
        u = f * f * (3 - 2 * f);
      return a + (b - a) * u;
    };
    const hill = (x, s, z, top, amp, dip) => {
      const u = (x - mid) / cols;
      return H * top -
        ((at(x / (15 * z), s) * .62 + at(x / (5.5 * z), s + 31) * .26 + at(x / 2.2, s + 77) * .12 - .5) * amp * k) +
        dip * k * Math.exp(-u * u * 14);
    };
    for (let y = 0; y < rows; y++) {
      for (let x = 0; x < cols; x++) {
        const d = Math.hypot(x - cols * .7, (y * 2 - H * .12) * 1.2) / H;
        P.tone(x, y, [0, 1, 2], 2.1 - y * 2 / H * 2.4 - d * .9 + Math.sin(x * .13 + y * .7) * .1);
      }
    }
    const sx = Math.round(cols * (wide ? .93 : .72)), sy = wide ? Math.round(H * .1) : 4, R = Math.round(4 * k);
    for (let y = -R; y <= R; y++) {
      for (let x = -R; x <= R; x++) if (x * x + y * y <= (R + .3) ** 2) P.dot(sx + x, sy + y, 56);
    }
    const layers = wide
      ? [[.46, 20, 2.1, 2, 15], [.56, 20, 1.5, 6, 14], [.66, 18, 1.1, 9, 13], [.765, 15, .8, 11, 12], [
        .86,
        12,
        .6,
        14,
        11,
      ]]
      : [
        [4.5, 6, 1.2, 0, 9],
        [7, 6, .8, 0, 9],
        [9.5, 5, .6, 0, 8],
        ...(H > 40 ? [[H - 31, 8, .9, 0, 16], [H - 21, 7, .6, 0, 14]] : []),
      ].map(([t, ...q]) => [t / H, ...q]);
    layers.forEach(([top, amp, z, dip, deep], n) => {
      const c = [];
      for (let x = 0; x < cols; x++) c.push(Math.round(hill(x, n * 101 + 3, z, top, amp, dip)));
      const even = c.map((_, x) => {
        let q = 0, m = 0;
        for (let i = -3; i <= 3; i++) {
          const v = c[clamp(x + i, 0, cols - 1)];
          q += v;
          m++;
        }
        return q / m;
      });
      if (n > 1) {
        for (let x = 0; x < cols; x++) {
          if ((x * 7 + n) % 3 !== 1) {
            const q = rnd(x * 53 + n)();
            c[x] -= Math.round(q * (n - 1) * 1.5 * k);
          }
        }
      }
      for (let x = 0; x < cols; x++) {
        for (let y = Math.floor(c[x] / 2); y < rows; y++) {
          const d = (y * 2 - even[x]) / (deep * k) * 5;
          if (y * 2 < c[x]) {
            P.dot(x, y * 2 + 1, 8 + n * 8);
            continue;
          }
          P.tone(
            x,
            y,
            [0, 1, 2, 3, 4, 5].map((i) => 8 + n * 8 + i),
            Math.max(0, d) + Math.sin(x * .19 + y * .9 + n) * .16,
          );
        }
      }
    });
    if (wide) {
      // the hut, low on the left, and pines on both sides
      const hx = Math.round(left.w * .36), hy = Math.round(H - 13 * k);
      for (const [x, h, i] of [[1, 15, 49], [4.5, 19, 49], [17, 17, 49], [20, 13, 49]]) {
        this.pine(P, Math.round(x * k), Math.round(H - 9 * k), Math.round(h * k), i);
      }
      P.box(hx - Math.round(3 * k), hy, Math.round(9 * k), Math.round(5 * k), 50);
      for (let j = 0; j < Math.round(3.4 * k); j++) {
        P.box(hx - Math.round(4 * k) + j, hy - j, Math.round(11 * k) - j * 2, 1, 51);
      }
      P.box(hx + Math.round(3 * k), hy - Math.round(5 * k), Math.max(1, Math.round(k)), Math.round(4 * k), 51);
      P.box(hx + Math.round(.5 * k), hy + Math.round(1.6 * k), Math.round(2 * k), Math.round(1.6 * k), 52);
      for (let j = 0; j < 9 * k; j++) {
        const x = hx + Math.round(3 * k) + Math.sin(j * .55) * 1.5 + j * .45, y = hy - Math.round(6 * k) - j;
        P.glyph(Math.round(x), y >> 1, j < 3 ? '▒' : '░', 53 + j % 3);
      }
      for (const [x, h] of [[-1, 22]]) this.pine(P, Math.round(x * k), H, Math.round(h * k), 48);
      for (
        const [x, h, i] of [
          [3, 14, 49],
          [9.5, 11, 49],
          [17, 15, 49],
          [22, 10, 49],
          [0, 13, 48],
          [5.5, 17, 48],
          [12.5, 21, 48],
          [19, 12, 48],
          [25, 7, 48],
        ]
      ) this.pine(P, Math.round(cols - x * k), H - (i === 49 ? Math.round(5 * k) : 0), Math.round(h * k), i);
      for (let x = 0; x < cols; x++) {
        const u = Math.min(x, cols - x) / k, h = u < 21 ? (21 - u) * .2 + Math.sin(x * 1.3) * .5 : 0;
        for (let q = 0; q < h; q++) P.dot(x, H - 1 - q, 48);
      }
    } else {
      const b = floor, hx = cols - 15;
      for (const [x, h, i] of [[hx - 3, 9, 49], [hx + 9, 10, 49], [2, 10, 49], [7, 7, 49]]) this.pine(P, x, b, h, i);
      P.box(hx, b - 4, 7, 4, 50);
      for (let j = 0; j < 3; j++) P.box(hx - 1 + j, b - 4 - j, 9 - j * 2, 1, 51);
      P.box(hx + 4, b - 8, 1, 3, 51);
      P.box(hx + 2, b - 3, 2, 2, 52);
      for (let j = 0; j < 5; j++) {
        P.glyph(hx + 4 + Math.round(Math.sin(j * .9) + j * .4), (b - 9 - j) >> 1, j < 2 ? '▒' : '░', 53 + j % 3);
      }
      for (const [x, h] of [[-1, 12], [4, 9], [cols - 2, 11]]) this.pine(P, x, b + 1, h, 48);
      for (let x = 0; x < cols; x++) {
        const h = 1 + Math.sin(x * 1.3) * .5;
        for (let q = 0; q < h; q++) P.dot(x, b - q, 49);
      }
      if (H > 40) {
        for (
          const [x, h, i] of [
            [3, 15, 49],
            [12, 12, 49],
            [cols - 13, 13, 49],
            [cols - 4, 16, 49],
            [0, 12, 48],
            [8, 14, 48],
            [17, 9, 48],
            [cols - 9, 12, 48],
            [cols - 1, 14, 48],
            [cols - 18, 8, 48],
          ]
        ) this.pine(P, x, H, h, i);
      }
    }
    for (const [x, y] of wide ? [[.3, .2], [.325, .212], [.345, .19]] : [[.36, .03], [.42, .045], [.47, .022]]) {
      P.glyph(Math.round(cols * x), Math.round(rows * y), '-', 57);
    }
    P.done();
  },
  inks(R, t, wake) {
    const bg = R.COLOR_BACKGROUND,
      sky = R.COLOR_PANEL,
      fr = R.COLOR_SUMMARY_FRAME,
      ink = R.COLOR_USER,
      o = Array(58).fill(bg);
    o[0] = bg;
    o[1] = mixc(bg, sky, .45);
    o[2] = mixc(bg, sky, .9);
    // the mist goes up and down between the hills, a little out of step from one to the next
    [.13, .22, .33, .46, .62].forEach((k, n) => {
      const lift = .55 * Math.sin(t / (8.5 - 2 * wake) + n * 1.35) + .25 * Math.sin(t / 5.1 + n * 2.6);
      for (let i = 0; i < 6; i++) {
        const f = clamp(1 - (i + lift) / 5.2, 0, 1);
        o[8 + n * 8 + i] = mixc(bg, mixc(fr, ink, n * .045), k * f * (i ? 1 : .98));
      }
    });
    o[48] = mixc(mixc(bg, fr, .94), ink, .32);
    o[49] = mixc(mixc(bg, fr, .64), ink, .06);
    o[50] = mixc(mixc(bg, fr, .8), ink, .3);
    o[51] = mixc(mixc(bg, fr, .96), ink, .62);
    o[52] = R.COLOR_SUMMARY_MONEY.map((v) => Math.min(255, v * 1.62 + 22 + 6 * Math.sin(t * 1.7) * Math.sin(t * .61)));
    for (let i = 0; i < 3; i++) o[53 + i] = mixc(mixc(bg, fr, .3), sky, .5 + .4 * Math.sin(t * .9 - i * 2.09));
    o[56] = sky;
    o[57] = mixc(bg, ink, .55);
    return o;
  },
};
