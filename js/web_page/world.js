// ---- the world: a text-mode screen drawn in numbered inks ----
// One cell is one glyph with an ink in front and an ink behind, 8 by 16 dots, as on a VGA screen.
// Nothing in the drawing ever moves. Only the inks turn.
const GLYPHS = [' ', '░', '▒', '▓', '█', '▀', '▄', '▌', '▐', '─', '-', '·', '■', '│'],
  GL = Object.fromEntries(GLYPHS.map((g, i) => [g, i]));
const GDOTS = [
  () => 0,
  (x, y) => y & 1 ? x % 4 === 1 : x % 4 === 3,
  (x, y) => (x + y) & 1,
  (x, y) => y & 1 ? x % 4 !== 0 : x % 4 !== 2,
  () => 1,
  (x, y) => y < 8,
  (x, y) => y > 7,
  (x, y) => x < 4,
  (x, y) => x > 3,
  (x, y) => y === 7 || y === 8,
  (x, y) => (y === 7 || y === 8) && x > 0 && x < 7,
  (x, y) => (y === 7 || y === 8) && (x === 3 || x === 4),
  (x, y) => y > 4 && y < 12 && x > 0 && x < 7,
  (x, y) => x === 3 || x === 4,
]
  .map((f) => Uint8Array.from({ length: 128 }, (_, i) => f(i & 7, i >> 3) ? 1 : 0));
const GHALF = GDOTS.map((d) => [0, 64].map((o) => d.slice(o, o + 64).reduce((a, v) => a + v, 0) / 64));
class Screen {
  constructor(cols, rows) {
    this.cols = cols;
    this.rows = rows;
    const n = cols * rows;
    this.g = new Uint8Array(n);
    this.f = new Uint8Array(n);
    this.b = new Uint8Array(n);
  }
  put(x, y, ch, f, b) {
    if (x < 0 || y < 0 || x >= this.cols || y >= this.rows) return;
    const i = y * this.cols + x;
    this.g[i] = GL[ch];
    this.f[i] = f;
    if (b !== undefined) this.b[i] = b;
  }
  // one tone of a ramp: ░▒▓ between two neighbouring inks, the way it was always done
  tone(x, y, ramp, v) {
    v = clamp(v, 0, ramp.length - 1);
    let i = Math.floor(v), k = Math.round((v - i) * 4);
    if (k === 4) {
      i++;
      k = 0;
    }
    k ? this.put(x, y, ' ░▒▓'[k], ramp[i + 1], ramp[i]) : this.put(x, y, ' ', ramp[i], ramp[i]);
  }
  // two square dots in one cell, upper and lower
  pair(x, y, up, dn) {
    up === dn ? this.put(x, y, ' ', up, up) : this.put(x, y, '▀', up, dn);
  }
}
const clamp = (v, a, b) => v < a ? a : v > b ? b : v,
  mixc = (a, b, t) => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t];
const rnd = (s) => () => {
  s = s + 0x6D2B79F5 | 0;
  let t = Math.imul(s ^ s >>> 15, 1 | s);
  t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
  return ((t ^ t >>> 14) >>> 0) / 4294967296;
};
const LIN = Float32Array.from({ length: 256 }, (_, i) => {
  const c = i / 255;
  return c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4;
});
const lumi = (r, g, b) =>
  .2126 * LIN[clamp(r + .5 | 0, 0, 255)] + .7152 * LIN[clamp(g + .5 | 0, 0, 255)] +
  .0722 * LIN[clamp(b + .5 | 0, 0, 255)];
// half blocks: two square dots to a cell. A dot over a toned cell takes the nearer of its two inks for the other half
class Paint {
  constructor(S) {
    this.S = S;
    this.w = S.cols;
    this.h = S.rows * 2;
    this.d = new Uint8Array(this.w * this.h);
    this.t = new Map();
  }
  tone(x, y, ramp, v) {
    if (x < 0 || y < 0 || x >= this.w || y >= this.S.rows) return;
    v = clamp(v, 0, ramp.length - 1);
    let i = Math.floor(v), k = Math.round((v - i) * 4);
    if (k === 4) {
      i++;
      k = 0;
    }
    const at = y * this.w + x, near = ramp[k > 2 ? i + 1 : i];
    this.d[y * 2 * this.w + x] = this.d[(y * 2 + 1) * this.w + x] = near;
    k ? this.t.set(at, [' ░▒▓'[k], ramp[i + 1], ramp[i]]) : this.t.delete(at);
  }
  glyph(x, y, ch, f, b) {
    if (x < 0 || y < 0 || x >= this.w || y >= this.S.rows) return;
    const bk = b ?? this.at(x, y * 2);
    this.d[y * 2 * this.w + x] = this.d[(y * 2 + 1) * this.w + x] = bk;
    this.t.set(y * this.w + x, [ch, f, bk]);
  }
  at(x, y) {
    return this.d[clamp(y, 0, this.h - 1) * this.w + clamp(x, 0, this.w - 1)];
  }
  dot(x, y, ink) {
    x = Math.floor(x);
    y = Math.floor(y);
    if (x < 0 || y < 0 || x >= this.w || y >= this.h) return;
    this.t.delete((y >> 1) * this.w + x);
    this.d[y * this.w + x] = ink;
  }
  box(x, y, w, h, ink) {
    for (let j = 0; j < h; j++) for (let i = 0; i < w; i++) this.dot(x + i, y + j, ink);
  }
  done() {
    const { S, w, d, t } = this;
    for (let y = 0; y < S.rows; y++) {
      for (let x = 0; x < w; x++) {
        const c = t.get(y * w + x);
        c ? S.put(x, y, ...c) : S.pair(x, y, d[y * 2 * w + x], d[(y * 2 + 1) * w + x]);
      }
    }
  }
}
const SCENES = {};
export { clamp, GDOTS, GHALF, GL, lumi, mixc, Paint, rnd, SCENES, Screen };
