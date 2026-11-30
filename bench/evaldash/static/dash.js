// Eval dashboard page. One reducer (apply) turns normalized events into state;
// render(now) draws the state at run time `now`. Live mode applies events as
// the server streams them; replay and export seek through the sorted events,
// export one frame at a time through window.evaldash.renderAt(t).
"use strict";

const $ = (id) => document.getElementById(id);
const SVGNS = "http://www.w3.org/2000/svg";
const params = new URLSearchParams(location.search);
const EXPORT = params.has("export");
const FRAME_MS = 16.7;
const CLOSING_DELAY = EXPORT ? Number(params.get("closing_delay") || 0) : 0;

let SLOW_MS = 50;
let ALL = [];          // every event, sorted by run time
let S = null;          // state
let mode = EXPORT ? "export" : "live";
let replay = { t: 0, playing: true, speed: Number(params.get("speed") || 1), idx: 0, lastWall: 0 };
let live = { lastT: 0, lastWall: performance.now(), connected: false };
let closingDismissed = false;

const terminalEvents = new Set(["term", "key", "latency", "screen", "rate", "no_frame"]);
const eventOrder = (a, b) => a.t - b.t || terminalEvents.has(a.type) - terminalEvents.has(b.type);

// ── state ──────────────────────────────────────────────────────────────────
function freshState() {
  return {
    t: 0, version: 0,
    run: null, cell: null, conditions: {}, terms: {}, cellsSeen: [],
    running: {},            // cell -> action id running now
    actions: {},            // cell -> action -> {state, t0, t1, slow, n}
    spans: [],              // {cell, action, t0, t1}
    cellSpans: [],          // {cell, t0, t1}
    lat: [], lastLat: new Map(), latByKey: new Map(),
    rates: new Map(), sample: null, lagSeen: false, screen: {},
    keys: [], lastKey: new Map(), keyCount: 0, noFrame: new Map(),
    results: {}, resultCount: 0, score: null, ended: false, endT: null,
  };
}

const keyIdentity = (e) => JSON.stringify([e.cell, e.key_id]);
const actionAt = (cell, t) => S.spans.findLast((span) =>
  span.cell === cell && span.t0 <= t && (span.t1 == null || t < span.t1));

function apply(e) {
  const s = S;
  s.version++;
  switch (e.type) {
    case "run":
      s.run = e;
      break;
    case "cell":
      s.cell = e.cell;
      s.conditions = e.conditions || {};
      if (!s.cellsSeen.includes(e.cell)) s.cellsSeen.push(e.cell);
      s.cellSpans.push({ cell: e.cell, t0: e.t, t1: null });
      s.actions[e.cell] = s.actions[e.cell] || {};
      break;
    case "cell_end": {
      const span = s.cellSpans.findLast((c) => c.cell === e.cell);
      if (span) span.t1 = e.t;
      break;
    }
    case "term":
      s.terms[e.cell] = { cols: e.cols, rows: e.rows };
      break;
    case "action": {
      const acts = (s.actions[e.cell] = s.actions[e.cell] || {});
      if (e.state === "start") {
        acts[e.action] = { cell: e.cell, action: e.action, state: "running", t0: e.t, t1: null, slow: 0, n: 0 };
        s.running[e.cell] = e.action;
        s.spans.push(acts[e.action]);
      } else {
        const a = acts[e.action] || (acts[e.action] = { t0: e.t, slow: 0, n: 0 });
        a.state = "done"; a.t1 = e.t; a.ok = e.ok;
        if (s.running[e.cell] === e.action) delete s.running[e.cell];
      }
      break;
    }
    case "key":
      s.keys.push(e);
      s.lastKey.set(e.cell, e);
      if (s.keys.length > 64) s.keys.splice(0, s.keys.length - 64);
      s.keyCount++;
      break;
    case "latency": {
      s.lat.push(e);
      s.lastLat.set(e.cell, e);
      s.latByKey.set(keyIdentity(e), e);
      const a = actionAt(e.cell, e.key_t);
      if (a) { a.n++; if (e.slow) a.slow++; }
      break;
    }
    case "no_frame":
      s.noFrame.set(e.cell, e.count);
      break;
    case "rate":
      s.rates.set(e.cell, e);
      break;
    case "sample":
      s.sample = e;
      if (e.loop_lag_ms != null) s.lagSeen = true;
      break;
    case "screen":
      s.screen[e.cell] = e;
      break;
    case "result":
      (s.results[e.cell] = s.results[e.cell] || {})[e.action] = e;
      s.resultCount++;
      break;
    case "score":
      s.score = e;
      break;
    case "end":
      s.ended = true; s.endT = e.t;
      break;
  }
}

// ── formatting ─────────────────────────────────────────────────────────────
const fmtMs = (v) => (v == null ? "—" : v < 10 ? v.toFixed(1) : String(Math.round(v)));
function fmtBytes(v) {
  if (v == null) return ["—", "B/s"];
  if (v >= 1e6) return [(v / 1e6).toFixed(v >= 1e7 ? 0 : 1), "MB/s"];
  if (v >= 1e3) return [(v / 1e3).toFixed(v >= 1e4 ? 0 : 1), "kB/s"];
  return [String(Math.round(v)), "B/s"];
}
function fmtClock(t) {
  t = Math.max(0, t || 0);
  const m = Math.floor(t / 60), sec = t - m * 60;
  return `${String(m).padStart(2, "0")}:${sec.toFixed(1).padStart(4, "0")}`;
}
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const latClass = (ms) => (ms == null ? "" : ms < FRAME_MS ? "good" : ms < SLOW_MS ? "warn" : "bad");
function pct(sorted, f) {
  if (!sorted.length) return null;
  return sorted[Math.min(sorted.length, Math.max(1, Math.ceil(f * sorted.length))) - 1];
}

