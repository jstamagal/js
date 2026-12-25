// The Agent Client Protocol from the page's side: the wire, and the chats as js has told them.
import { unified } from './diff.js';
import { Md } from './md.js';
const tab = Array.from(crypto.getRandomValues(new Uint8Array(6)), (b) => b.toString(36)).join('');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
export class Wire {
  constructor(take, lost) {
    this.run = ''; // which start of the server this page belongs to
    this.take = take;
    this.lost = lost;
    this.at = 0;
    this.n = 0;
    this.out = [];
    this.waits = new Map();
    const look = () => {
      if (!document.hidden && (!this.open || Date.now() - this.heard > 20000)) this.again();
    };
    document.addEventListener('visibilitychange', look);
    addEventListener('online', () => this.again());
    this.listen();
  }
  again() {
    this.cut?.abort();
    this.wake?.();
  }
  async listen() {
    for (let miss = 0;;) {
      let quiet;
      this.cut = new AbortController();
      const alive = () => {
        this.heard = Date.now();
        clearTimeout(quiet);
        quiet = setTimeout(() => this.cut.abort(), 40000);
      };
      try {
        alive();
        const r = await fetch('/events', {
          method: 'POST',
          headers: { 'JS-Run': this.run, 'Last-Event-ID': String(this.at) },
          signal: this.cut.signal,
        });
        if (!r.ok) throw 0;
        const read = r.body.getReader(), dec = new TextDecoder();
        let rest = '';
        this.open = true;
        miss = 0;
        for (;;) {
          const { done, value } = await read.read();
          if (done) break;
          alive();
          const parts = (rest + dec.decode(value, { stream: true })).split('\n\n');
          rest = parts.pop();
          const got = [];
          for (const p of parts) {
            const d = p.indexOf('data: ');
            if (d < 0) continue;
            if (p[0] === 'e') {
              const hello = JSON.parse(p.slice(d + 6));
              if (this.run && this.run !== hello.run) return location.reload();
              this.run = hello.run;
              got.push({ hello });
              continue;
            }
            const n = +p.slice(4, d - 1), sp = p.indexOf(' ', d + 6);
            if (n <= this.at) continue;
            this.at = n;
            got.push({ n, side: p[d + 6], t: +p.slice(d + 7, sp), line: JSON.parse(p.slice(sp + 1)) });
          }
          if (got.length) this.take(got);
        }
      } catch {}
      clearTimeout(quiet);
      this.open = false;
      this.lost();
      await Promise.race([sleep(Math.min(8000, 400 * 2 ** miss++)), new Promise((r) => this.wake = r)]);
    }
  }
  // Messages of one go arrive together and in order. They are sent until the server has them; it knows ids it has seen.
  send(...messages) {
    return new Promise((ok, no) => {
      this.out.push({ messages, ok, no });
      if (!this.busy) this.flush();
    });
  }
  async flush() {
    this.busy = true;
    for (let miss = 0; this.out.length;) {
      const o = this.out[0], body = new Blob([JSON.stringify(o.messages.map((m) => ({ jsonrpc: '2.0', ...m })))]);
      if (body.size > 4 << 20) {
        this.out.shift();
        o.no(new Error('This is too long for js, which takes 4 MB at a time.'));
        continue;
      }
      let r;
      try {
        r = await fetch('/say', {
          method: 'POST',
          headers: { 'JS-Run': this.run },
          body,
        });
      } catch {
        await sleep(Math.min(5000, 400 * 2 ** miss++));
        continue;
      }
      if (r.status === 409) return location.reload();
      miss = 0;
      this.out.shift();
      r.ok ? o.ok() : o.no(new Error(await r.text()));
    }
    this.busy = false;
  }
  id() {
    return `${tab}-${++this.n}`;
  }
  call(method, params, id = this.id()) {
    return new Promise((ok, no) => {
      this.waits.set(id, { ok, no });
      this.send({ id, method, params }).catch((e) => {
        this.waits.delete(id);
        no(e);
      });
    });
  }
  start() {
    return fetch('/start', { method: 'POST', headers: { 'JS-Run': this.run } });
  }
}
export const why = (e) => {
  const d = e?.data;
  return String((typeof d === 'string' ? d : d?.message ?? d?.details) || e?.message || 'js gave no reason');
};
const str = (v) => typeof v === 'string' ? v : '';
const list = (v) => Array.isArray(v) ? v : [];
// what js adds to the protocol for a client that asks for it
export const more = (x) => x?._meta?.js || {};
// whether a prompt never got into its chat. Only a turn that had begun fails with -32603 and no mark
export const refused = (r, bad) => bad ? bad.code !== -32603 || !!bad.data?.js?.refused : !!more(r).refused;
export const rootOf = (c) => {
  while (c?.of) c = c.of;
  return c;
};
const textOf = (b) =>
  b?.type === 'text'
    ? str(b.text)
    : b?.type === 'resource_link'
    ? `[${str(b.title) || str(b.name)}]`
    : b?.type === 'resource'
    ? `[${str(b.resource?.uri)}]`
    : b?.type === 'image'
    ? ''
    : b
    ? `[${str(b.type)}]`
    : '';
