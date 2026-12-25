// The conversation. A chat is a list of rows, and only the rows near the window are in the page.
import { busy } from './acp.js';
import { diff } from './diff.js';
import { el, pieces } from './md.js';
export const clock = (ms) => {
  const s = Math.max(0, Math.floor(ms / 1000));
  return s < 60
    ? s + 's'
    : s < 3600
    ? Math.floor(s / 60) + 'm' + String(s % 60).padStart(2, '0') + 's'
    : Math.floor(s / 3600) + 'h' + String(Math.floor(s % 3600 / 60)).padStart(2, '0') + 'm';
};
export const short = (p, cwd) => p.startsWith(cwd + '/') ? p.slice(cwd.length + 1) : p;
const some = (n, one, many = one + 's') => `${n.toLocaleString('en')} ${n === 1 ? one : many}`;
const count = (s) => (s.match(/\n/g) || []).length + (s && !s.endsWith('\n') ? 1 : 0);
export const change = (d) =>
  d.made ??= d.fresh || d.old === d.now
    ? ((l) => ({
      add: l.length,
      del: 0,
      lines: [
        { sign: '@', text: d.again ? 'as it was written' : d.fresh ? 'new file' : 'as it is now' },
        ...l.map((text) => ({ sign: '+', text })),
      ],
    }))(d.now.replace(/\n$/, '').split('\n'))
    : named(diff(d.old, d.now), d.piece);
// js names no line for a change it only tells of again
const named = (c, piece) => {
  if (piece) { for (const l of c.lines) if (l.sign === '@') l.text = 'changed'; }
  return c;
};
// what a call was about, without the verb js puts in front
const about = (k, cwd) => {
  const i = k.input || {};
  for (const f of ['command', 'file_path', 'path', 'pattern', 'query', 'question', 'url', 'topic', 'name', 'code']) {
    if (typeof i[f] === 'string' && i[f].trim()) {
      const s = f.endsWith('path') ? short(i[f], cwd) : i[f];
      return s.trim();
    }
  }
  return k.title || '';
};
const DID = {
  search: (n) => `searched for ${some(n, 'pattern')}`,
  read: (n) => `read ${some(n, 'file')}`,
  edit: (n) => `edited ${some(n, 'file')}`,
  write: (n) => `wrote ${some(n, 'file')}`,
  delete: (n) => `removed ${some(n, 'file')}`,
  execute: (n) => `ran ${some(n, 'command')}`,
  fetch: (n) => `fetched ${some(n, 'page')}`,
  task: (n) => `started ${some(n, 'helper')}`,
  other: (n) => `used ${some(n, 'tool')}`,
};
const sort = (k) => k.name === 'task' ? 'task' : /write$/.test(k.name) ? 'write' : DID[k.kind] ? k.kind : 'other';
const helpers = (k) => Array.isArray(k.input?.tasks) ? k.input.tasks : [0];
const said = (k) => k.out || k.text || '';
const note = (k) => {
  if (k.live) return '';
  if (k.diffs.length && k.status !== 'failed') {
    let a = 0, d = 0;
    for (const x of k.diffs) {
      const c = change(x);
      a += c.add;
      d += c.del;
    }
    return `+${a}${d ? ' −' + d : ''}`;
  }
  if (k.code) return 'exit ' + k.code;
  const o = said(k);
  if (k.status === 'failed') return 'failed';
  if (k.kind === 'read' && o) return some(count(o), 'line');
  return k.t1 - k.t0 >= 1000 ? ((k.t1 - k.t0) / 1000).toFixed(1) + 's' : '';
};
const one = (s) => {
  const l = s.split('\n', 1)[0];
  return l.length > 300 ? l.slice(0, 300) + '…' : l + (s.length > l.length ? ' …' : '');
};
const sign = (s, cls = 'm') => el('i', { className: cls }, s);