// Condition axes: how each is named and how its values read.
const AXES = {
  cores: { name: "cores", fmt: (v) => String(v), unit: (v) => (v === 1 ? "core" : "cores") },
  cpu_quota: { name: "cpu quota", fmt: (v) => `${v}%`, unit: () => "" },
  disk_mbps: { name: "disk", fmt: (v) => (v ? String(v) : "∞"), unit: (v) => (v ? "MB/s" : "unthrottled") },
  renderer: { name: "renderer", fmt: (v) => (v === "software" ? "SW" : String(v).toUpperCase()), unit: (v) => (v === "software" ? "software" : "") },
  term: { name: "terminal", fmt: (v) => String(v).replace("x", "×"), unit: () => "" },
  conversation: { name: "conversation", fmt: (v) => (v >= 1000 ? `${v / 1000}k` : String(v)), unit: () => "messages" },
  load: { name: "load", fmt: (v) => String(v), unit: () => "subagents" },
};
const axisOf = (k) => AXES[k] || { name: k.replace(/_/g, " "), fmt: (v) => String(v), unit: () => "" };
function condBrief(c) {
  if (!c) return "";
  const parts = [];
  for (const [k, v] of Object.entries(c)) {
    if (k === "cores") parts.push(`${v}c`);
    else if (k === "cpu_quota") parts.push(`${v}%`);
    else if (k === "disk_mbps") parts.push(v ? `${v}MB/s` : "disk∞");
    else if (k === "renderer") parts.push(v === "software" ? "sw" : v);
    else if (k === "conversation") parts.push(`${axisOf(k).fmt(v)}msg`);
    else if (k === "load") parts.push(`L${v}`);
    else parts.push(String(v));
  }
  return parts.join(" · ");
}

// ── svg helpers ────────────────────────────────────────────────────────────
function el(tag, attrs = {}, parent) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (parent) parent.appendChild(n);
  return n;
}
const polar = (cx, cy, r, deg) => {
  const a = (deg * Math.PI) / 180;
  return [cx + r * Math.sin(a), cy - r * Math.cos(a)];
};
function arcPath(cx, cy, r, a0, a1) {
  const [x0, y0] = polar(cx, cy, r, a0), [x1, y1] = polar(cx, cy, r, a1);
  return `M${x0.toFixed(2)},${y0.toFixed(2)} A${r},${r} 0 ${a1 - a0 > 180 ? 1 : 0} 1 ${x1.toFixed(2)},${y1.toFixed(2)}`;
}
function installDefs() {
  const svg = el("svg", { width: 0, height: 0, style: "position:absolute" }, document.body);
  const defs = el("defs", {}, svg);
  const face = el("radialGradient", { id: "face", cx: "50%", cy: "40%", r: "65%" }, defs);
  el("stop", { offset: "0%", "stop-color": "#17212c" }, face);
  el("stop", { offset: "100%", "stop-color": "#090d12" }, face);
  const knob = el("radialGradient", { id: "knob", cx: "35%", cy: "30%", r: "80%" }, defs);
  el("stop", { offset: "0%", "stop-color": "#46525f" }, knob);
  el("stop", { offset: "55%", "stop-color": "#1d252e" }, knob);
  el("stop", { offset: "100%", "stop-color": "#0d1217" }, knob);
}

// ── gauges ─────────────────────────────────────────────────────────────────
class Gauge {
  constructor(host, o) {
    this.o = Object.assign({ min: 0, max: 100, scale: "lin", sweep: 125, zones: [], color: "#4fd6ee" }, o);
    const big = host.classList.contains("big");
    this.cx = 100; this.cy = 100; this.r = 82;
    const svg = el("svg", { viewBox: "0 0 200 210", preserveAspectRatio: "xMidYMid meet" }, host);
    const { cx, cy, r } = this, sw = this.o.sweep;
    el("circle", { class: "face", cx, cy, r: r + 12 }, svg);
    el("path", { class: "track", d: arcPath(cx, cy, r, -sw, sw), "stroke-width": 10 }, svg);
    for (const [a, b, c] of this.o.zones) {
      el("path", { class: "zone", d: arcPath(cx, cy, r + 7, this.angle(a), this.angle(b)), stroke: c, "stroke-width": 3 }, svg);
    }
    this.fill = el("path", { class: "fill", d: arcPath(cx, cy, r, -sw, sw), stroke: this.o.color, "stroke-width": 10 }, svg);
    this.arcLen = (r * 2 * sw * Math.PI) / 180;
    this.fill.style.strokeDasharray = `0 ${this.arcLen}`;
    for (const t of this.o.ticks) {
      const a = this.angle(t);
      const [x0, y0] = polar(cx, cy, r - 9, a), [x1, y1] = polar(cx, cy, r - 18, a);
      el("line", { class: "tick major", x1: x0, y1: y0, x2: x1, y2: y1, "stroke-width": 2 }, svg);
      const [lx, ly] = polar(cx, cy, r - 30, a);
      el("text", { class: "tlabel", x: lx, y: ly }, svg).textContent = this.o.tickLabel ? this.o.tickLabel(t) : t;
    }
    this.markers = {};
    for (const m of this.o.markers || []) {
      const g = el("g", { class: "marker-g" }, svg);
      el("path", { class: `marker ${m}`, d: `M${cx},${cy - r - 4} l-6,-11 h12 z` }, g);
      g.style.transformOrigin = `${cx}px ${cy}px`;
      g.style.transformBox = "view-box";
      g.style.display = "none";
      this.markers[m] = g;
    }
    this.needleG = el("g", { class: "needle-g" }, svg);
    this.needleG.style.transformOrigin = `${cx}px ${cy}px`;
    this.needleG.style.transformBox = "view-box";
    el("path", { class: "needle", d: `M${cx - 3.5},${cy} L${cx - 0.8},${cy - r + 8} L${cx + 0.8},${cy - r + 8} L${cx + 3.5},${cy} Z` }, this.needleG);
    el("circle", { class: "hub", cx, cy, r: 9 }, svg);
    this.label = el("text", { class: "glabel", x: cx, y: cy + 106 }, svg);
    this.label.textContent = this.o.label;
    this.value = el("text", { class: "value", x: cx, y: cy + (big ? 58 : 54) }, svg);
    this.unit = el("text", { class: "unit", x: cx, y: cy + (big ? 76 : 72) }, svg);
    this.host = host;
    this.last = null;
    this.set(null);
  }
  frac(v) {
    const { min, max, scale } = this.o;
    let f;
    if (scale === "log") f = (Math.log(Math.max(v, min)) - Math.log(min)) / (Math.log(max) - Math.log(min));
    else if (scale === "sqrt") f = Math.sqrt(Math.max(0, v - min) / (max - min));
    else f = (v - min) / (max - min);
    return Math.min(1, Math.max(0, f));
  }
  angle(v) { return -this.o.sweep + 2 * this.o.sweep * this.frac(v); }
  set(v, marks = {}, text, unit) {
    const key = JSON.stringify([v, marks, text, unit]);
    if (key === this.last) return;
    this.last = key;
    const off = v == null;
    this.host.classList.toggle("off", off && !!this.o.offWhenNull);
    const f = off ? 0 : this.frac(v);
    this.needleG.style.transform = `rotate(${this.angle(off ? this.o.min : v)}deg)`;
    this.fill.style.strokeDasharray = `${(f * this.arcLen).toFixed(2)} ${this.arcLen}`;
    if (this.o.colorOf) this.fill.setAttribute("stroke", this.o.colorOf(v));
    for (const [m, g] of Object.entries(this.markers)) {
      const mv = marks[m];
      g.style.display = mv == null ? "none" : "";
      if (mv != null) g.style.transform = `rotate(${this.angle(mv)}deg)`;
    }
    this.value.textContent = text != null ? text : off ? "—" : this.o.fmt ? this.o.fmt(v) : String(v);
    this.unit.textContent = unit != null ? unit : this.o.unit || "";
  }
}