const picOf = (b) =>
  b?.type === 'image' && /^image\/(png|jpeg|gif|webp)$/.test(b.mimeType) && /^[\w+/=]+$/.test(b.data || '')
    ? `data:${b.mimeType};base64,${b.data}`
    : null;

// Every tab reads the same numbered lines, both sides of the talk, and so comes to the same chats.
export class Chats {
  constructor() {
    this.map = new Map();
    this.listed = [];
    this.more = null;
    this.caps = null;
    this.up = null;
    this.gone = '';
    this.asked = new Map();
    this.moved = new Set();
  }
  get(id) {
    let c = this.map.get(id);
    if (!c) {
      this.map.set(
        id,
        c = {
          id,
          title: str(this.listed.find((s) => s.sessionId === id)?.title),
          cwd: str(this.listed.find((s) => s.sessionId === id)?.cwd),
          when: 0,
          open: false,
          items: [],
          calls: new Map(),
          turns: new Map(),
          asks: new Map(),
          options: [],
          commands: [],
          used: 0,
          size: 0,
          cost: 0,
          cache: null,
          took: 0,
          kids: [],
          of: null,
        },
      );
    }
    return c;
  }
  touch(c, item) {
    if (item) item.dirty = true;
    this.moved.add(c);
  }
  take(e) {
    this.t = e.t;
    if (e.side === '!') this.note(e.line);
    else if (e.side === '>') this.said(e.line, e.t);
    else this.heard(e.line, e.t);
  }
  note(m) {
    this.moved.add(null);
    if (m.up) {
      this.up = m.up;
      this.gone = '';
      this.caps = null;
      this.hello = false;
    }
    if ('gone' in m) {
      this.up = null;
      this.gone = str(m.gone);
      this.asked.clear();
      this.asker?.clear();
      for (const c of this.map.values()) {
        c.open = false;
        c.loading = null;
        c.asks.clear();
        if (c.turns.size) this.halt(c, 'js stopped. What it had done so far is saved.', 'error');
      }
    }
    if (m.forget) {
      this.map.delete(m.forget);
    }
  }
  add(c, item) {
    const last = c.items.at(-1);
    if (last?.md) last.md.end();
    c.items.push(item);
    this.touch(c, item);
    return item;
  }
  halt(c, text, tone) {
    c.took += this.t - (c.since || this.t);
    c.since = 0;
    c.turns.clear();
    c.stopping = false;
    for (const x of [c, ...c.kids]) x.asks.clear();
    for (const k of c.calls.values()) {
      if (k.live) {
        k.live = false;
        k.status = 'failed';
        k.t1 = this.t;
        this.touch(c, k.run);
      }
    }
    const last = c.items.at(-1);
    last?.md?.end();
    if (last) this.touch(c, last);
    for (const i of c.items) {
      if (i.how === 'steered') {
        i.how = '';
        this.touch(c, i);
      }
    }
    for (const k of c.kids) {
      k.doing = false;
      this.touch(k);
    }
    if (text) this.add(c, { k: 'aside', text, tone });
    this.touch(c);
  }
  // what a page said, this one or another
  said(m, t) {
    const p = m.params || {};
    if (!m.method) {
      const c = this.asker?.get(m.id);
      if (c) {
        c.asks.delete(m.id);
        this.asker.delete(m.id);
        this.touch(c);
      }
      return;
    }
    if (m.id !== undefined) this.asked.set(m.id, { method: m.method, p });
    if (m.method === 'initialize') this.hello = true;
    if (m.method === 'session/load') {
      const c = this.get(p.sessionId);
      c.cwd = str(p.cwd);
      c.loading = { items: [], calls: new Map(), kids: [], took: 0, t: 0 };
      this.touch(c);
    }
    if (m.method === 'session/prompt') {
      const c = this.get(p.sessionId), how = c.turns.size ? 'steered' : '';
      if (!c.turns.size) c.since = t;
      c.turns.set(m.id, t);
      c.stopping = false;
      this.user(c, list(p.prompt), how).key = m.id;
    }
    if (m.method === 'session/cancel') {
      const c = this.get(p.sessionId);
      c.stopping = true;
      this.touch(c);
    }
  }
  user(c, blocks, how = '') {
    return this.add(c, {
      k: 'user',
      text: blocks.map(textOf).filter(Boolean).join('\n\n'),
      pics: blocks.map(picOf).filter(Boolean),
      how,
    });
  }
  heard(m, t) {
    if (m.method === 'session/request_permission') {
      const p = m.params || {}, c = this.get(p.sessionId);
      (this.asker ??= new Map()).set(m.id, c);
      c.asks.set(m.id, { id: m.id, c, t, call: this.call(c, p.toolCall || {}, t), options: list(p.options) });
      this.touch(c);
      return;
    }
    if (m.method === 'session/update') {
      const c = this.get(m.params?.sessionId), u = m.params?.update;
      if (u) this.update(c, u, t);
      return;
    }
    if (m.method) return;
    const q = this.asked.get(m.id);
    if (!q) return;
    this.asked.delete(m.id);
    const r = m.result, bad = m.error, c = q.p.sessionId && this.get(q.p.sessionId);
    if (q.method === 'initialize' && r) this.caps = r.agentCapabilities || {};
    if (q.method === 'session/list' && r && !more(q.p).query) {
      const got = list(r.sessions), last = got.at(-1)?.updatedAt;
      // the newest told anew, and the older ones asked for before it stay
      const rest = q.p.cursor
        ? []
        : this.listed.filter((s) => s.updatedAt < last && !got.some((n) => n.sessionId === s.sessionId));
      this.listed = q.p.cursor ? [...this.listed, ...got] : [...got, ...rest];
      if (!rest.length) this.more = r.nextCursor || null;
      for (const s of list(r.sessions)) {
        const o = this.map.get(s.sessionId);
        if (o) {
          o.title = str(s.title);
          o.cwd = str(s.cwd);
          this.touch(o);
        }
      }
      this.moved.add(null);
    }
    if (q.method === 'session/new' && r) {
      const n = this.get(r.sessionId);
      n.open = n.blank = true;
      n.when = t;
      n.cwd = str(q.p.cwd);
      n.options = list(r.configOptions);
      this.touch(n);
    }
    if (q.method === 'session/load') {
      const l = c.loading;
      c.loading = null;
      if (r) {
        for (const x of [l, ...l.kids]) for (const k of x.calls.values()) k.live = false;
        for (const k of c.kids) this.map.delete(k.id);
        c.items = l.items;
        c.items.at(-1)?.md?.end();
        c.calls = l.calls;
        c.kids = l.kids;
        c.open = true;
        c.options = list(r.configOptions);
        c.took = l.took;
        c.when = l.t || c.when;
        c.made = null;
      } else this.add(c, { k: 'aside', tone: 'error', text: why(bad) });
      this.touch(c);
    }
    if (q.method === 'session/set_config_option') {
      if (r) c.options = list(r.configOptions);
      else this.add(c, { k: 'aside', tone: 'error', text: why(bad) });
      this.touch(c);
    }
    if (q.method === 'session/prompt') {
      c.turns.delete(m.id);
      c.when = t;
      if (refused(r, bad)) c.items = c.items.filter((i) => i.key !== m.id);
      const u = r?.usage;
      if (u?.inputTokens) c.cache = Math.round(100 * (u.cachedReadTokens || 0) / u.inputTokens);
      if (!c.turns.size) {
        const s = r?.stopReason;
        this.halt(
          c,
          bad
            ? why(bad)
            : s === 'cancelled'
            ? 'Turn interrupted. Partial work kept.'
            : s === 'max_tokens'
            ? 'The answer hit the length limit.'
            : s === 'refusal'
            ? 'The model refused.'
            : '',
          bad ? 'error' : 'warn',
        );
      } else if (bad) this.add(c, { k: 'aside', tone: 'error', text: why(bad) });
      this.touch(c);
    }
  }
  update(c, u, t) {
    const at = more(u).at,
      l = c.loading,
      top = rootOf(c),
      to = l || c,
      add = (item) => {
        const l = to.items.at(-1);
        if (l?.md) l.md.end();
        to.items.push(item);
        return item;
      },
      last = () => to.items.at(-1);
    if (at) t = at; // told again: this is when it was
    if (l && at) {
      // a turn lasts from what you said to the last thing js did for it
      if (l.t && at > l.t && u.sessionUpdate !== 'user_message_chunk') l.took += at - l.t;
      l.t = Math.max(l.t, at);
    }
    const run = () => last()?.k === 'run' ? last() : add({ k: 'run', parts: [], open: false });
    switch (u.sessionUpdate) {
      case 'user_message_chunk': {
        const l = last();
        if (l?.k === 'user' && l.id && l.id === u.messageId) l.text += textOf(u.content);
        else {add({
            k: 'user',
            id: u.messageId,
            text: textOf(u.content),
            pics: [picOf(u.content)].filter(Boolean),
            how: '',
          });}
        break;
      }
      case 'agent_message_chunk': {
        const s = textOf(u.content);
        if (!s) return;
        let l = last();
        if (!(l?.md && l.id === u.messageId)) l = add({ k: 'text', id: u.messageId, md: new Md() });
        l.md.add(s);
        l.dirty = true;
        c.phase = 'writing';
        break;
      }
      case 'agent_thought_chunk': {
        const s = textOf(u.content);
        if (!s) return;
        const r = run(), p = r.parts.at(-1);
        if (p?.thought !== undefined && p.id === u.messageId) p.thought += s;
        else r.parts.push({ thought: s, id: u.messageId, n: r.parts.length });
        r.dirty = true;
        c.phase = 'thinking';
        break;
      }
      case 'tool_call':
      case 'tool_call_update':
        this.call(c, u, t);
        c.phase = '';
        break;
      case 'available_commands_update':
        c.commands = list(u.availableCommands).filter((x) => str(x?.name));
        break;
      case 'config_option_update':
        c.options = list(u.configOptions);
        break;
      case 'session_info_update':
        if (u.title !== undefined) c.title = str(u.title);
        break;
      case 'usage_update':
        c.used = +u.used || 0;
        c.size = +u.size || 0;
        if (u.cost) c.cost = +u.cost.amount || 0;
        break;
      case 'notice':
        add({
          k: 'aside',
          tone: u.severity === 'error' ? 'error' : 'warn',
          text: [str(u.title), str(u.description)].filter(Boolean).join('. '),
        });
        break;
      case 'compaction_update': {
        let l = to.items.findLast((i) => i.pack === u.compactionId);
        if (!l) l = add({ k: 'aside', pack: u.compactionId });
        l.tone = u.status === 'failed' ? 'error' : 'dim';
        l.text = {
          in_progress: 'packing older messages',
          completed: 'older messages packed',
          cancelled: 'packing stopped',
        }[u.status] || 'older messages not packed: ' + why(u.error);
        l.dirty = true;
        break;
      }
      case 'subagent_update': {
        const k = this.get(u.sessionId);
        if (!k.of) {
          k.of = c;
          k.born = t;
          k.open = true;
          k.cwd = top.cwd;
          (top.loading || top).kids.push(k);
          k.deep = !!c.of;
        }
        if (u.title) k.title = str(u.title);
        if (u.description) k.agent = str(u.description);
        k.model = str(more(u).model) || k.model;
        k.state = str(more(u).state) || k.state;
        if (more(u).cost) k.cost = +more(u).cost || 0;
        if (u.state) {
          k.doing = u.state.state === 'running';
          k.took = t - k.born;
          k.since = k.doing ? k.born : 0;
          if (!k.doing) k.items.at(-1)?.md?.end();
        }
        this.touch(k);
        break;
      }
      case 'session_message':
        add({ k: 'user', text: list(u.content).map(textOf).join('\n\n'), pics: [], how: '' });
        break;
      default:
        return;
    }
    this.touch(c);
  }
  call(c, u, t) {
    t = more(u).at || t;
    const to = c.loading || c, id = u.toolCallId;
    let k = to.calls.get(id);
    if (!k) {
      let r = to.items.at(-1);
      if (r?.k !== 'run') {
        r?.md?.end();
        to.items.push(r = { k: 'run', parts: [], open: false });
      }
      k = { call: id, run: r, t0: t, status: 'pending', text: '', diffs: [], n: r.parts.length };
      to.calls.set(id, k);
      r.parts.push(k);
    }
    for (const f of ['name', 'kind', 'title']) if (str(u[f])) k[f] = u[f];
    if (u.rawInput && typeof u.rawInput === 'object') k.input = u.rawInput;
    if (u.status) k.status = str(u.status);
    if (Array.isArray(u.content)) {
      const d = u.content.filter((x) => x?.type === 'diff').map((x) => ({
        path: str(x.path),
        old: str(x.oldText),
        now: str(x.newText),
        fresh: x.oldText == null,
      }));
      if (d.length) {
        k.diffs = d;
        k.piece = !!u.title && !!k.input && (k.input.old_string !== undefined || Array.isArray(k.input.edits));
        for (const x of d) {
          x.piece = k.piece;
          x.again = !!more(u).at;
        }
      }
      k.text = u.content.filter((x) => x?.type === 'content').map((x) => textOf(x.content)).join('\n');
    }
    const raw = u.rawOutput;
    if (typeof raw === 'string') {
      k.out = raw;
      // a saved change is told in pieces, and its result has it with its lines
      const made = k.piece && k.status === 'completed' && unified(raw);
      if (made) k.diffs = [{ ...k.diffs[0], made }];
    } else if (raw && typeof raw === 'object') {
      k.out = str(raw.output);
      k.code = raw.exitCode;
    }
    // a saved call tells how it ended in its last line
    const end = k.kind === 'execute' && k.out?.match(/\n?\[exit (\d{1,3}), [\d.]+s\]\s*$/);
    if (end && k.code === undefined) {
      k.code = +end[1];
      k.out = k.out.slice(0, end.index);
    }
    const on = k.status === 'pending' || k.status === 'in_progress';
    k.live = on;
    if (!k.live) k.t1 = t;
    k.run.dirty = true;
    this.moved.add(c);
    return k;
  }
}
export const busy = (c) => c.of ? !!c.doing : c.turns.size > 0;
export const asksOf = (c) => [...c.asks.values(), ...c.kids.flatMap((k) => [...k.asks.values()])];