export class Talk {
  constructor(box, o) {
    this.box = box;
    this.o = o;
    this.up = el('div');
    this.hold = el('div');
    this.low = el('div');
    box.append(el('article', null, this.up, this.hold, this.low));
    this.rows = [];
    this.shown = new Map();
    this.stick = true;
    box.addEventListener('scroll', () => {
      this.stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
      this.later();
    }, { passive: true });
    let wide = 0;
    new ResizeObserver(() => {
      const w = box.clientWidth;
      if (w !== wide) {
        wide = w;
        this.measure();
      } else this.later();
    }).observe(box);
    document.fonts?.ready.then(() => this.measure());
  }
  later() {
    if (!this.due) {
      this.due = true;
      requestAnimationFrame(() => {
        this.due = false;
        this.draw();
      });
    }
  }
  measure() {
    this.pad = undefined;
    for (const r of this.rows) r.old = true;
    this.later();
  }
  show(c) {
    if (this.c === c) return;
    if (this.c) this.c.seat = this.stick ? null : { at: this.box.scrollTop };
    this.c = c;
    for (const e of this.shown.values()) e.remove();
    this.shown.clear();
    this.rows = [];
    this.stick = true;
    this.open = !c.seat;
    if (c.seat) this.seat = c.seat.at;
  }
  toEnd() {
    this.stick = true;
    this.later();
  }