const latColor = (v) => (v == null ? "#4fd6ee" : v < FRAME_MS ? "#5ee69a" : v < SLOW_MS ? "#ffb547" : "#ff5469");
let G = {};
let latSide = null;
function buildGauges() {
  G.latency = new Gauge($("g-latency"), {
    label: "last key → frame", min: 0, max: 200, scale: "sqrt", unit: "ms",
    ticks: [0, 5, 10, 20, 50, 100, 200], zones: [[0, FRAME_MS, "#5ee69a"], [FRAME_MS, SLOW_MS, "#ffb547"], [SLOW_MS, 200, "#ff5469"]],
    markers: ["p50", "p95"], fmt: fmtMs, colorOf: latColor,
  });
  latSide = document.createElement("div");
  latSide.className = "lat-side";
  $("g-latency").appendChild(latSide);
  G.fps = new Gauge($("g-fps"), { label: "frames / s", min: 0, max: 120, ticks: [0, 30, 60, 90, 120], unit: "fps",
    zones: [[0, 30, "#ff5469"], [30, 55, "#ffb547"], [55, 120, "#5ee69a"]], fmt: (v) => String(Math.round(v)), color: "#a58bff" });
  G.bps = new Gauge($("g-bps"), { label: "bytes / s from js", min: 100, max: 1e7, scale: "log", ticks: [100, 1e3, 1e4, 1e5, 1e6, 1e7],
    tickLabel: (t) => ({ 100: "100", 1000: "1k", 10000: "10k", 100000: "100k", 1000000: "1M", 10000000: "10M" }[t]), color: "#4fd6ee" });
  G.cpu = new Gauge($("g-cpu"), { label: "js main thread", min: 0, max: 100, ticks: [0, 25, 50, 75, 100], unit: "% cpu",
    zones: [[0, 60, "#5ee69a"], [60, 85, "#ffb547"], [85, 100, "#ff5469"]], fmt: (v) => String(Math.round(v)), color: "#ffb547" });
  G.lag = new Gauge($("g-lag"), { label: "event-loop lag", min: 0, max: 100, scale: "sqrt", ticks: [0, 5, 20, 50, 100], unit: "ms",
    zones: [[0, 5, "#5ee69a"], [5, 20, "#ffb547"], [20, 100, "#ff5469"]], fmt: fmtMs, color: "#5ee69a", offWhenNull: true });
}

// ── condition dials ────────────────────────────────────────────────────────
class Dial {
  constructor(host, axis, values) {
    this.axis = axis; this.values = values.slice();
    this.host = host;
    this.build();
  }
  build() {
    this.host.innerHTML = "";
    const svg = el("svg", { viewBox: "0 0 160 146", preserveAspectRatio: "xMidYMid meet" }, this.host);
    const cx = 80, cy = 60, n = this.values.length;
    this.sweep = n <= 1 ? 0 : Math.min(135, 40 * (n - 1));
    el("text", { class: "dname", x: cx, y: 120 }, svg).textContent = axisOf(this.axis).name;
    el("circle", { class: "ring", cx, cy, r: 40 }, svg);
    this.dets = []; this.labels = [];
    this.values.forEach((v, i) => {
      const a = this.angleOf(i);
      const [dx, dy] = polar(cx, cy, 40, a);
      this.dets.push(el("circle", { class: "det", cx: dx, cy: dy, r: 3.2 }, svg));
      const [lx, ly] = polar(cx, cy, 53, a);
      const t = el("text", { class: "dlabel", x: lx, y: ly }, svg);
      t.textContent = axisOf(this.axis).fmt(v);
      this.labels.push(t);
    });
    el("circle", { class: "knob", cx, cy, r: 29 }, svg);
    for (let i = 0; i < 24; i++) {
      const [x0, y0] = polar(cx, cy, 25, i * 15), [x1, y1] = polar(cx, cy, 29, i * 15);
      el("line", { class: "grip", x1: x0, y1: y0, x2: x1, y2: y1 }, svg);
    }
    this.pointerG = el("g", { class: "pointer-g" }, svg);
    this.pointerG.style.transformOrigin = `${cx}px ${cy}px`;
    this.pointerG.style.transformBox = "view-box";
    el("line", { class: "pointer", x1: cx, y1: cy - 8, x2: cx, y2: cy - 24 }, this.pointerG);
    this.vtext = el("text", { class: "dvalue", x: cx, y: 140 }, svg);
    this.cur = undefined;
  }
  angleOf(i) {
    const n = this.values.length;
    return n <= 1 ? 0 : -this.sweep + (2 * this.sweep * i) / (n - 1);
  }
  set(v) {
    if (v === this.cur) return;
    let i = this.values.findIndex((x) => x === v);
    if (i < 0 && v !== undefined) { this.values.push(v); this.build(); i = this.values.length - 1; }
    this.cur = v;
    this.dets.forEach((d, j) => d.classList.toggle("on", j === i));
    this.labels.forEach((d, j) => d.classList.toggle("on", j === i));
    this.pointerG.style.transform = `rotate(${i < 0 ? 0 : this.angleOf(i)}deg)`;
    const ax = axisOf(this.axis);
    this.vtext.textContent = v === undefined ? "—" : `${ax.fmt(v)} ${ax.unit(v)}`.trim();
  }
}
let dials = {};
let dialsFor = null;
function buildDials() {
  const host = $("dials");
  const axes = (S.run && S.run.axes) || {};
  const names = Object.keys(axes).length ? Object.keys(axes) : Object.keys(S.conditions);
  const sig = JSON.stringify([names, axes]);
  if (sig === dialsFor) return;
  dialsFor = sig;
  host.innerHTML = "";
  dials = {};
  for (const name of names) {
    const d = document.createElement("div");
    d.className = "dial";
    host.appendChild(d);
    dials[name] = new Dial(d, name, axes[name] || []);
  }
}

