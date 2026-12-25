import { clamp, GDOTS, GHALF, lumi, rnd, SCENES, Screen } from './world.js';
import './scene-js.js';
import './scene-dusk.js';
import './scene-fog.js';
import './scene-3am.js';
// ---- the glass: a lens done with a table, the way a 1993 demo did it ----
// As drawn in ../../src; here it moves only while js works.
// The drawing exists twice: crisp (one dot is a few pixels) and soft (one dot per half block, blurred once, scaled up by the browser).
// A pane shows the soft one. Along its rim a table says which crisp dot each pixel sees, so hard blocks bend and melt into it.
const FPS = 12, PAD = 40, BEVEL = 20;
// the exit screen's line: solid, then ---─--──-- -- -   -
const LINE = '---─--──-- -- -   -', CELL = 8;
const line = (x, end) => {
  const p = x - (end - LINE.length * CELL);
  if (p < 0) return 1;
  const c = LINE[Math.floor(p / CELL)], q = p % CELL;
  return c === '─' ? 1 : c === '-' && q >= 1 && q < 7 ? 1 : 0;
};
const post = (y, end) => {
  const p = y - (end - 64);
  return p < 0
    ? 1
    : p < 6
    ? 0
    : p < 20
    ? 1
    : p < 30
    ? 0
    : p < 32
    ? 1
    : p < 36
    ? 0
    : p < 38
    ? 1
    : p < 50
    ? 0
    : p < 52
    ? 1
    : p < 56
    ? 0
    : p < 58
    ? 1
    : 0;
};
const smin = (a, b, k) => {
  const h = Math.max(k - Math.abs(a - b), 0) / k;
  return Math.min(a, b) - h * h * k / 4;
};
const rbox = (x, y, hx, hy, r) => {
  const q = x > 0 ? (y > 0 ? r[2] : r[1]) : (y > 0 ? r[3] : r[0]), a = Math.abs(x) - hx + q, b = Math.abs(y) - hy + q;
  return Math.min(Math.max(a, b), 0) + Math.hypot(Math.max(a, 0), Math.max(b, 0)) - q;
};
const sheet = (w, h) => {
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  return c;
};
export class Stage {
  constructor(root) {
    this.root = root;
    this.panes = new Map();
    this.t = 0;
    this.wake = 0;
    this.want = 0;
    this.alive = true;
    this.seen = true;
    this.cost = 0;
    this.calm = matchMedia('(prefers-reduced-motion: reduce)');
    this.solid = matchMedia('(prefers-reduced-transparency: reduce)');
    this.again = () => {
      this.fit();
      this.run();
    };
    this.go = () => this.run();
    this.calm.addEventListener('change', this.again);
    this.solid.addEventListener('change', this.again);
    document.addEventListener('visibilitychange', this.go);
    // while you scroll, the words have the machine to themselves: the scenery waits
    this.hold = 0;
    this.rest = () => {
      this.hold = performance.now() + 160;
    };
    document.addEventListener('scroll', this.rest, true);
    this.ro = new ResizeObserver(() => this.fit());
    this.ro.observe(root);
    this.io = new IntersectionObserver((e) => {
      this.seen = e[e.length - 1].isIntersecting;
      this.run();
    });
    this.io.observe(root);
  }
  stop() {
    clearTimeout(this.timer);
    this.ro.disconnect();
    this.io.disconnect();
    this.calm.removeEventListener('change', this.again);
    this.solid.removeEventListener('change', this.again);
    document.removeEventListener('visibilitychange', this.go);
    document.removeEventListener('scroll', this.rest, true);
  }
  get moving() {
    return this.alive && this.seen && !this.calm.matches && !document.hidden;
  }
  // theme: the roles as numbers. A new one arrives cell by cell, from where the switch was pressed
  theme(R, from) {
    const first = !this.R;
    this.R = R;
    this.tints();
    if (first || this.calm.matches || !this.S) {
      this.S = null;
      this.fit(true);
      return;
    }
    if (this.next) { // pressed again while one arrives: that one is here at once
      Object.assign(this.S, this.next);
      this.P.length = 64;
    }
    const old = { S: this.S, P: this.P };
    this.S = null;
    this.fit(true);
    if (old.S.cols !== this.S.cols || old.S.rows !== this.S.rows) return;
    const N = this.S, n = N.g.length, r = rnd(7), [fx, fy] = from || [.5, .5], o = this.order = new Float32Array(n);
    for (let i = 0; i < n; i++) {
      const x = (i % N.cols) / N.cols - fx, y = Math.floor(i / N.cols) / N.rows - fy;
      o[i] = clamp(Math.hypot(x, y) * .62 + r() * .3, 0, 1);
    }
    this.next = { g: N.g.slice(), f: N.f.slice(), b: N.b.slice() };
    this.P = [...this.P.slice(0, 64), ...old.P.slice(0, 64)];
    for (let i = 0; i < n; i++) {
      N.g[i] = old.S.g[i];
      N.f[i] = old.S.f[i] + 64;
      N.b[i] = old.S.b[i] + 64;
    }
    this.k = 0;
    this.old = old.P;
    this.cells();
    this.draw(true);
    clearTimeout(this.timer);
    this.turn(N);
  }
  turn(N) {
    if (N !== this.S) return this.run(); // the window or the theme changed meanwhile
    this.k = Math.min(1, this.k + .07);
    const o = this.order, q = this.next;
    for (let i = 0; i < o.length; i++) {
      if (o[i] <= this.k && N.f[i] > 63) {
        N.g[i] = q.g[i];
        N.f[i] = q.f[i];
        N.b[i] = q.b[i];
      }
    }
    this.cells();
    this.draw(true);
    if (this.k < 1) requestAnimationFrame(() => setTimeout(() => this.turn(N), 16));
    else {
      this.next = this.old = null;
      this.P.length = 64;
      this.run();
    }
  }
  tints() {
    const R = this.R, bg = R.COLOR_BACKGROUND;
    this.dark = lumi(...bg) < .2;
    // the quietest words decide how bright the light behind them may get: 4.5 to 1 holds for any theme anyone writes
    const words = Object.keys(R).filter((n) => /^COLOR_/.test(n) && !/BACKGROUND|PANEL|SEPARATOR|FRAME/.test(n)).map(
      (n) => lumi(...R[n]),
    );
    this.cap = this.dark ? (Math.min(...words) + .05) / 4.8 - .05 : (Math.max(...words) + .05) * 4.8 - .05;
  }
  // where everything is: called when the window, a pane or the theme changes
  fit(fresh) {
    if (!this.R) return;
    const W = this.root.clientWidth, H = this.root.clientHeight;
    if (!W || !H) return;
    const z = +this.root.dataset.z || Math.max(1, Math.round(Math.min(W / 640, H / 380))),
      cols = Math.ceil(W / 8 / z),
      rows = Math.ceil(H / 16 / z);
    if (fresh || !this.S || this.S.cols !== cols || this.S.rows !== rows || this.z !== z) {
      this.z = z;
      this.W = W;
      this.H = H;
      const sc = SCENES[this.R.WEB_BACKDROP] || SCENES.js, S = new Screen(cols, rows);
      sc.draw(S, this.room(W, H, 8 * z, cols, rows));
      this.S = S;
      this.next = this.old = null;
      this.scene = sc;
      this.dw = cols * 8;
      this.dh = rows * 16;
      this.dots = new Uint8Array(this.dw * this.dh);
      const c = this.world = this.root.querySelector('canvas[data-world]');
      c.width = this.dw;
      c.height = this.dh;
      c.style.width = this.dw * z + 'px';
      c.style.height = this.dh * z + 'px';
      this.cx = c.getContext('2d', { alpha: false });
      this.img = this.cx.createImageData(this.dw, this.dh);
      this.px = new Uint32Array(this.img.data.buffer);
      const n = cols * rows * 2;
      this.A = new Float32Array(n * 3);
      this.B = new Float32Array(n * 3);
      this.C = new Float32Array(n * 3);
      const r = rnd(3);
      this.grain = Float32Array.from({ length: n }, () => r() - .5);
      this.bake = {};
      this.P = null;
      this.cells();
    }
    this.W = W;
    this.H = H;
    this.sync(true);
    this.draw(true);
  }
  // where the page leaves the drawing room: under the left column, under the changes, and on a phone the top. In half blocks
  room(W, H, u, cols, rows) {
    const wide = W >= 760,
      h = rows * 2,
      top = Math.min(H * .62, H - 330) + 46,
      side = clamp(W * .272, 392, 640),
      gap = Math.max(0, (W - 1244 - side) / 2);
    if (wide && this.root.dataset.z && H < W * .45) {
      return {
        wide,
        band: true,
        cols,
        rows,
        left: { x: 0, w: Math.round(cols * .34), y: Math.round(h * .3) },
        right: { x: Math.round(cols * .62), y: Math.round(h * .42) },
        floor: h,
      };
    }
    return {
      wide,
      cols,
      rows,
      left: { x: 0, w: Math.round((332 + gap * .6) / u), y: Math.round(Math.min(678, H - 190) / u) },
      right: { x: Math.round((W - side - 28 - gap * .6) / u), y: Math.round(top / u) },
      floor: wide ? h : Math.min(Math.round(96 / u), Math.round(h * .67)),
    };
  }
  // panes come and go with the page: look for them again
  sync(all) {
    if (!this.S) return;
    const now = new Set(this.root.querySelectorAll('canvas[data-glass]'));
    let more = false;
    for (const c of this.panes.keys()) if (!now.has(c)) this.panes.delete(c);
    const at = this.root.getBoundingClientRect(), k = at.width / this.W || 1;
    for (const c of now) {
      const el = c.parentElement,
        r = el.getBoundingClientRect(),
        cap = el.querySelector('[data-cap]'),
        cr = cap && cap.getBoundingClientRect();
      const b = [
          (r.x - at.x) / k,
          (r.y - at.y) / k,
          r.width / k,
          r.height / k,
          ...(cr ? [(cr.x - r.x) / k, (cr.y - r.y) / k, cr.width / k, cr.height / k] : []),
        ].map((v) => Math.round(v * 2) / 2),
        key = b.join() + c.dataset.glass + c.dataset.r,
        o = this.panes.get(c);
      if (b[2] < 4 || b[3] < 4) {
        if (all) this.panes.delete(c); // made for another size or theme
        continue;
      }
      if (all || !o || o.key !== key) {
        this.panes.set(c, this.lens(c, b, key));
        more = true;
      }
    }
    if (more && !all) this.draw(true);
  }
  lens(c, b, key) {
    const s = Math.min(2, Math.max(1, Math.round(window.devicePixelRatio || 1))),
      [X, Y, w, h] = b,
      cw = Math.round((w + 2 * PAD) * s),
      ch = Math.round((h + 2 * PAD) * s),
      z = this.z,
      dw = this.dw,
      dh = this.dh;
    const R = (c.dataset.r || '20 20 20 20').split(' ').map((v) => Math.min(+v, w / 2, h / 2)),
      cap = b.length > 4 && b.slice(4);
    const f = (x, y) => {
      const d = rbox(x - w / 2, y - h / 2, w / 2, h / 2, R);
      if (!cap) return d;
      const px = x - cap[0] - cap[2] / 2, py = y - cap[1] - cap[3] / 2, q = cap[3] / 2;
      return smin(d, rbox(px, py, cap[2] / 2, q, [q, q, q, q]), 18);
    };
    const mask = sheet(cw, ch),
      light = sheet(cw, ch),
      mx = mask.getContext('2d'),
      lx = light.getContext('2d'),
      mi = mx.createImageData(cw, ch),
      li = lx.createImageData(cw, ch),
      md = mi.data,
      ld = li.data;
    const wire = this.R.COLOR_SUMMARY_FRAME,
      rimc = this.dark ? this.R.COLOR_SUMMARY_TITLE : this.R.COLOR_PANEL,
      wired = !('plain' in c.dataset),
      solid = this.solid.matches,
      BV = Math.min(BEVEL, h * .24, w / 2 - 2),
      words = h < 60;
    const at = [],
      src = [],
      al = [],
      low = [],
      hb = [],
      top = cap ? Math.min(0, cap[1]) : 0,
      ns = s > 1 ? 1 : 4,
      sub = s > 1 ? [[0, 0]] : [[-.25, -.25], [.25, -.25], [-.25, .25], [.25, .25]];
    for (let j = 0; j < ch; j++) {
      const y = (j + .5) / s - PAD;
      for (let i = 0; i < cw; i++) {
        const x = (i + .5) / s - PAD, o = (j * cw + i) * 4;
        if (x > BV + 4 && x < w - BV - 4 && y > BV + (cap ? cap[3] : 0) + 4 && y < h - BV - 4) {
          md[o + 3] = 255;
          continue;
        }
        if (x < -2 || x > w + 2 || y < top - 3 || y > h + 2) continue;
        const d = f(x, y);
        if (d > 1) continue;
        const cov = clamp(.5 - d * s, 0, 1);
        md[o + 3] = cov * 255;
        const t = -d;
        if (t > BV + 1) continue;
        let nx = f(x + .5, y) - f(x - .5, y), ny = f(x, y + .5) - f(x, y - .5);
        const m = Math.hypot(nx, ny) || 1;
        nx /= m;
        ny /= m;
        const u = clamp(t / BV, 0, 1), q = 1 - u, push = BV * 1.5 * q * q, face = -(nx * .45 + ny * .89);
        if (!solid && u < 1) {
          at.push((j * cw + i) * 4);
          low.push(
            words ? clamp((t - 2) * 64, 0, 255) : cap
              ? 255 *
                clamp(1.4 - Math.max(cap[0] - x, x - cap[0] - cap[2], cap[1] - y, y - cap[1] - cap[3], 0) / 12, 0, 1)
              : 0,
          );
          hb.push(
            clamp(Math.floor((Y + y) / z / 8), 0, this.S.rows * 2 - 1) * this.S.cols +
              clamp(Math.floor((X + x) / z / 8), 0, this.S.cols - 1),
          );
          al.push(Math.round(255 * Math.pow(q, 1.35) * .92));
          for (const [a, e] of sub) {
            const gx = Math.floor((X + x + a - nx * push) / z), gy = Math.floor((Y + y + e - ny * push) / z);
            src.push(gx < 0 || gy < 0 || gx >= dw || gy >= dh ? 0 : gy * dw + gx);
          }
        }
        // the light on the edge is the exit screen's line: solid from the corner, over the title, then it breaks up. The rest of the rim only glints
        const hair = clamp(1.3 - Math.abs(t - .5) * 1.6, 0, 1),
          up = ny < -.5 && x >= 0,
          left = !up && nx < -.5,
          on = wired
            ? (up ? line(x, w - R[1] - 6) : left ? (h < 220 ? clamp(1 - y / 34, 0, 1) : post(y, h * .8)) : 0)
            : 0;
        const glint = hair * (face > 0 ? .05 + .16 * face * face : .07 + .3 * face * face) +
            Math.exp(-t / 7) * (up && wired ? .02 + .08 * clamp((w - R[1] - x) / 160, 0, 1) : .03 * Math.abs(face)),
          a = hair * on,
          v = clamp(a + glint * (1 - a), 0, 1),
          m1 = v ? a / v : 0;
        for (let k = 0; k < 3; k++) ld[o + k] = wire[k] * m1 + rimc[k] * (1 - m1);
        ld[o + 3] = v * cov * 255 * (solid ? .8 : 1);
      }
    }
    mx.putImageData(mi, 0, 0);
    lx.putImageData(li, 0, 0);
    // the shadow under it, once
    const under = sheet(cw, ch),
      ux = under.getContext('2d'),
      sh = this.dark ? [...this.R.COLOR_BACKGROUND.map((v) => v * .3 | 0), .55] : [...this.R.COLOR_USER, .2];
    ux.shadowColor = `rgba(${sh})`;
    ux.shadowBlur = 26 * s;
    ux.shadowOffsetY = 10 * s;
    ux.drawImage(mask, 0, 0);
    ux.shadowColor = 'transparent';
    ux.globalCompositeOperation = 'destination-out';
    ux.drawImage(mask, 0, 0);
    c.width = cw;
    c.height = ch;
    c.style.cssText = `position:absolute;left:${-PAD}px;top:${-PAD}px;width:${w + 2 * PAD}px;height:${
      h + 2 * PAD
    }px;pointer-events:none;z-index:-1`;
    const rim = sheet(cw, ch), rx = rim.getContext('2d'), ri = rx.createImageData(cw, ch);
    return {
      key,
      c,
      x: c.getContext('2d'),
      s,
      X,
      Y,
      w,
      h,
      cw,
      ch,
      mask,
      light,
      under,
      rim,
      rx,
      ri,
      at: Uint32Array.from(at),
      src: Uint32Array.from(src),
      al: Uint8Array.from(al),
      low: Uint8Array.from(low),
      hb: Uint32Array.from(hb),
      ns,
      level: c.dataset.glass || 'clear',
    };
  }
  // the dots of every cell, and how much of each half cell its front ink covers
  cells() {
    const S = this.S, { cols, g, f, b } = S, D = this.dots, dw = this.dw;
    for (let i = 0; i < g.length; i++) {
      const m = GDOTS[g[i]], F = f[i], B = b[i];
      let p = Math.floor(i / cols) * 16 * dw + (i % cols) * 8, q = 0;
      for (let y = 0; y < 16; y++, p += dw - 8) for (let x = 0; x < 8; x++) D[p++] = m[q++] ? F : B;
    }
  }
  draw(all) {
    const t0 = performance.now(), S = this.S, P = this.scene.inks(this.R, this.t, this.wake, this.dark), old = this.P;
    while (P.length < 64) P.push(P[0]);
    if (this.old) P.push(...this.old.slice(0, 64));
    const n = P.length, moved = new Uint8Array(n), pk = this.pk || (this.pk = new Uint32Array(128));
    let any = all;
    for (let i = 0; i < n; i++) {
      const v = (255 << 24 | (P[i][2] + .5 | 0) << 16 | (P[i][1] + .5 | 0) << 8 | (P[i][0] + .5 | 0)) >>> 0;
      if (all || !old || pk[i] !== v) {
        moved[i] = 1;
        any = true;
        pk[i] = v;
      }
    }
    this.P = P;
    if (!any) return;
    // crisp: only the cells whose ink turned
    const { cols, rows, g, f, b } = S, px = this.px, dw = this.dw, D = this.dots;
    let y0 = 1e9, y1 = -1;
    for (let i = 0; i < g.length; i++) {
      if (moved[f[i]] || moved[b[i]]) {
        const cy = Math.floor(i / cols);
        let p = cy * 16 * dw + (i % cols) * 8;
        if (cy < y0) y0 = cy;
        if (cy > y1) y1 = cy;
        for (let y = 0; y < 16; y++, p += dw - 8) for (let x = 0; x < 8; x++, p++) px[p] = pk[D[p]];
      }
    }
    if (y1 >= 0) this.cx.putImageData(this.img, 0, 0, 0, y0 * 16, dw, (y1 - y0 + 1) * 16);
    if (!this.panes.size && !this.root.querySelector('canvas[data-haze]')) {
      this.cost = this.cost * .9 + (performance.now() - t0) * .1;
      return;
    }
    this.melt(P);
    for (const p of this.panes.values()) this.pane(p, all || !p.done, moved);
    const h = this.root.querySelector('canvas[data-haze]');
    if (h) {
      const q = this.bake.haze;
      if (h.width !== cols || h.height !== rows * 2) {
        h.width = cols;
        h.height = rows * 2;
        h.style.width = cols * 8 * this.z + 'px';
        h.style.height = rows * 16 * this.z + 'px';
      }
      h.getContext('2d').putImageData(q.img, 0, 0);
    }
    this.cost = this.cost * .9 + (performance.now() - t0) * .1;
  }
  // soft: half blocks, blurred twice. A is the near light with shapes in it, C the wide glow that fills a pane
  mean(I, O, w, h, r) {
    const n = 2 * r + 1;
    for (let y = 0; y < h; y++) {
      for (let c = 0; c < 3; c++) {
        const o = y * w * 3 + c;
        let q = I[o] * r;
        for (let k = 0; k < r; k++) q += I[o + Math.min(k, w - 1) * 3];
        for (let x = 0; x < w; x++) {
          q += I[o + Math.min(x + r, w - 1) * 3];
          O[o + x * 3] = q / n;
          q -= I[o + Math.max(x - r, 0) * 3];
        }
      }
    }
    for (let x = 0; x < w; x++) {
      for (let c = 0; c < 3; c++) {
        const o = x * 3 + c, d = w * 3;
        let q = O[o] * r;
        for (let k = 0; k < r; k++) q += O[o + Math.min(k, h - 1) * d];
        for (let y = 0; y < h; y++) {
          q += O[o + Math.min(y + r, h - 1) * d];
          this.L[y] = q / n;
          q -= O[o + Math.max(y - r, 0) * d];
        }
        for (let y = 0; y < h; y++) O[o + y * d] = this.L[y];
      }
    }
  }
  melt(P) {
    const { cols, rows, g, f, b } = this.S,
      w = cols,
      h = rows * 2,
      A = this.A,
      B = this.B,
      C = this.C,
      G = this.scene.glow || {},
      near = [4, 2, 1, 1][this.z - 1] || 1;
    this.L = this.L && this.L.length === h ? this.L : new Float32Array(h);
    const q = P.map((c, i) => {
      const k = G[i & 63] || 1;
      return k === 1 ? c : [c[0] * k, c[1] * k, c[2] * k];
    });
    for (let i = 0; i < g.length; i++) {
      const cy = Math.floor(i / cols), cx = i % cols, F = q[f[i]], Bk = q[b[i]], H = GHALF[g[i]];
      for (let u = 0; u < 2; u++) {
        const c = H[u], p = ((cy * 2 + u) * w + cx) * 3;
        B[p] = Bk[0] + (F[0] - Bk[0]) * c;
        B[p + 1] = Bk[1] + (F[1] - Bk[1]) * c;
        B[p + 2] = Bk[2] + (F[2] - Bk[2]) * c;
      }
    }
    this.mean(B, A, w, h, near);
    this.mean(A, B, w, h, near);
    if (this.z > 2) this.mean(B, A, w, h, near);
    else A.set(B);
    this.mean(A, B, w, h, near * 3);
    this.mean(B, C, w, h, near * 3);
    const R = this.R, s = this.solid.matches ? 0 : clamp((this.strength ?? R.WEB_GLASS) / 100, 0, 1), d = this.dark;
    // tint, how much light comes through, how much of it is the wide glow, how strong, how colourful
    this.level('clear', R.COLOR_PANEL, .06 + .9 * s, .35, d ? 1 + .9 * s : 1, 1.12);
    this.level('dense', R.COLOR_PANEL, .05 + .62 * s, .45, d ? 1 + .75 * s : 1, 1.12);
    this.level('haze', R.COLOR_BACKGROUND, .08 + .24 * s, .15, 1, 1);
  }
  level(name, T, a, wide, gain, sat) {
    const w = this.S.cols,
      h = this.S.rows * 2,
      A = this.A,
      C = this.C,
      q = this.bake[name] || (this.bake[name] = { img: new ImageData(w, h), c: sheet(w, h) }),
      d = q.img.data,
      cap = this.cap,
      g = this.grain;
    for (let i = 0, p = 0, o = 0; p < w * h; p++, i += 3, o += 4) {
      let r = (A[i] * (1 - wide) + C[i] * wide) * gain,
        v = (A[i + 1] * (1 - wide) + C[i + 1] * wide) * gain,
        l = (A[i + 2] * (1 - wide) + C[i + 2] * wide) * gain;
      const m = r * .3 + v * .59 + l * .11;
      r = Math.max(0, m + (r - m) * sat);
      v = Math.max(0, m + (v - m) * sat);
      l = Math.max(0, m + (l - m) * sat);
      r = T[0] + (r - T[0]) * a;
      v = T[1] + (v - T[1]) * a;
      l = T[2] + (l - T[2]) * a;
      [r, v, l] = this.calmed(r, v, l, cap);
      const n = g[p];
      d[o] = r + n + .5;
      d[o + 1] = v + n + .5;
      d[o + 2] = l + n + .5;
      d[o + 3] = 255;
    }
    (q.x || (q.x = q.c.getContext('2d'))).putImageData(q.img, 0, 0);
  }
  // no brighter behind words than the quietest word can bear (on a light theme: no darker)
  calmed(r, g, b, cap) {
    let L = lumi(r, g, b);
    if (this.dark) {
      const knee = cap * .45;
      if (L > knee) {
        const to = knee + (cap - knee) * (1 - Math.exp(-(L - knee) / (cap - knee)));
        for (let n = 0; L > to * 1.004 && n < 4; n++) {
          const k = Math.pow(to / L, .43) * .998;
          r *= k;
          g *= k;
          b *= k;
          L = lumi(r, g, b);
        }
      }
    } else {for (let n = 0; L < cap && n < 16; n++) {
        r += (255 - r) * .12;
        g += (255 - g) * .12;
        b += (255 - b) * .12;
        L = lumi(r, g, b);
      }}
    return [r, g, b];
  }
  pane(p, all, moved) {
    const { x, s, X, Y, cw, ch, at, src, al, low, hb, ns } = p,
      d = p.ri.data,
      D = this.dots,
      P = this.P,
      cap = this.cap;
    if (at.length) {
      for (let i = 0, q = 0; i < at.length; i++, q += ns) {
        if (!all) {
          let hit = 0;
          for (let k = 0; k < ns; k++) hit |= moved[D[src[q + k]]];
          if (!hit) continue;
        }
        let r = 0, g = 0, b = 0;
        for (let k = 0; k < ns; k++) {
          const c = P[D[src[q + k]]];
          r += c[0];
          g += c[1];
          b += c[2];
        }
        r /= ns;
        g /= ns;
        b /= ns;
        const l = hb[i] * 3, A = this.A;
        if (this.dark) {
          r += A[l] * .55;
          g += A[l + 1] * .55;
          b += A[l + 2] * .55;
        } else {
          r += (A[l] - r) * .6;
          g += (A[l + 1] - g) * .6;
          b += (A[l + 2] - b) * .6;
        }
        if (low[i]) {
          const w = low[i] / 255, [u, v, m] = this.calmed(r, g, b, cap);
          r += (u - r) * w;
          g += (v - g) * w;
          b += (m - b) * w;
        }
        const o = at[i];
        d[o] = r;
        d[o + 1] = g;
        d[o + 2] = b;
        d[o + 3] = al[i];
      }
      p.rx.putImageData(p.ri, 0, 0);
    }
    x.globalCompositeOperation = 'source-over';
    x.clearRect(0, 0, cw, ch);
    x.imageSmoothingEnabled = true;
    x.imageSmoothingQuality = 'high';
    const k = 8 * this.z * s;
    x.drawImage(this.bake[p.level].c, (PAD - X) * s, (PAD - Y) * s, this.S.cols * k, this.S.rows * 2 * k);
    x.drawImage(p.rim, 0, 0);
    x.globalCompositeOperation = 'destination-in';
    x.drawImage(p.mask, 0, 0);
    x.globalCompositeOperation = 'source-over';
    x.drawImage(p.light, 0, 0);
    x.globalCompositeOperation = 'destination-over';
    x.drawImage(p.under, 0, 0);
    p.done = true;
  }
  run() {
    clearTimeout(this.timer);
    if (!this.S || this.next) return;
    this.last = 0;
    if (this.moving) this.tick();
  }
  tick() {
    this.timer = setTimeout(() =>
      requestAnimationFrame((now) => {
        if (!this.moving || this.next) return;
        if (now < this.hold) {
          this.last = now;
          this.tick();
          return;
        }
        const dt = Math.min(.25, this.last ? (now - this.last) / 1000 : 1 / FPS);
        this.last = now;
        this.t += dt;
        this.wake += (this.want - this.wake) * Math.min(1, dt * .8);
        this.draw();
        if (this.beat) this.beat(this.t);
        this.tick();
      }), 1000 / FPS - 8);
  }
}
