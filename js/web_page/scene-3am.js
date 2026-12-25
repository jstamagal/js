import { clamp, mixc, Paint, rnd, SCENES } from './world.js';
// 3am.ans: a room with the light off. A screen, a modem, rain on the window
SCENES['3am'] = {
  // inks: 0-5 the wall as the screen lights it, 6 desk, 7 its front, 8 its edge, 9 the dark below, 10-13 the machine from lit to shade, 14 15 the tube, 16-19 what it says, 20 the cursor, 21 its lamp, 24-31 modem lights, 32-39 rain, 40-42 the night, 43-45 a street lamp, 46-49 windows across the road, 50 51 the window frame, 52-54 steam, 55 56 the cup
  glow: {
    6: 1.9,
    7: 1.6,
    8: 2,
    3: 1.3,
    4: 1.5,
    5: 1.6,
    14: 1.4,
    15: 1.4,
    16: 1.7,
    17: 1.7,
    18: 1.7,
    19: 1.7,
    20: 2,
    24: 2.6,
    25: 2.6,
    26: 2.6,
    27: 2.6,
    28: 2.6,
    29: 2.6,
    30: 2.6,
    31: 2.6,
    42: 1.6,
    43: 2.6,
    44: 2,
    45: 1.7,
    46: 2.4,
    47: 2.4,
    48: 2.4,
    49: 2.4,
  },
  draw(S, { wide, cols, rows, left, right, floor }) {
    const P = new Paint(S),
      H = rows * 2,
      k = wide ? clamp((H - left.y) / 30, .5, 1.6) : clamp(cols / 64, .7, 1.1),
      q = (v) => Math.round(v * k),
      D = wide ? H - q(9.5) & ~1 : floor & ~1,
      r = rnd(21);
    const mw = q(16),
      mh = q(12),
      mx = wide ? Math.max(1, Math.round((left.x + left.w) / 2 - mw / 2)) : cols - mw - 4,
      my = D - q(3) - mh,
      cx = mx + mw / 2,
      cy = my + mh / 2;
    for (let y = 0; y < rows; y++) {
      for (let x = 0; x < cols; x++) {
        const d = Math.hypot((x - cx) * .8, (y * 2 - cy) * 1.05) / k;
        P.tone(x, y, [0, 1, 2, 3, 4, 5], 4.7 - Math.pow(d / 8.5, .7) * 1.95 + Math.sin(x * .4 + y * 1.3) * .1);
      }
    }
    // the window, and what is outside it
    const wx = wide ? right.x + 1 : -9, ww = wide ? cols - right.x - 3 : 0, wy = wide ? q(5) : 0, wh = D - q(6) - wy;
    if (wide) {
      const lx = wx + Math.round(ww * .3), ly = Math.max(wy + q(8), right.y + q(3.2));
      for (let y = wy; y < wy + wh; y += 2) {
        for (let x = wx; x < wx + ww; x++) {
          const d = Math.hypot(x - lx, (y - ly) * .95) / k;
          P.tone(
            x,
            y >> 1,
            [40, 41, 42, 45, 44],
            d < 1.2 ? 4 : clamp(3.6 - Math.pow(d / 2.4, .78) * 1.2, .35 + .6 * (y - wy) / wh, 3.6),
          );
        }
      }
      for (let x = wx; x < wx + ww;) {
        const w = q(3 + r() * 4), h = q(5 + r() * 12);
        for (let j = 0; j < h; j++) for (let i = 0; i < w && x + i < wx + ww; i++) P.dot(x + i, wy + wh - 1 - j, 40);
        for (let j = 2; j < h - 1; j += 2) {
          for (let i = 1; i < w - 1; i += 2) {
            if (r() < .16 && x + i < wx + ww - 1) P.dot(x + i, wy + wh - 1 - j, 46 + Math.floor(r() * 4));
          }
        }
        x += w + Math.floor(r() * 2);
      }
      for (let y = ly - q(5) & ~1; y < ly + q(6); y += 2) {
        for (let x = lx - q(6); x <= lx + q(6); x++) {
          const d = Math.hypot(x - lx, (y + 1 - ly) * .95) / k;
          if (x >= wx && x < wx + ww && y >= wy && y < wy + wh - 1 && d < 5.2) {
            P.tone(x, y >> 1, [40, 41, 42, 45, 44], clamp(3.9 - d * .78, .2, 4));
          }
        }
      }
      for (let j = 0; ly + j < wy + wh; j++) P.dot(lx + 2, ly + j - 1, 40);
      P.dot(lx + 1, ly - 1, 40);
      P.dot(lx, ly, 43);
      P.dot(lx - 1, ly, 43);
      for (let x = wx + 1; x < wx + ww - 1; x++) {
        if (r() < .62) {
          const off = Math.floor(r() * 8), a = Math.floor(r() * 40), len = 6 + Math.floor(r() * 16);
          for (let y = wy >> 1; y < (wy + wh) >> 1; y++) {
            if ((y + a) % (len + 9) < len) {
              const c = P.t.get(y * cols + x), b = c ? c[2] : P.at(x, y * 2);
              if (b >= 40 && b <= 45) P.glyph(x, y, '│', 32 + (y * 2 + off) % 8, b);
            }
          }
        }
      }
      P.box(wx - 1, wy - 2, ww + 2, 2, 51);
      P.box(wx - 1, wy, 1, wh, 51);
      P.box(wx + ww, wy, 1, wh, 51);
      P.box(wx + (ww >> 1), wy, 1, wh, 51);
      P.box(wx - 1, Math.round(wy + wh * .38), ww + 2, 1, 51);
      P.box(wx - 2, wy + wh, ww + 4, 2, 50);
      P.box(wx - 2, wy + wh + 2, ww + 4, 1, 51);
    }
    // the desk
    for (let y = D; y < H; y++) {
      for (let x = 0; x < cols; x++) P.dot(x, y, y === D ? 8 : y < D + q(5) ? 6 : y < D + q(7) ? 7 : 9);
    }
    for (let y = (D + 2) >> 1; y < (D + q(5)) >> 1; y++) {
      for (let x = 0; x < cols; x++) {
        const d = Math.abs(x - cx) / k;
        if (d < 15) P.tone(x, y, [6, 8], clamp(.95 - d / 15, 0, .9));
      }
    }
    // the machine
    const cw = q(19), chh = q(3), bx = Math.round(cx - cw / 2);
    P.box(bx, D - chh, cw, chh, 11);
    P.box(bx, D - chh, cw, 1, 10);
    P.box(bx, D - 1, cw, 1, 12);
    P.box(bx + cw - q(8), D - chh + 1, q(6), 1, 13);
    P.dot(bx + q(2), D - chh + 1, 21);
    P.box(mx, my, mw, mh, 11);
    P.box(mx, my, mw, 1, 10);
    P.box(mx, my, 1, mh, 10);
    P.box(mx + mw - 1, my + 1, 1, mh - 1, 12);
    P.box(mx, my + mh - 1, mw, 1, 12);
    const sx = mx + q(2), sy = my + q(2), sw = mw - 2 * q(2), sh = mh - q(2) - q(2);
    P.box(sx - 1, sy - 1, sw + 2, sh + 2, 13);
    for (let y = 0; y < sh; y++) P.box(sx, sy + y, sw, 1, 14 + (y & 1));
    const top = (sy + 1) >> 1, lines = Math.floor(sh / 2);
    [.75, .45, .9, .6, .35].slice(0, lines).forEach((l, i) => {
      const n = Math.max(2, Math.round((sw - 2) * l));
      for (let x = 0; x < n; x++) {
        if ((x * 5 + i * 3) % 7 !== 4 || !x) P.glyph(sx + 1 + x, top + i, '■', 16 + (i & 3), 14);
      }
      if (i === lines - 1) P.glyph(sx + 1 + n, top + i, '█', 20, 14);
    });
    for (const [a, b] of [[sx, sy], [sx + sw - 1, sy], [sx, sy + sh - 1], [sx + sw - 1, sy + sh - 1]]) P.dot(a, b, 13);
    if (wide) {
      const kx = bx + q(1), ky = D + q(2);
      P.box(kx, ky, cw - q(3), q(2), 12);
      for (let x = 0; x < cw - q(3); x++) if (x % 2 === 0) P.dot(kx + x, ky, 10);
      // the modem: eight small lamps. Two of them talk
      const ox = right.x + q(2), ow = q(13);
      P.box(ox, D - q(3), ow, q(3), 12);
      P.box(ox, D - q(3), ow, 1, 11);
      P.box(ox + 1, D, ow - 2, 1, 7);
      for (let i = 0; i < 8; i++) P.glyph(ox + 1 + i + (i > 3 ? 1 : 0), (D - 2) >> 1, '■', 24 + i, 12);
      const ux = cols - q(8), uh = q(4);
      P.box(ux, D - uh, q(4), uh, 55);
      P.box(ux, D - uh, 1, uh, 56);
      P.box(ux, D - uh, q(4), 1, 56);
      P.box(ux + q(4), D - uh + 1, 1, Math.max(1, uh - 2), 55);
      for (let j = 0; j < q(9); j += 2) {
        const x = ux + q(1.5) + Math.sin(j * .6) * 1.3;
        P.glyph(Math.round(x), (D - uh - 2 - j) >> 1, j < 4 ? '▒' : '░', 52 + (j >> 1) % 3);
      }
    } else {
      const ox = 2, ow = q(14);
      P.box(ox, D - q(3), ow, q(3), 12);
      P.box(ox, D - q(3), ow, 1, 11);
      for (let i = 0; i < 8; i++) P.glyph(ox + 1 + i, (D - 2) >> 1, '■', 24 + i, 12);
      // at the other end of the room somebody else is up: light under the door
      if (H > 40) {
        const y0 = H - 13, x0 = Math.round(cols * .16), x1 = Math.round(cols * .84);
        for (let y = y0 >> 1; y < rows; y++) {
          for (let x = 0; x < cols; x++) {
            const dx = Math.max(x0 - x, x - x1, 0), d = Math.hypot(dx * .55, (y * 2 - y0) * .62);
            P.tone(x, y, [9, 40, 41, 42, 45], 3.7 - d * .72 + Math.sin(x * .4 + y) * .1);
          }
        }
        for (let x = x0; x <= x1; x++) P.dot(x, y0 - 1, x < x0 + 2 || x > x1 - 2 ? 45 : 44);
      }
    }
    P.done();
  },
  inks(R, t, wake) {
    const bg = R.COLOR_BACKGROUND,
      fr = R.COLOR_SUMMARY_FRAME,
      hi = R.COLOR_SUMMARY_TITLE,
      o = Array(57).fill(bg),
      beige = mixc(fr, R.COLOR_USER, .45),
      flick = 1 + .022 * Math.sin(t * 2.3) * Math.sin(t * .83),
      wave = (v) => .5 + .5 * Math.sin(v);
    [0, .055, .11, .18, .27, .37].forEach((k, i) => o[i] = mixc(bg, fr, k * flick));
    o[6] = mixc(bg, fr, .17);
    o[7] = mixc(bg, fr, .09);
    o[8] = mixc(bg, fr, .34);
    o[9] = bg.map((v) => v * .7);
    [.46, .31, .18, .07].forEach((k, i) => o[10 + i] = mixc(bg, beige, k));
    o[14] = mixc(bg, fr, .52 * flick);
    o[15] = mixc(bg, fr, .46 * flick);
    for (let i = 0; i < 4; i++) o[16 + i] = mixc(fr, hi, (.62 + .1 * (i & 1)) * flick);
    o[20] = (t % 1.1) < .62 ? hi : o[14];
    o[21] = mixc(bg, R.COLOR_OK, .75);
    // TR and MR stay on. SD and RD flicker, more when there is work
    const talk = (n, s) => rnd((Math.floor(t * (5 + n) + n * 3)) * 31 + s)() < .1 + .42 * wake;
    [1, 1, 1, 1, talk(1, 5), talk(2, 9), 1, 0].forEach((on, i) =>
      o[24 + i] = on ? mixc(bg, mixc(fr, hi, .35), .92) : mixc(bg, fr, .24)
    );
    for (let i = 0; i < 8; i++) {
      const d = ((t * 7 - i) % 8 + 8) % 8;
      o[32 + i] = mixc(mixc(bg, fr, .2), hi, Math.max(0, .46 - d * .13));
    }
    o[40] = mixc(bg, fr, .05);
    o[41] = mixc(bg, fr, .13);
    o[42] = mixc(bg, fr, .24);
    o[45] = mixc(bg, fr, .42);
    o[44] = mixc(bg, mixc(fr, hi, .4), .66);
    o[43] = mixc(fr, hi, .85);
    for (let i = 0; i < 4; i++) {
      o[46 + i] = ((t / (17 + i * 6) + i * .41) % 1) < .78 ? mixc(bg, mixc(fr, hi, .35), .5) : mixc(bg, fr, .08);
    }
    o[50] = mixc(bg, beige, .2);
    o[51] = mixc(bg, beige, .1);
    for (let i = 0; i < 3; i++) o[52 + i] = mixc(mixc(bg, fr, .12), beige, .1 + .24 * wave(t * 1.3 - i * 2.09));
    o[55] = mixc(bg, beige, .16);
    o[56] = mixc(bg, beige, .34);
    return o;
  },
};