// ── keyboard ───────────────────────────────────────────────────────────────
const U = 35, GAP = 5;
const MAIN = [
  [["Escape", "Esc"], ["F1"], ["F2"], ["F3"], ["F4"], ["F5"], ["F6"], ["F7"], ["F8"], ["F9"], ["F10"], ["F11"], ["F12"], ["", "", 2]],
  [["`"], ["1"], ["2"], ["3"], ["4"], ["5"], ["6"], ["7"], ["8"], ["9"], ["0"], ["-"], ["="], ["Backspace", "⌫ Back", 2]],
  [["Tab", "Tab", 1.5], ["q"], ["w"], ["e"], ["r"], ["t"], ["y"], ["u"], ["i"], ["o"], ["p"], ["["], ["]"], ["\\", "\\", 1.5]],
  [["CapsLock", "Caps", 1.75], ["a"], ["s"], ["d"], ["f"], ["g"], ["h"], ["j"], ["k"], ["l"], [";"], ["'"], ["Enter", "Enter ⏎", 2.25]],
  [["Shift", "Shift", 2.25], ["z"], ["x"], ["c"], ["v"], ["b"], ["n"], ["m"], [","], ["."], ["/"], ["Shift", "Shift", 2.75]],
  [["Ctrl", "Ctrl", 1.25], ["Super", "Super", 1.25], ["Alt", "Alt", 1.25], ["Space", "", 6.25], ["Alt", "Alt", 1.25],
   ["Super", "Super", 1.25], ["Menu", "Menu", 1.25], ["Ctrl", "Ctrl", 1.25]],
];
const NAV = [
  [["", "PrtSc"], ["", "ScrLk"], ["", "Pause"]],
  [["Insert", "Ins"], ["Home", "Home"], ["PageUp", "PgUp"]],
  [["Delete", "Del"], ["End", "End"], ["PageDown", "PgDn"]],
  [null],
  [null, ["Up", "↑"], null],
  [["Left", "←"], ["Down", "↓"], ["Right", "→"]],
];
const MODKEY = { ctrl: "Ctrl", shift: "Shift", alt: "Alt", super: "Super" };
const KEYCAP = { Space: "␣", Enter: "⏎", Escape: "Esc", Backspace: "⌫", Tab: "⇥", Up: "↑", Down: "↓", Left: "←", Right: "→",
  PageUp: "PgUp", PageDown: "PgDn", ctrl: "Ctrl", shift: "Shift", alt: "Alt", super: "Super" };
let keyEls = new Map();
let keyGlow = new Map();
function buildKeyboard() {
  const host = $("kbd");
  const block = (rows) => {
    const b = document.createElement("div");
    b.className = "block";
    rows.forEach((row, ri) => {
      const r = document.createElement("div");
      r.className = "row";
      for (const k of row) {
        const d = document.createElement("div");
        if (!k) { d.style.width = `${U}px`; d.style.visibility = "hidden"; r.appendChild(d); continue; }
        const [id, label, w = 1] = k;
        d.className = "key" + (MODKEY[id.toLowerCase()] ? " mod" : "");
        d.style.width = `${w * U + (w - 1) * GAP}px`;
        if (!id && !label) { d.style.visibility = "hidden"; }
        d.innerHTML = label != null ? (label.length > 3 ? `<small>${esc(label)}</small>` : esc(label)) : esc(id.toUpperCase());
        if (id) {
          if (!keyEls.has(id)) keyEls.set(id, []);
          keyEls.get(id).push(d);
        }
        r.appendChild(d);
      }
      b.appendChild(r);
      if (ri === 0) { const g = document.createElement("div"); g.className = "gap"; b.appendChild(g); }
    });
    return b;
  };
  host.appendChild(block(MAIN));
  host.appendChild(block(NAV));
}
const keyIds = (k) => [k.key, ...k.mods.map((m) => MODKEY[m])];
function capsOf(k) {
  return [...k.mods.map((m) => ({ t: KEYCAP[m], mod: true })), { t: KEYCAP[k.key] || (k.key.length === 1 ? k.key.toUpperCase() : k.key), mod: !!MODKEY[k.key.toLowerCase()] }];
}
function renderKeys(now) {
  const glow = new Map();
  for (let i = S.keys.length - 1; i >= 0 && i >= S.keys.length - 12; i--) {
    const k = S.keys[i];
    const age = now - k.t;
    if (age < 0) continue;
    const g = age < 0.12 ? 1 : Math.max(0, 1 - (age - 0.12) / 0.55);
    if (g <= 0) continue;
    for (const id of keyIds(k)) glow.set(id, Math.max(glow.get(id) || 0, g));
  }
  for (const [id, els] of keyEls) {
    const g = glow.get(id) || 0;
    if ((keyGlow.get(id) || 0) === g) continue;
    keyGlow.set(id, g);
    for (const d of els) { d.style.setProperty("--glow", g.toFixed(3)); d.classList.toggle("lit", g > 0.04); }
  }
}