  // the rows of one thing said or done. A row is made again only when its sign changes
  of(c, i) {
    if (!i.dirty && i.rows) return i.rows;
    i.dirty = false;
    i.no ??= c.no = (c.no || 0) + 1;
    const cwd = c.cwd, old = new Map((i.rows || []).map((r) => [r.key, r]));
    const got = i.md
      ? i.md.rows()
      : i.k === 'run'
      ? this.run(i, cwd)
      : i.k === 'user'
      ? this.user(i)
      : this.text(i.text, 'a', 'aside ' + (i.tone || ''));
    i.rows = got.map((r, x) => {
      const key = i.no + ':' + r.key, was = old.get(key);
      if (was && was.sig === r.sig) return was;
      return { ...r, key, h: was?.h || r.est, first: x === 0 };
    });
    return i.rows;
  }
  flip(i, what = i) {
    return () => {
      what.open = !what.open;
      i.dirty = true;
      this.stick = false;
      this.later();
    };
  }
  text(s, key, cls) {
    return pieces(s || ' ').map((p, x) => ({
      key: key + x,
      sig: cls + p,
      est: 4 + 22 * Math.ceil(p.length / 80),
      cls,
      make: () => el('p', null, p.replace(/\n$/, '')),
    }));
  }
  user(i) {
    const all = pieces(i.text || '', 1500, 24),
      open = i.open || all.length === 1,
      out = (open ? all : all.slice(0, 1)).map((p, x) => ({
        key: 'u' + x,
        sig: p,
        est: 27 * Math.ceil(p.length / 60) + 20,
        cls: 'ask' + (x ? ' cut' : ''),
        make: () => el('div', null, x ? null : sign('❯'), el('p', null, p.replace(/\n$/, ''))),
      }));
    if (all.length > 1) {
      out.push({
        key: 'more',
        sig: 'm' + !!i.open,
        est: 24,
        cls: '',
        make: () =>
          el(
            'button',
            { type: 'button', className: 'fold', onclick: this.flip(i) },
            sign(i.open ? '−' : '+'),
            i.open ? 'less' : some(count(i.text) - count(all[0]), 'more line'),
          ),
      });
    }
    if (i.pics.length) {
      out.push({
        key: 'pics',
        sig: '' + i.pics.length,
        est: 120,
        cls: 'pics',
        make: () => el('div', null, ...i.pics.map((src) => el('img', { src, alt: 'a picture you sent' }))),
      });
    }
    if (i.how === 'steered') {
      out.push({
        key: 'how',
        sig: 's',
        est: 22,
        cls: 'aside',
        make: () => el('p', null, 'steered, it reads this at the next step'),
      });
    }
    if (i.how === 'unsent') {
      out.push({
        key: 'how',
        sig: 'w',
        est: 22,
        cls: 'aside dim',
        make: () => el('p', null, 'on its way'),
      });
    }
    return out;
  }
  run(i, cwd) {
    const done = i.parts.filter((p) => p.call && !p.live),
      bad = done.filter((p) => p.status === 'failed'),
      thought = i.parts.filter((p) => p.thought !== undefined),
      out = [],
      tally = new Map();
    for (const p of done) {
      const s = sort(p), t = tally.get(s) || tally.set(s, new Set()).get(s);
      if (s === 'task') { for (const x of helpers(p).keys()) t.add(p.call + x); }
      else t.add(/read|edit|write|delete/.test(s) ? about(p, cwd) : p.call);
    }
    if (done.length || thought.length) {
      const words = done.length
        ? [...tally].map(([s, t]) => DID[s](t.size)).join(', ')
        : some(thought.reduce((a, p) => a + (p.thought.match(/\S+/g) || []).length, 0), 'word') + ' of reasoning';
      let a = 0, d = 0;
      for (const p of done) {
        if (p.status !== 'failed') {
          for (const x of p.diffs) {
            const m = change(x);
            a += m.add;
            d += m.del;
          }
        }
      }
      out.push({
        key: 'h',
        sig: [words, i.open, bad.length, a, d].join(),
        est: 32,
        cls: 'run',
        make: () =>
          el(
            'button',
            { type: 'button', className: 'fold', ariaExpanded: String(!!i.open), onclick: this.flip(i) },
            sign(i.open ? '−' : '+'),
            words,
            bad.length ? ' · ' : null,
            bad.length ? el('em', null, bad.length + ' failed') : null,
            a ? el('span', { className: 'plus' }, ' +' + a) : null,
            d ? el('span', { className: 'minus' }, ' −' + d) : null,
          ),
      });
    }
    for (const p of i.open ? i.parts : bad.slice(-4)) {
      if (p.thought !== undefined) {
        out.push(...this.text(p.thought.trim(), 't' + p.n + '.', 'thought'));
        continue;
      }
      if (p.live) continue;
      const failed = p.status === 'failed',
        arg = one(about(p, cwd)),
        n = note(p),
        brief = failed && !p.open
          ? said(p).replaceAll(cwd + '/', '').trim().split('\n').filter((l) => !/^```/.test(l)).slice(-3).join('\n')
            .slice(-400)
          : '';
      out.push({
        key: 'c' + p.n,
        sig: [p.name, arg, n, brief, p.open].join('\0'),
        est: 21 + 21 * (brief ? count(brief) : 0),
        cls: 'calls',
        make: () =>
          el(
            'button',
            {
              type: 'button',
              className: failed ? 'call bad' : 'call',
              ariaExpanded: String(!!p.open),
              onclick: this.flip(i, p),
            },
            el('span', { className: 'tool' }, p.name || p.kind || 'tool'),
            el('span', { className: 'arg' }, arg),
            el('span', { className: 'note' }, n),
            el('span', { className: 'o' }, brief),
          ),
      });
      if (p.open) out.push(...this.inside(p, cwd));
    }
    return out;
  }
  // an opened call: the whole command, the change it made, what it printed
  inside(p, cwd) {
    const key = 'o' + p.n + '.', out = [], cmd = about(p, cwd);
    if (cmd.length > 300 || cmd.includes('\n')) out.push(...this.pre(cmd, key + 'c', 'cmd'));
    p.diffs.forEach((d, x) => out.push(...hunks(d, key + 'd' + x, cwd, p.diffs.length > 1)));
    const text = (p.diffs.length && p.status !== 'failed' ? '' : said(p)).replace(/^```\n([^]*?)\n?```$/, '$1');
    if (text.trim()) out.push(...this.pre(text, key + 't', ''));
    if (!out.length) out.push(...this.pre('it said nothing', key + 'n', ''));
    return out;
  }
  pre(text, key, cls) {
    return pieces(text, 4000).map((t, x) => ({
      key: key + x,
      sig: t,
      est: 21 * Math.max(count(t), Math.ceil(t.length / 90)),
      cls: 'out ' + cls,
      make: () => el('pre', null, t.replace(/\n$/, '')),
    }));
  }

  // the last row while it works: what it does, for how long, and the end of what a command prints
  now(c) {
    if (!busy(c)) return [];
    const asks = c.asks.size, run = [...c.calls.values()].filter((k) => k.live), cwd = c.cwd;
    let words, since = c.since;
    if (c.stopping) words = 'stopping';
    else if (asks) {
      words = 'it asks you';
      since = Math.min(...[...c.asks.values()].map((a) => a.t));
    } else if (run.length) {
      const by = new Map();
      for (const k of run) by.set(sort(k), (by.get(sort(k)) || 0) + 1);
      words = [...by].map(([s, n]) => ({
        search: 'searching',
        read: `reading ${some(n, 'file')}`,
        edit: `editing ${some(n, 'file')}`,
        write: `writing ${some(n, 'file')}`,
        delete: `removing ${some(n, 'file')}`,
        execute: `running ${some(n, 'command')}`,
        fetch: `fetching ${some(n, 'page')}`,
        task: some(run.filter((k) => k.name === 'task').reduce((a, k) => a + helpers(k).length, 0), 'helper') +
          ' at work',
      }[s] || `using ${some(n, 'tool')}`)).join(', ');
      since = Math.min(...run.map((k) => k.t0));
    } else words = c.phase || 'working';
    const tail = asks || c.stopping ? [] : run.slice(-3).flatMap((k) => {
      const o = k.kind === 'execute'
        ? said(k).replace(/^```\n|\n?```$/g, '').trimEnd().split('\n').slice(-5).filter(Boolean).map(one).join('\n')
        : '';
      return [[one(about(k, cwd)), o]];
    });
    return [{
      key: 'now',
      sig: JSON.stringify([words, since, tail]),
      est: 30 + tail.length * 42,
      cls: 'live',
      first: true,
      make: () => {
        const secs = el('span', { className: 'secs' }, clock(this.o.now() - since));
        this.secs = { node: secs, since };
        return el(
          'div',
          null,
          el('p', { className: 'fold' }, sign(asks && !c.stopping ? '?' : '●'), words, secs),
          tail.length
            ? el('pre', null, ...tail.flatMap(([a, o], x) => [x ? '\n' : '', el('b', null, a), o ? '\n' + o : '']))
            : null,
        );
      },
    }].map((r) => {
      const w = this.was;
      return this.was = w && w.sig === r.sig && w.c === c ? w : { ...r, h: w?.h || r.est, c };
    });
  }
  tick() {
    if (this.secs?.node.isConnected) {
      const s = clock(this.o.now() - this.secs.since);
      if (this.secs.node.textContent !== s) this.secs.node.textContent = s;
    }
  }

  draw() {
    const c = this.c, box = this.box;
    if (!c || document.hidden) return;
    const view = box.clientHeight, rows = [];
    for (const i of c.items) for (const r of this.of(c, i)) rows.push(r);
    for (const i of this.o.waiting(c)) rows.push(...this.of(c, i));
    rows.push(...this.now(c));
    // hold on to the first row in sight, whatever happens above it
    let top = box.scrollTop, hold = null, off = 0;
    if (!this.stick) {
      let y = 0;
      const pad = parseFloat(this.pad ??= getComputedStyle(box).paddingTop);
      for (const r of this.rows) {
        if (y + r.h + pad > top) {
          hold = r.key;
          off = top - y;
          break;
        }
        y += r.h;
      }
    }
    this.rows = rows;
    for (let pass = 0; pass < 4; pass++) {
      let total = 0, y = 0;
      for (const r of rows) total += r.h;
      if (this.stick) top = Math.max(0, total - view * .7);
      else if (hold !== null) {
        let a = 0;
        for (const r of rows) {
          if (r.key === hold) {
            top = a + off;
            break;
          }
          a += r.h;
        }
      }
      if (this.open && pass === 0) top = Math.max(0, total - view * 2);
      const lo = top - view * .6, hi = top + view * 1.8;
      let a = -1, b = -1, above = 0, below = 0;
      rows.forEach((r, n) => {
        if (y + r.h >= lo && y <= hi) {
          if (a < 0) {
            a = n;
            above = y;
          }
          b = n;
        }
        y += r.h;
      });
      if (a < 0) {
        a = Math.max(0, rows.length - 1);
        b = rows.length - 1;
        above = Math.max(0, total - (rows[a]?.h || 0));
      }
      let seen = 0;
      for (let n = a; n <= b; n++) seen += rows[n].h;
      below = total - above - seen;
      const want = new Map();
      for (let n = a; n <= b; n++) want.set(rows[n].key, rows[n]);
      for (const [k, e] of this.shown) {
        if (!want.has(k)) {
          e.remove();
          this.shown.delete(k);
        }
      }
      let at = this.hold.firstChild, fresh = false;
      for (const [k, r] of want) {
        let e = this.shown.get(k);
        if (!e || e.row !== r) {
          const n = el('div', { className: 'row ' + (r.first ? 'first ' : '') + (r.cls || '') }, r.make()),
            focus = e?.contains(document.activeElement);
          n.row = r;
          r.old = true;
          if (e) {
            if (at === e) at = n;
            e.replaceWith(n);
            if (focus) n.querySelector('button')?.focus({ preventScroll: true });
          }
          e = n;
          this.shown.set(k, n);
        }
        if (at === e) at = e.nextSibling;
        else this.hold.insertBefore(e, at);
      }
      this.up.style.height = above + 'px';
      this.low.style.height = below + 'px';
      for (const [k, r] of want) {
        if (r.old) {
          const h = this.shown.get(k).getBoundingClientRect().height;
          r.old = false;
          if (Math.abs(h - r.h) > .4) {
            r.h = h;
            fresh = true;
          }
        }
      }
      if (!fresh) break;
    }
    let y = 0;
    const first = this.hold.firstChild?.row;
    for (const r of rows) {
      if (r === first) break;
      y += r.h;
    }
    this.up.style.height = y + 'px';
    if (this.open && rows.length) {
      this.open = false;
      const n = rows.findLastIndex((r) => /^ask(?! cut)/.test(r.cls) && r.first);
      let a = 0, rest = 0;
      rows.forEach((r, x) => {
        if (x < n) a += r.h;
        else rest += r.h;
      });
      if (n >= 0 && rest > view * .8) {
        this.stick = false;
        box.scrollTop = a;
        return this.later();
      }
    }
    if (this.seat !== undefined) {
      this.stick = false;
      box.scrollTop = this.seat;
      this.seat = undefined;
      return this.later();
    }
    if (this.stick) box.scrollTop = box.scrollHeight;
    else if (hold !== null) {
      let a = 0;
      for (const r of rows) {
        if (r.key === hold) {
          if (Math.abs(a + off - box.scrollTop) > 1) box.scrollTop = a + off;
          break;
        }
        a += r.h;
      }
    }
  }
}
// a change as rows: hunks named by their line, additions bright, what went struck through
function hunks(d, key, cwd, named) {
  const l = change(d).lines, out = [];
  if (named) {
    out.push({
      key: key + 'n',
      sig: d.path,
      est: 24,
      cls: 'cmd out',
      make: () => el('pre', null, short(d.path, cwd)),
    });
  }
  for (let i = 0; i < l.length; i += 80) {
    const part = l.slice(i, i + 80);
    out.push({
      key: key + '.' + i,
      sig: JSON.stringify(part),
      est: 20 * part.length,
      cls: 'diff',
      make: () => lines(part),
    });
  }
  return out;
}
export const lines = (part, whole) =>
  el(
    'ol',
    null,
    ...part.map(({ sign: s, text }) => {
      if (s === '@') return el('li', { className: 'at' }, el('span', null, text));
      const t = text.length > 2000 && !whole ? text.slice(0, 2000) + ` … ${text.length - 2000} more characters` : text,
        pad = t.match(/^\s*/)[0];
      return el(
        'li',
        { className: s === '+' ? 'add' : s === '-' ? 'del' : 'same' },
        el('i', null, s === ' ' ? '' : s === '-' ? '−' : s),
        el('span', null, pad, el('u', null, t.slice(pad.length) || ' ')),
      );
    }),
  );
