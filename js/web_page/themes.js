// A theme is one small file of `fset NAME VALUE` lines. The page's own name the colours;
// js's terminal themes name a palette, and js's etc/fset says which part takes which slot.
import { lumi, mixc } from './world.js';
const read = (text) => Object.fromEntries([...text.matchAll(/^fset (\w+) (.+)$/gm)].map(([, k, v]) => [k, v.trim()]));
const rgb = (v) => /^#[0-9a-f]{6}$/i.test(v) ? [1, 3, 5].map((i) => parseInt(v.slice(i, i + 2), 16)) : null;
const ratio = (a, b) => {
  const [x, y] = [lumi(...a), lumi(...b)];
  return (Math.max(x, y) + .05) / (Math.min(x, y) + .05);
};
const own = (text) =>
  Object.fromEntries(Object.entries(read(text)).map(([k, v]) => [k, rgb(v) || (isNaN(v) ? v : +v)]));
const DARK = { CLAUDE: '#d97757', DEEPSEEK: '#5b8cff', MINIMAX: '#c2527a', QWEN: '#9a7bff' },
  LIGHT = { CLAUDE: '#c9603a', DEEPSEEK: '#2f62d9', MINIMAX: '#b23a68', QWEN: '#6a4bd0' };
function palette(text, stock) {
  const mine = read(text), all = { ...read(stock), ...mine };
  const get = (name, depth = 0) => {
    for (const p of (all[name] || '').split('|')) {
      const c = rgb(p) ||
        depth < 8 && (/^\d\d$/.test(p) ? get('PALETTE_' + p, depth + 1) : p[0] === '$' && get(p.slice(1), depth + 1));
      if (c) return c;
    }
    return null;
  };
  const ink = get('PALETTE_00') || [255, 255, 255],
    dark = lumi(...ink) > .35,
    slot = get('PALETTE_02') || ink,
    far = dark ? [255, 255, 255] : [0, 0, 0];
  const bg = get('COLOR_BACKGROUND') || mixc(dark ? [7, 8, 11] : [255, 255, 255], slot, dark ? .07 : .6),
    panel = get('COLOR_PANEL') || mixc(bg, dark ? slot : [255, 255, 255], dark ? .13 : .6);
  // the stock blue is no part of a theme that brings its own
  const main = (mine.PALETTE_59 || !mine.PALETTE_12) && get('COLOR_ACCENT') || get('PALETTE_12') || ink,
    words = {
      USER: get('COLOR_USER') || ink,
      USER_MARK: main,
      AGENT: mixc(ink, bg, .12),
      DIM: get('COLOR_DIM'),
      TOOL_OUTPUT: get('COLOR_TOOL_OUTPUT') || mixc(ink, bg, .22),
      CODE: main,
      OK: get('COLOR_OK'),
      WARN: get('COLOR_WARN'),
      ERROR: get('COLOR_ERROR'),
      ADDED: get('COLOR_ADDED'),
      REMOVED: get('COLOR_REMOVED'),
      SUMMARY_TITLE: mixc(main, ink, .3),
      SUMMARY_LABEL: get('COLOR_TOOL'),
      SUMMARY_VALUE: ink,
      SUMMARY_MONEY: get('COLOR_WARN'),
    };
  const R = {
    COLOR_BACKGROUND: bg,
    COLOR_PANEL: panel,
    COLOR_SEPARATOR: get('COLOR_SEPARATOR') || mixc(bg, ink, .25),
    COLOR_SUMMARY_FRAME: main,
  };
  for (let [k, c] of Object.entries(words)) {
    c = c || ink;
    for (let i = 0; i < 20 && Math.min(ratio(c, bg), ratio(c, panel)) < 5; i++) c = mixc(c, far, .12);
    R['COLOR_' + k] = c.map(Math.round);
  }
  for (const k of ['COLOR_BACKGROUND', 'COLOR_PANEL', 'COLOR_SEPARATOR']) R[k] = R[k].map(Math.round);
  for (const [k, v] of Object.entries(dark ? DARK : LIGHT)) R['WEB_MODEL_' + k] = rgb(v);
  return { ...R, WEB_BACKDROP: 'js', WEB_GLASS: dark ? 45 : 65 };
}
const FIRST = ['exit', 'dusk', 'fog', '3am'];
export function themes({ web, js, roles }) {
  const base = own(web.exit || ''),
    out = new Map(),
    names = Object.keys(web).sort((a, b) => (FIRST.indexOf(a) + 1 || 99) - (FIRST.indexOf(b) + 1 || 99));
  for (const n of names) out.set(n, { ...base, ...own(web[n]) });
  for (const [n, text] of Object.entries(js)) if (!out.has(n)) out.set(n, { ...palette(text, roles), js: true });
  return out;
}
export const dress = (root, R) => {
  for (const [k, v] of Object.entries(R)) if (Array.isArray(v)) root.style.setProperty('--' + k, `rgb(${v})`);
  root.dataset.tone = lumi(...R.COLOR_BACKGROUND) < .2 ? 'dark' : 'light';
};