// ── terminal screen ────────────────────────────────────────────────────────
let screenShown = null, screenFit = null, charRatio = 0.6;
let shotReady = null;
function measureChar() {
  const probe = document.createElement("span");
  probe.style.cssText = "position:absolute;visibility:hidden;white-space:pre;font-size:100px";
  probe.style.fontFamily = getComputedStyle($("screen")).fontFamily;
  probe.textContent = "M".repeat(50);
  document.body.appendChild(probe);
  charRatio = probe.getBoundingClientRect().width / (50 * 100);
  probe.remove();
}
function renderScreen() {
  const scr = S.cell && S.screen[S.cell];
  const term = (S.cell && S.terms[S.cell]) || {};
  $("term-meta").textContent = S.cell ? `${term.cols || "?"}×${term.rows || "?"} · ${S.cell}` : "";
  if (scr === screenShown) return;
  screenShown = scr;
  shotReady = null;
  const pre = $("screen"), img = $("shot");
  if (!scr) { pre.textContent = ""; pre.hidden = false; img.hidden = true; return; }
  if (scr.url) {
    img.src = scr.url;
    img.hidden = false;
    pre.hidden = true;
    const ready = img.decode().catch(() => {
      if (shotReady !== ready) return;
      img.hidden = true;
      pre.hidden = false;
      pre.textContent = "Screenshot unavailable";
    });
    shotReady = ready;
    return;
  }
  img.hidden = true; pre.hidden = false;
  const lines = scr.text.split("\n");
  const cols = term.cols || Math.max(...lines.map((l) => l.length)), rows = term.rows || lines.length;
  const fitKey = `${cols}x${rows}`;
  if (fitKey !== screenFit) {
    screenFit = fitKey;
    const box = $("screen-box");
    const w = box.clientWidth - 16, h = box.clientHeight - 16;
    pre.style.fontSize = `${Math.min(w / (cols * charRatio), h / (rows * 1.2)).toFixed(2)}px`;
  }
  pre.innerHTML = lines.map((l, i) => {
    const t = l.trimStart();
    let cls = "";
    if (t.startsWith("›")) cls = "you";
    else if (t.startsWith("❯") || t.startsWith("(reverse")) cls = "prompt";
    else if (/^─+$/.test(l.trim())) cls = "rule";
    else if (i === lines.length - 1) cls = "status";
    return cls ? `<span class="${cls}">${esc(l)}</span>` : esc(l);
  }).join("\n");
}

// ── strip chart ────────────────────────────────────────────────────────────
let stripWindow = 120;
function renderStrip(now) {
  const cv = $("strip");
  const fit = parseFloat(getComputedStyle($("stage")).getPropertyValue("--fit")) || 1;
  const dpr = (window.devicePixelRatio || 1) * fit;
  const W = cv.clientWidth, H = cv.clientHeight;
  if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) {
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
  }
  const c = cv.getContext("2d");
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.clearRect(0, 0, W, H);
  const L = 46, R = 14, T = 22, B = 20, w = W - L - R, h = H - T - B;
  const end = S.ended ? Math.min(now, S.endT) : now;
  let t1, t0;
  if (stripWindow === 0) { t0 = 0; t1 = Math.max(end, 10); }
  else { t1 = Math.max(end, stripWindow); t0 = t1 - stripWindow; }
  const X = (t) => L + ((t - t0) / (t1 - t0)) * w;
  const MAXY = 200;
  const Y = (ms) => T + h - Math.sqrt(Math.min(ms, MAXY) / MAXY) * h;
  c.font = "600 11px 'JetBrains Mono', 'DejaVu Sans Mono', monospace";
  c.textBaseline = "middle";

  // action bands
  let band = 0;
  const label = (id) => { const a = S.run && S.run.actions.find((x) => x.id === id); return a ? a.label : id; };
  for (const sp of S.spans) {
    const a1 = sp.t1 == null ? end : sp.t1;
    if (a1 < t0 || sp.t0 > t1) { band++; continue; }
    const x0 = Math.max(L, X(sp.t0)), x1 = Math.min(L + w, X(a1));
    const running = sp.t1 == null;
    c.fillStyle = running ? "rgba(79,214,238,0.10)" : band % 2 ? "rgba(255,255,255,0.035)" : "rgba(255,255,255,0.065)";
    c.fillRect(x0, T, x1 - x0, h);
    const st = sp;
    const slow = st && st.slow;
    const text = (slow ? "⚑ " : "") + label(sp.action);
    c.fillStyle = slow ? "#ff5469" : running ? "#4fd6ee" : "#6f7f90";
    c.font = "600 11px Inter, 'Noto Sans', 'DejaVu Sans', sans-serif";
    let shown = text;
    while (shown.length > 1 && c.measureText(shown).width > x1 - x0 - 6) shown = shown.slice(0, -1);
    if (x1 - x0 > 18) c.fillText(shown.length < text.length ? shown.slice(0, -1) + "…" : shown, x0 + 4, T - 9);
    band++;
  }
  c.font = "600 11px 'JetBrains Mono', 'DejaVu Sans Mono', monospace";

  // grid
  for (const g of [5, 10, FRAME_MS, 50, 100, 200]) {
    const y = Y(g);
    c.strokeStyle = g === FRAME_MS ? "rgba(94,230,154,0.35)" : "rgba(255,255,255,0.07)";
    c.setLineDash(g === FRAME_MS ? [2, 4] : []);
    c.beginPath(); c.moveTo(L, y); c.lineTo(L + w, y); c.stroke();
    c.fillStyle = g === FRAME_MS ? "#5ee69a" : "#5b6b7c";
    c.textAlign = "right";
    c.fillText(g === FRAME_MS ? "16.7" : String(g), L - 6, y);
  }
  c.setLineDash([6, 4]);
  c.strokeStyle = "rgba(255,84,105,0.7)";
  const ys = Y(SLOW_MS);
  c.beginPath(); c.moveTo(L, ys); c.lineTo(L + w, ys); c.stroke();
  c.setLineDash([]);
  c.fillStyle = "#ff5469"; c.textAlign = "right";
  c.fillText(`slow ≥ ${SLOW_MS} ms`, L + w - 4, ys - 9);
  c.textAlign = "left";

  // time axis
  const step = [5, 10, 15, 30, 60, 120, 300].find((s) => (t1 - t0) / s <= 10) || 600;
  c.fillStyle = "#5b6b7c";
  for (let t = Math.ceil(t0 / step) * step; t <= t1; t += step) {
    c.fillText(fmtClock(t).replace(/\.\d$/, ""), X(t) - 16, H - 8);
  }
  // cell boundaries
  for (const cs of S.cellSpans) {
    if (cs.t0 < t0 || cs.t0 > t1) continue;
    const x = X(cs.t0);
    c.strokeStyle = "rgba(165,139,255,0.6)"; c.lineWidth = 1.5;
    c.beginPath(); c.moveTo(x, T); c.lineTo(x, T + h); c.stroke();
    c.fillStyle = "#a58bff"; c.font = "700 12px 'JetBrains Mono', monospace";
    c.fillText(cs.cell, x + 4, T + h - 9);
    c.font = "600 11px 'JetBrains Mono', 'DejaVu Sans Mono', monospace";
  }
  c.lineWidth = 1;

  // p50 / p95 trends, then points
  const vis = [];
  for (let i = S.lat.length - 1; i >= 0; i--) {
    const e = S.lat[i];
    if (e.key_t < t0 - 1) break;
    if (e.key_t <= t1) vis.push(e);
  }
  vis.reverse();
  for (const [field, color] of [["p50", "rgba(79,214,238,0.55)"], ["p95", "rgba(255,181,71,0.75)"]]) {
    c.strokeStyle = color; c.lineWidth = 1.6; c.beginPath();
    let prev = null;
    for (const e of vis) {
      const x = X(e.key_t), y = Y(e[field]);
      if (!prev || prev.cell !== e.cell) c.moveTo(x, y); else c.lineTo(x, y);
      prev = e;
    }
    c.stroke();
  }
  c.lineWidth = 1;
  for (const e of vis) {
    const x = X(e.key_t), y = Y(e.ms);
    if (e.slow) {
      c.fillStyle = "#ff5469"; c.shadowColor = "#ff5469"; c.shadowBlur = 10;
      c.beginPath(); c.arc(x, y, 4.2, 0, 7); c.fill();
      c.shadowBlur = 0;
      c.beginPath(); c.moveTo(x, T + 1); c.lineTo(x - 4.5, T + 9); c.lineTo(x + 4.5, T + 9); c.fill();
      c.fillStyle = "#ffb0ba"; c.fillText(String(Math.round(e.ms)), x + 6, Math.max(T + 8, y - 8));
    } else {
      c.fillStyle = e.ms < FRAME_MS ? "#5ee69a" : "#ffb547";
      c.beginPath(); c.arc(x, y, 2.4, 0, 7); c.fill();
    }
  }
  // now
  if (!S.ended || now < S.endT) {
    const x = X(end);
    c.strokeStyle = "rgba(255,255,255,0.35)";
    c.beginPath(); c.moveTo(x, T); c.lineTo(x, T + h); c.stroke();
  }
  const slow = S.lat.reduce((n, e) => n + (e.slow ? 1 : 0), 0);
  const noFrame = Array.from(S.noFrame.values()).reduce((sum, count) => sum + count, 0);
  $("strip-meta").textContent = `${S.lat.length} keys · ${slow} slow` + (noFrame ? ` · ${noFrame} without a frame` : "");
}

// ── panels drawn when the state changes ────────────────────────────────────
function renderActions() {
  const host = $("actions");
  const acts = (S.run && S.run.actions) || [];
  const st = (S.cell && S.actions[S.cell]) || {};
  const res = (S.cell && S.results[S.cell]) || {};
  let done = 0;
  host.innerHTML = acts.map((a, i) => {
    const s = st[a.id];
    const r = res[a.id];
    const cls = s ? s.state : "";
    if (cls === "done") done++;
    const icon = cls === "running" ? "▶" : cls === "done" ? (s.ok === false ? "✗" : "✓") : String(i + 1);
    const ms = r ? `<span class="ms ${latClass(r.p95_ms)}" style="color:var(--${{ good: "green", warn: "amber", bad: "red" }[latClass(r.p95_ms)]})">${fmtMs(r.p95_ms)}</span>` : "<span></span>";
    const flag = s && s.slow ? `<span class="flag">⚑${s.slow}</span>` : "";
    return `<li class="${cls}"><span class="st">${icon}</span><span>${esc(a.label)}${flag}</span>${ms}</li>`;
  }).join("");
  $("actions-meta").textContent = S.cell ? `${S.cell} · ${done}/${acts.length} done · p95 ms` : "";
}
function renderResults() {
  const acts = (S.run && S.run.actions) || [];
  const plan = (S.run && S.run.cells && S.run.cells.length) ? S.run.cells : S.cellsSeen.map((c) => ({ cell: c }));
  const conds = Object.fromEntries(plan.map((c) => [c.cell, c.conditions]));
  let html = `<thead><tr><th class="cellh">cell</th>${acts.map((a) => `<th title="${esc(a.label)}">${esc(a.label)}</th>`).join("")}</tr></thead><tbody>`;
  for (const p of plan) {
    const r = S.results[p.cell] || {};
    const run = S.running[p.cell];
    html += `<tr class="${p.cell === S.cell && !S.ended ? "current" : ""}"><td class="cellc">${esc(p.cell)}<small>${esc(condBrief(conds[p.cell]))}</small></td>`;
    for (const a of acts) {
      const v = r[a.id];
      if (v) html += `<td class="${latClass(v.p95_ms)}">${fmtMs(v.p95_ms)}</td>`;
      else if (run === a.id) html += `<td class="run">…</td>`;
      else html += "<td>·</td>";
    }
    html += "</tr>";
  }
  $("results").innerHTML = html + "</tbody>";
}
function renderScore() {
  const host = $("score");
  const sc = S.score;
  if (!sc || sc.overall == null) {
    host.innerHTML = `<div class="wait">The rig's scorecard appears here: a mark per group of actions and one overall score.</div>`;
    $("score-meta").textContent = "";
    return;
  }
  const max = Math.max(1, ...sc.groups.map((g) => g.mark || 0)) * 1.12;
  host.innerHTML = `<div class="overall">${sc.overall}<small>${esc(sc.unit || "marks")}</small></div>` +
    sc.groups.map((g) => `<div class="grp"><span>${esc(g.label)}</span><div class="bar"><i style="width:${(100 * (g.mark || 0)) / max}%"></i></div><b>${g.mark ?? "—"}</b></div>`).join("");
  $("score-meta").textContent = S.ended ? "final" : "provisional";
}
function renderDials() {
  buildDials();
  for (const [name, d] of Object.entries(dials)) d.set(S.conditions[name]);
  $("cell-name").textContent = S.cell ? `${S.cell} · ${condBrief(S.conditions)}` : "";
}
function allLatencyStats() {
  const v = S.lat.map((e) => e.ms).sort((a, b) => a - b);
  return { p50: pct(v, 0.5), p95: pct(v, 0.95), slow: S.lat.filter((e) => e.slow).length, n: v.length };
}
function renderClosing(now) {
  const box = $("closing");
  const show = S.ended && now >= S.endT + CLOSING_DELAY && !closingDismissed;
  if (!show) { box.hidden = true; return; }
  if (!box.hidden && box.dataset.v === String(S.version)) return;
  box.dataset.v = String(S.version);
  box.hidden = false;
  const st = allLatencyStats();
  const sc = S.score;
  const cells = (S.run && S.run.cells && S.run.cells.length) || S.cellsSeen.length;
  const max = sc ? Math.max(1, ...sc.groups.map((g) => g.mark || 0)) * 1.12 : 1;
  const head = sc && sc.overall != null
    ? `<div class="big">${sc.overall}</div><div class="unit">overall ${esc(sc.unit || "marks")}</div>
       <div class="groups" style="--n:${sc.groups.length}">${sc.groups.map((g) => `<div class="g"><div class="gl">${esc(g.label)}</div><div class="gm">${g.mark ?? "—"}</div><div class="bar"><i style="width:${(100 * (g.mark || 0)) / max}%"></i></div></div>`).join("")}</div>`
    : `<div class="big">${fmtMs(st.p95)}</div><div class="unit">p95 ms key to frame</div><div class="groups"></div>`;
  box.innerHTML = `<div class="card"><div class="k">js eval rig · ${esc((S.run && S.run.run) || "run")} · scorecard</div>${head}
    <div class="stats"><div><b>${st.n}</b>keys</div><div><b class="p50">${fmtMs(st.p50)} ms</b>median</div><div><b class="p95">${fmtMs(st.p95)} ms</b>95th percentile</div>
    <div><b class="slow">${st.slow}</b>slow ≥ ${SLOW_MS} ms</div><div><b>${cells}</b>cells</div><div><b>${fmtClock(S.endT).replace(/\.\d$/, "")}</b>duration</div></div>
    <div class="foot">${esc(INFO.run_dir || "")}</div></div>`;
}

// ── frame ──────────────────────────────────────────────────────────────────
let drawnVersion = -1;
let INFO = {};
function render(now) {
  if (drawnVersion !== S.version) {
    drawnVersion = S.version;
    renderActions(); renderResults(); renderScore(); renderDials();
    const run = S.run;
    $("run-id").textContent = run ? run.run : "waiting for a run…";
    const nc = run ? run.cells.length : 0, na = run ? run.actions.length : 0;
    $("run-sub").textContent = run ? `${nc} cells × ${na} actions · slow ≥ ${SLOW_MS} ms` : INFO.run_dir || "";
    $("key-count").textContent = S.keyCount ? `${S.keyCount} pressed` : "";
    const total = nc * na;
    $("progress-bar").style.width = `${total ? (100 * Math.min(S.resultCount, total)) / total : 0}%`;
    const ci = run ? run.cells.findIndex((c) => c.cell === S.cell) + 1 : 0;
    const st = (S.cell && S.actions[S.cell]) || {};
    const ai = Object.keys(st).length;
    $("clock-sub").textContent = S.cell ? `cell ${ci}/${nc} · action ${ai}/${na}` : "";
    const k = S.keys[S.keys.length - 1];
    const action = k && actionAt(k.cell, k.t);
    const label = action && S.run && S.run.actions.find((a) => a.id === action.action)?.label;
    $("chord").innerHTML = k ? capsOf(k).map((c) => `<span class="cap${c.mod ? " mod" : ""}">${esc(c.t)}</span>`).join('<span class="plus">+</span>') + (label ? `<span class="what">${esc(label)}</span>` : "") : "";
    $("trail").innerHTML = S.keys.slice(-30).map((e) => {
      const lat = S.latByKey.get(keyIdentity(e));
      return `<span class="${lat && lat.slow ? "slow" : ""}">${esc(capsOf(e).map((c) => c.t).join("+"))}</span>`;
    }).join("");
    const lastKey = S.lastKey.get(S.cell);
    const stats = S.lastLat.get(S.cell);
    const latency = lastKey && S.latByKey.get(keyIdentity(lastKey));
    G.latency.set(latency?.ms, stats ? { p50: stats.p50, p95: stats.p95 } : {});
    latSide.innerHTML = lastKey
      ? `<div><span>key</span><b>${esc([...lastKey.mods, lastKey.key].join("+"))}</b></div>`
      : `<div><span>waiting for a key</span><b>—</b></div>`;
    if (stats) {
      latSide.insertAdjacentHTML("beforeend",
        `<div class="p50"><span>median</span><b>${fmtMs(stats.p50)}<i>ms</i></b></div>
         <div class="p95"><span>95th</span><b>${fmtMs(stats.p95)}<i>ms</i></b></div><div><span>keys this cell</span><b>${stats.n}</b></div>`);
    }
  }
  renderScreen();
  const rate = S.rates.get(S.cell);
  G.fps.set(rate ? rate.fps : null);
  const [bv, bu] = fmtBytes(rate ? rate.bps : null);
  G.bps.set(rate ? Math.max(rate.bps, 100) : null, {}, bv, bu);
  const smp = S.sample;
  G.cpu.set(smp && smp.cpu != null ? smp.cpu * 100 : null);
  G.lag.set(smp && smp.loop_lag_ms != null ? smp.loop_lag_ms : null, {}, S.lagSeen ? undefined : "—", S.lagSeen ? undefined : "not reported");
  renderKeys(now);
  renderStrip(now);
  $("elapsed").textContent = fmtClock(S.ended ? Math.min(now, S.endT) : now);
  const badge = $("badge");
  if (mode === "live") {
    badge.className = "badge " + (S.ended ? "ended" : live.connected ? "live" : "");
    badge.textContent = S.ended ? "RUN ENDED" : live.connected ? "LIVE" : "OFFLINE";
  } else {
    badge.className = "badge replay";
    badge.textContent = `REPLAY ×${replay.speed}`;
  }
  renderClosing(now);
}

// ── replay ─────────────────────────────────────────────────────────────────
function duration() { return ALL.at(-1)?.t ?? 0; }
function resetState() {
  S = freshState();
  replay.idx = 0;
  drawnVersion = -1;
}
function seek(t) {
  if (t < S.t) resetState();
  while (replay.idx < ALL.length && ALL[replay.idx].t <= t) apply(ALL[replay.idx++]);
  S.t = t;
}
function setMode(m) {
  mode = m;
  $("btn-live").classList.toggle("on", m === "live");
  $("btn-replay").classList.toggle("on", m === "replay");
  closingDismissed = false;
  resetState();
  if (m === "replay") {
    replay.t = 0; replay.playing = true; replay.lastWall = performance.now();
  } else {
    seek(duration());
  }
  $("btn-play").textContent = replay.playing ? "❚❚" : "▶";
}

function liveNow() {
  const ahead = Math.min(1.5, (performance.now() - live.lastWall) / 1000);
  return live.lastT + (S.ended ? 0 : ahead);
}

function tick(wall) {
  let now;
  if (mode === "replay") {
    if (replay.playing) replay.t += ((wall - replay.lastWall) / 1000) * replay.speed;
    replay.lastWall = wall;
    const d = duration();
    if (replay.t >= d) replay.t = d;
    seek(replay.t);
    now = replay.t;
    $("scrub").value = d ? String(Math.round((1000 * replay.t) / d)) : "0";
  } else {
    now = liveNow();
    $("scrub").value = "1000";
  }
  render(now);
  requestAnimationFrame(tick);
}

// Each poll that finishes a cell publishes a new estimate of when its gauges settle.
function appendEvents(batch) {
  const finalRates = new Map();
  for (const e of batch) {
    if (e.type === "rate" && e.final) finalRates.set(e.cell, e);
  }
  const before = ALL.length;
  if (finalRates.size) {
    ALL = ALL.filter((e) => !(e.type === "rate" && e.final && finalRates.has(e.cell)));
  }
  let rebuild = ALL.length !== before;
  for (const e of batch) {
    if (e.type === "rate" && e.final && finalRates.get(e.cell) !== e) continue;
    if (ALL.length && eventOrder(e, ALL.at(-1)) < 0) rebuild = true;
    ALL.push(e);
  }
  if (rebuild) ALL.sort(eventOrder);
  return rebuild;
}

function connect() {
  const es = new EventSource("/events");
  es.onopen = () => { live.connected = true; };
  es.onerror = () => { live.connected = false; };
  es.onmessage = (msg) => {
    const batch = JSON.parse(msg.data);
    if (!batch.length) return;
    const seekTime = S.t;
    const late = appendEvents(batch);
    if (late) resetState();
    if (mode === "live") seek(duration());
    else if (late) seek(seekTime);
    live.lastT = Math.max(live.lastT, duration());
    live.lastWall = performance.now();
  };
}
async function refreshInfo() {
  try {
    INFO = await (await fetch("/api/info")).json();
    SLOW_MS = INFO.slow_ms || SLOW_MS;
    $("video-link").hidden = !INFO.video;
    if (INFO.video) $("video-link").href = INFO.video;
  } catch (_) { /* the server is gone; the page keeps what it has */ }
}

function fit() {
  const f = EXPORT ? 1 : Math.min(innerWidth / 1920, innerHeight / 1080);
  $("stage").style.setProperty("--fit", String(f));
  screenFit = null; screenShown = null;
}

async function main() {
  fit();
  addEventListener("resize", fit);
  installDefs();
  S = freshState();
  await refreshInfo();
  buildGauges();
  buildKeyboard();
  await document.fonts.ready;
  measureChar();
  if (EXPORT) {
    document.body.classList.add("export");
    const data = await (await fetch("/api/events")).json();
    appendEvents(data.events);
    mode = "replay";
    replay.speed = Number(params.get("speed") || 1);
    window.evaldash = {
      duration: duration(),
      ended: !!data.info.ended,
      async renderAt(t) {
        seek(t);
        render(t);
        await shotReady;
        await document.fonts.ready;
      },
    };
    window.evaldashReady = true;
    return;
  }
  $("btn-live").onclick = () => setMode("live");
  $("btn-replay").onclick = () => setMode("replay");
  $("btn-play").onclick = () => {
    if (mode !== "replay") setMode("replay");
    else replay.playing = !replay.playing;
    if (mode === "replay" && replay.t >= duration()) { replay.t = 0; closingDismissed = false; }
    $("btn-play").textContent = replay.playing ? "❚❚" : "▶";
  };
  $("speed").value = String(replay.speed);
  $("speed").onchange = (e) => { replay.speed = Number(e.target.value); };
  $("scrub").oninput = (e) => {
    if (mode !== "replay") { setMode("replay"); replay.playing = false; }
    replay.t = (Number(e.target.value) / 1000) * duration();
    closingDismissed = false;
  };
  for (const b of document.querySelectorAll("#strip-window button")) {
    b.onclick = () => {
      stripWindow = Number(b.dataset.w);
      for (const o of document.querySelectorAll("#strip-window button")) o.classList.toggle("on", o === b);
    };
  }
  $("closing").onclick = () => { closingDismissed = true; $("closing").hidden = true; };
  addEventListener("keydown", (e) => { if (e.key === " " && e.target === document.body) { e.preventDefault(); $("btn-play").click(); } });
  connect();
  setInterval(refreshInfo, 2000);
  requestAnimationFrame((w) => { replay.lastWall = w; tick(w); });
}
main();
