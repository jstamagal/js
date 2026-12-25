import { asksOf, busy, Chats, more, refused, rootOf, why, Wire } from './acp.js';
import { Stage } from './engine.js';
import { el } from './md.js';
import { change, clock, lines, short, Talk } from './talk.js';
import { dress, themes } from './themes.js';

const store = (k, v) => {
  try {
    return v === undefined
      ? localStorage.getItem(k)
      : v === null
      ? localStorage.removeItem(k)
      : localStorage.setItem(k, v);
  } catch {
    return null;
  }
};
const mine = (k, v) => {
  try {
    return v === undefined ? sessionStorage.getItem(k) : sessionStorage.setItem(k, v);
  } catch {
    return null;
  }
};

const root = document.querySelector('.js'), $ = (s) => root.querySelector(s), box = $('.talk');
const S = {
  chat: null,
  side: matchMedia('(min-width:1200px)').matches,
  file: '',
  menu: '',
  sheet: '',
  look: store('look') || 'exit',
  alive: store('alive') !== 'no',
  off: false,
  cwd: '',
  home: '',
  query: '',
  hits: null,
  dir: '',
  skew: 0,
  pics: [],
  drafts: JSON.parse(mine('drafts') || '{}'),
  opt: '',
  pick: 0,
};
const chats = new Chats(), now = () => Date.now() + S.skew;
const b = (words, onclick, more = {}) =>
  el(
    'button',
    { type: 'button', onclick, ...more, className: 'b ' + (more.className || '') },
    el('s', null, '['),
    ' ',
    ...[words].flat(),
    ' ',
    el('s', null, ']'),
  );
const glass = (kind, r, plain) =>
  el('canvas', { 'data-glass': kind, 'data-r': r, 'data-plain': plain ? '' : null, ariaHidden: 'true' });
const fam = (name) =>
  el('i', {
    className: 'fam',
    'data-f': /claude|opus|sonnet|haiku/i.test(name)
      ? 'CLAUDE'
      : /deepseek/i.test(name)
      ? 'DEEPSEEK'
      : /minimax/i.test(name)
      ? 'MINIMAX'
      : /qwen/i.test(name)
      ? 'QWEN'
      : null,
  });
const tokens = (n) => n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1000 ? Math.round(n / 1000) + 'k' : String(n);
const ago = (t) => {
  const s = (now() - t) / 1000;
  if (!t) return '';
  if (s < 60) return 'now';
  if (s < 3600) return Math.floor(s / 60) + 'm';
  if (s < 86400) return Math.floor(s / 3600) + 'h';
  const d = new Date(t);
  return s < 6 * 86400
    ? d.toLocaleDateString('en', { weekday: 'short' }).toLowerCase()
    : d.toLocaleDateString('en', { day: 'numeric', month: 'short' }).toLowerCase();
};
const home = (p) => S.home && (p + '/').startsWith(S.home + '/') ? '~' + p.slice(S.home.length) : p;
// put new kids in a box when what they show has changed, and leave the focus where it was
const fill = (e, sig, kids) => {
  if (e.sig === sig) return false;
  e.sig = sig;
  const f = e.contains(document.activeElement) ? document.activeElement.dataset.k : null, top = e.scrollTop;
  e.replaceChildren(...kids().filter(Boolean));
  if (f) e.querySelector(`[data-k="${CSS.escape(f)}"]`)?.focus({ preventScroll: true });
  e.scrollTop = top;
  return true;
};

// ---- the panes
const left = el(
  'nav',
  { className: 'pane left chats', ariaLabel: 'Chats' },
  glass('clear', '4 26 34 16'),
  el('h2', { className: 'cap', 'data-cap': '' }, '[ chats ]'),
  b('new', () => open('folder'), { className: 'x' }),
  el(
    'div',
    { className: 'seek' },
    el('input', {
      className: 'find',
      type: 'search',
      placeholder: 'search',
      ariaLabel: 'Search the chats',
      autocomplete: 'off',
      spellcheck: false,
      oninput: (e) => seek(e.target.value),
      onkeydown: (e) => {
        if (e.key === 'Enter') left.querySelector('.chat')?.click();
        if (e.key === 'Escape' && e.target.value) {
          e.stopPropagation();
          seek(e.target.value = '');
        }
      },
    }),
  ),
  el('div', { className: 'in' }),
  el('div', { className: 'wins' }),
);
const right = el(
  'aside',
  { className: 'pane right', ariaLabel: 'Changes', hidden: true },
  glass('dense', '4 26 34 16'),
  el('h2', { className: 'cap', 'data-cap': '' }, '[ changes ]'),
  b('hide', () => {
    S.side = false;
    S.sheet = '';
    paint();
  }, { className: 'x wide' }),
  el('div', { className: 'in' }, el('ul', { className: 'files' }), el('div', { className: 'diff roll', tabIndex: 0 })),
);
const tab = el(
  'div',
  { className: 'pane tab wide', hidden: true },
  glass('clear', '17 17 17 17', true),
  b(['changes ', el('span', { className: 'plus' }), ' ', el('span', { className: 'minus' })], () => {
    S.side = true;
    paint();
  }),
);
const session = el(
  'section',
  { className: 'pane sheet', ariaLabel: 'Session', hidden: true },
  glass('dense', '4 26 30 26'),
  el('h2', { className: 'cap', 'data-cap': '' }, '[ session ]'),
  el('div', { className: 'in roll' }),
);
const menu = el(
  'div',
  { className: 'pane menu', role: 'group', ariaLabel: 'Model, effort and agent', hidden: true },
  glass('dense', '16 26 26 4'),
  el('div', { className: 'in' }),
);
const cmds = el(
  'div',
  { className: 'pane menu cmds', role: 'listbox', ariaLabel: 'Commands', hidden: true },
  glass('dense', '16 26 26 4'),
  el('div', { className: 'in' }),
);
const looks = el(
  'div',
  { className: 'pane menu looks', role: 'group', ariaLabel: 'Themes', hidden: true },
  glass('dense', '16 26 26 4'),
  el('div', { className: 'in' }),
);
const folder = el(
  'div',
  { className: 'pane menu folder', role: 'group', ariaLabel: 'Folder of the new chat', hidden: true },
  glass('dense', '16 26 26 4'),
  el('h3', null, 'new chat in'),
  el('input', {
    className: 'find',
    placeholder: 'a folder: ~/project',
    ariaLabel: 'Folder',
    autocomplete: 'off',
    spellcheck: false,
    autocapitalize: 'off',
    oninput: (e) => {
      S.dir = e.target.value;
      paint();
    },
    onkeydown: (e) => {
      const to = typed() || folders()[0];
      if (e.key === 'Enter' && to) fresh(to);
    },
  }),
  el('div', { className: 'in' }),
);
const asks = el(
  'section',
  { className: 'pane question', role: 'alertdialog', ariaLabel: 'js asks', hidden: true },
  glass('dense', '4 26 34 16'),
  el('h2', { className: 'cap', 'data-cap': '' }, '[ js asks ]'),
  el('div', { className: 'in' }),
);
const away = el('button', {
  type: 'button',
  className: 'away',
  ariaLabel: 'Close',
  hidden: true,
  onclick: () => {
    S.sheet = S.menu = '';
    paint();
  },
});
const say = el('textarea', {
  rows: 1,
  ariaLabel: 'Message',
  autocomplete: 'off',
  spellcheck: false,
  enterKeyHint: 'send',
});
const send = b(el('span', null, 'send'), null, { className: 'go', type: 'submit' }),
  stop = b('stop', () => halt(), { className: 'go' });
const facts = el('dl', { className: 'facts wide' }),
  hold = el('div', { className: 'hold thin' }),
  strip = el('div', { className: 'cap', 'data-cap': '' }),
  pinned = el('div', { className: 'pinned' }),
  trouble = el('div', { className: 'trouble', role: 'status', hidden: true });
const form = el(
  'form',
  {
    className: 'pane sayit',
    ariaLabel: 'Message',
    onsubmit: (e) => {
      e.preventDefault();
      speak();
    },
  },
  glass('clear', '4 26 34 16'),
  strip,
  el('div', { className: 'line' }, el('i', { className: 'm' }, '❯'), say, el('div', { className: 'acts' }, send, stop)),
  pinned,
  trouble,
  facts,
  hold,
);
const look = el(
  'div',
  { className: 'pane look wide', role: 'group', ariaLabel: 'Look' },
  glass('clear', '22 22 22 22', true),
);
root.append(away, left, right, tab, look, session, looks, menu, folder, cmds, form, asks);

// ---- the drawing behind it. It moves while js works, and only then
let all = new Map(), worn = null;
const stage = new Stage(root);
stage.alive = false;
const sized = new ResizeObserver(() => {
  root.style.setProperty('--say', form.offsetHeight + 'px');
  stage.sync();
});
for (const p of root.querySelectorAll('.pane')) sized.observe(p);
function wear(name, at) {
  const R = all.get(name) || all.get('exit');
  if (!R) return;
  if (worn !== R) {
    worn = R;
    dress(root, R);
    document.documentElement.style.background = root.style.getPropertyValue('--COLOR_BACKGROUND');
    store('worn', JSON.stringify(R));
    stage.strength = R.WEB_GLASS;
    stage.theme(R, at);
  }
}
try {
  const R = JSON.parse(store('worn'));
  if (R?.COLOR_BACKGROUND) {
    worn = R;
    dress(root, R);
    stage.strength = R.WEB_GLASS;
    stage.theme(R);
  }
} catch {}
document.fonts?.ready.then(() => stage.fit());
const thin = matchMedia('(max-width:759px),(max-height:560px)');
function shape() {
  const p = thin.matches;
  root.classList.toggle('phone', p);
  left.className = p ? 'pane sheet chats' : 'pane left chats';
  right.className = p ? 'pane sheet' : 'pane right';
  for (
    const [e, r] of [[left, p ? '4 26 30 26' : '4 26 34 16'], [right, p ? '4 26 30 26' : '4 26 34 16'], [
      form,
      p ? '26 26 30 30' : '4 26 34 16',
    ]]
  ) e.querySelector('canvas').dataset.r = r;
  S.sheet = S.menu = '';
  for (const e of root.querySelectorAll('.in,.cap')) delete e.sig;
  stage.fit();
  talk.measure();
  paint();
}

// ---- talking to js
const talk = new Talk(box, {
  now,
  waiting: (c) => waiting.filter((w) => w.chat === c.id),
});
// the scenery rests while you scroll, but not while the talk follows its own end
document.removeEventListener('scroll', stage.rest, true);
document.addEventListener('scroll', () => {
  if (!talk.stick) stage.rest();
}, true);
// what you said and the server has not repeated yet, before this page was loaded again too
let waiting = JSON.parse(mine('waiting') || '[]').map((w) => ({ ...w, k: 'user', old: true })),
  due = false,
  live = false;
const paint = () => {
  if (!due) {
    due = true;
    requestAnimationFrame(() => {
      due = false;
      draw();
    });
  }
};
const wire = new Wire((got) => {
  for (const e of got) {
    if (e.hello) {
      S.skew = e.hello.now - Date.now();
      S.cwd = e.hello.cwd;
      S.home = e.hello.home;
      S.last = e.hello.last;
      S.off = false;
      if (!S.last) live = true;
      continue;
    }
    chats.take(e);
    if (e.line.method && e.side === '>' && waiting.length) waiting = waiting.filter((w) => w.id !== e.line.id);
    if (e.side === '<' && !e.line.method) {
      const w = wire.waits.get(e.line.id);
      if (w) {
        wire.waits.delete(e.line.id);
        e.line.error ? w.no(e.line.error) : w.ok(e.line.result);
      }
    }
    if (e.n >= S.last) live = true;
  }
  if (live) {
    for (const w of waiting.toReversed()) if (w.old) giveBack(w);
    begin();
    if (!gather) gather = setTimeout(settle, Math.max(0, settled + 30 - performance.now()));
  }
}, () => {
  S.off = true;
  paint();
});
const here = () => rootOf(chats.map.get(S.chat));
// words that stream in are drawn thirty times a second: nobody reads faster, and every drawing costs
let gather = 0, settled = 0;
function settle() {
  gather = 0;
  settled = performance.now();
  const c = chats.map.get(S.chat);
  if (S.chat && !c && S.main) goTo(S.main); // told again: its subagents have new names
  if (chats.moved.size) {
    if (!c || chats.moved.has(c)) talk.later();
    chats.moved.clear();
    headline();
    paint();
  }
}
// the first thing after js comes up: shake hands, ask what chats there are, open one
async function begin() {
  if (!chats.up || chats.hello && !chats.caps || S.begun === chats.up) return;
  const up = chats.up;
  if (!chats.hello) {
    chats.hello = true;
    await wire.call('initialize', {
      protocolVersion: 1,
      clientInfo: { name: 'js-web', version: '1' },
      clientCapabilities: {
        _meta: { js: true },
        fs: { readTextFile: false, writeTextFile: false },
        terminal: false,
        session: { compaction: {}, notices: {}, configOptions: {} },
        subagents: {},
      },
    }).catch(() => {});
  }
  if (S.begun === up) return;
  S.begun = up;
  await list();
  // a second tab, or the phone, comes to where the talk is
  const last = S.chat || mine('chat') ||
    [...chats.map.values()].filter((c) => !c.of && c.items.length).sort((x, y) =>
      busy(y) - busy(x) || (y.since || y.when) - (x.since || x.when)
    )[0]?.id;
  last ? goTo(last) : fresh();
}
const list = (cursor) => wire.call('session/list', cursor ? { cursor } : {}).catch(() => {});
const listed = (id) => (S.hits || []).concat(chats.listed).find((s) => s.sessionId === id);
// a js in a terminal has it: it is read here, and written there
const elsewhere = (c) => !!c && !busy(c) && !!more(chats.listed.find((s) => s.sessionId === c.id)).open;
let asking = 0;
function seek(words) {
  S.query = words.trim();
  clearTimeout(asking);
  if (!S.query) S.hits = null;
  else {
    asking = setTimeout(async () => {
      const q = S.query, r = await wire.call('session/list', { _meta: { js: { query: q } } }).catch(() => null);
      if (r && q === S.query) S.hits = r.sessions;
      paint();
    }, 200);
  }
  paint();
}
// what is said in the terminal comes here too, and the box opens when the terminal lets go
let watching = 0;
async function watch() {
  clearTimeout(watching);
  const c = here();
  if (document.hidden || !elsewhere(c)) return;
  const was = chats.listed.find((s) => s.sessionId === c.id)?.updatedAt;
  await list();
  const is = chats.listed.find((s) => s.sessionId === c.id);
  if (is && (is.updatedAt !== was || !more(is).open) && !c.loading) await load(c).catch(() => {});
  watching = setTimeout(watch, 4000);
}
const load = (c) =>
  wire.call('session/load', { sessionId: c.id, cwd: c.cwd || listed(c.id)?.cwd || S.cwd, mcpServers: [] });
const opened = async (c) => c.open || busy(c) || await (c.opening ??= load(c).finally(() => c.opening = null));
function show(id) {
  const old = S.chat;
  if (old && old !== id) S.drafts[old] = say.value;
  S.chat = id;
  S.main = rootOf(chats.map.get(id))?.id || id;
  mine('chat', S.main);
  S.file = '';
  S.sheet = S.menu = '';
  S.rename = false;
  if (here()?.cwd) mine('cwd', here().cwd);
  if (old === null) say.value = [S.drafts[id], say.value].filter(Boolean).join('\n');
  else if (old !== id) say.value = S.drafts[id] || '';
  grow();
  talk.show(chats.map.get(id));
  talk.later();
  paint();
  if (S.eager) {
    S.eager = false;
    speak();
  }
}
async function goTo(id) {
  const c = chats.get(id);
  show(id);
  if (!c.of && chats.up) {
    try {
      await opened(c);
    } catch {
      // nothing was said in it, and js keeps no empty chat
      if (!listed(id) && !c.items.some((i) => i.k === 'user') && chats.map.delete(id) && S.chat === id) {
        S.chat = null; // what stands in the box goes along
        return fresh(mine('cwd') || S.cwd);
      }
    }
  }
  watch();
}
// Back closes what lies over the page on a phone, then goes to the chat before
let returning = false;
function trail(over) {
  const at = history.state, now = { chat: S.chat, over };
  if (returning || !S.chat || at?.chat === S.chat && at.over === over) return;
  if (at?.over && !over && at.chat === S.chat) {
    returning = true;
    history.back();
  } else if (!at || at.over || !chats.map.has(at.chat)) history.replaceState(now, '');
  else history.pushState(now, '');
}
addEventListener('popstate', ({ state }) => {
  if (!returning) {
    if (thin.matches) S.sheet = S.menu = '';
    if (state && !state.over && state.chat !== S.chat) goTo(state.chat);
  }
  returning = false;
  paint();
});
async function fresh(cwd = S.cwd) {
  const empty = [...chats.map.values()].find((c) =>
    c.blank && c.open && !c.items.length && !c.of && c.cwd === cwd && !c.turns.size
  );
  if (empty) show(empty.id);
  else {
    const was = S.chat;
    try {
      const r = await wire.call('session/new', { cwd, mcpServers: [] });
      if (S.chat !== was) return; // another chat was chosen meanwhile
      show(r.sessionId);
    } catch (e) {
      S.trouble = e?.code === -32602 ? `There is no folder ${home(cwd)}.` : why(e);
      paint();
      return;
    }
  }
  S.menu = S.sheet = S.dir = '';
  paint();
  if (!thin.matches) say.focus();
}
// words js did not take stand in the box again, before what was typed since
function giveBack(w) {
  waiting = waiting.filter((x) => x !== w);
  const at = w.old || chats.map.has(w.chat) && here()?.id !== w.chat ? w.chat : null,
    was = at ? S.drafts[at] : say.value;
  const text = [w.text, was].filter(Boolean).join('\n');
  if (at) S.drafts[at] = text;
  else say.value = text;
  S.pics = [...w.pics, ...S.pics];
  grow();
  talk.later();
  paint();
}
async function speak(command) {
  const c = here(), text = command || say.value.trim();
  if (!text && !S.pics.length || elsewhere(c)) return;
  if (!c) {
    S.eager = true; // js is still coming up
    return;
  }
  if (!chats.up) return wire.start();
  const w = { id: wire.id(), chat: c.id, k: 'user', text, pics: command ? [] : S.pics, how: 'unsent' };
  if (!command) {
    say.value = '';
    S.pics = [];
    S.past = null;
  }
  if (S.chat !== c.id) show(c.id);
  waiting.push(w);
  grow();
  talk.toEnd();
  paint();
  try {
    await opened(c);
    const r = await wire.call('session/prompt', {
      sessionId: c.id,
      prompt: [
        ...(text ? [{ type: 'text', text }] : []),
        ...w.pics.map((url) => ({
          type: 'image',
          mimeType: url.slice(5, url.indexOf(';')),
          data: url.slice(url.indexOf(',') + 1),
        })),
      ],
    }, w.id);
    if (refused(r)) giveBack(w);
  } catch (e) {
    if (e instanceof Error) S.trouble = why(e); // it did not get as far as js
    if (e instanceof Error || waiting.includes(w) || refused(null, e)) giveBack(w);
  }
  await list();
  watch();
}
const halt = () => {
  const c = here();
  if (c && busy(c) && !c.stopping) wire.send({ method: 'session/cancel', params: { sessionId: c.id } }).catch(() => {});
};
const answer = (ask, o) => {
  wire.send({ id: ask.id, result: { outcome: { outcome: 'selected', optionId: o.optionId } } }).catch(() => {});
};
const allowOf = (ask) => ask.options.find((o) => o?.kind === 'allow_once');
// from now on it does not ask in this chat, and what it asked is answered
const allowAll = (ask) => {
  const c = rootOf(ask.c);
  wire.call('session/set_config_option', { sessionId: c.id, configId: 'approval', value: 'all' }).then(() => {
    for (const a of asksOf(c)) if (allowOf(a)) answer(a, allowOf(a));
  }).catch((e) => {
    S.trouble = why(e);
    paint();
  });
};
const choose = (o, value) => {
  const c = here();
  if (c) wire.call('session/set_config_option', { sessionId: c.id, configId: o.id, value }).catch(() => {});
};

const working = () => [...chats.map.values()].some(busy);
// the one thing a tab in the background still shows
const headline = () => {
  const c = here(),
    t = ([...chats.map.values()].some((x) => x.asks.size) ? '? ' : c && busy(c) ? '● ' : '') +
      (c ? titleOf(c) + ' · js' : 'js');
  if (document.title !== t) document.title = t;
};

// ---- what is on the screen
const titleOf = (c) =>
  c.title || c.items.find((i) => i.k === 'user')?.text.split('\n', 1)[0].slice(0, 80) || 'new chat';
const stateOf = (c) => asksOf(c).length ? 'asks' : busy(c) ? 'running' : '';
const option = (c, id) => c?.options.find((o) => o?.id === id && Array.isArray(o.options));
const flat = (o) => o.options.flatMap((x) => Array.isArray(x.options) ? x.options : [x]);
const named = (o) =>
  o ? String(flat(o).find((x) => x.value === o.currentValue)?.name ?? o.currentValue).replace(/ \(default\)$/, '') : '';
const modelOf = (c) => c.model || named(option(c, 'model'));
const brief = (m) => m.split('/').at(-1);
function draw() {
  const c = chats.map.get(S.chat),
    h = here(),
    on = h && busy(h),
    phone = thin.matches,
    ask = [...chats.map.values()].flatMap((x) => [...x.asks.values()]).sort((x, y) =>
      (y.c === c) - (x.c === c) || x.t - y.t
    );
  const work = [...chats.map.values()].some((x) => !x.of && busy(x) && !asksOf(x).length) && !S.off;
  stage.want = work ? 1 : 0;
  if (stage.alive !== (work && S.alive)) {
    stage.alive = work && S.alive;
    stage.run();
  }
  headline();
  if (working() !== S.fast) beat();
  if (!S.rename) {
    const t = c ? titleOf(c) : 'js';
    fill(
      $('.head b'),
      t + !!c?.of,
      () =>
        c && !c.of
          ? [el('button', { type: 'button', title: 'give it a title', onclick: rename }, `[ ${t} ]`)]
          : [`[ ${t} ]`],
    );
  }
  if (!phone || S.sheet === 'chats') drawChats(c, h);
  left.hidden = phone && S.sheet !== 'chats';
  drawChanges(c, phone);
  drawAsks(ask);
  root.classList.toggle('asking', ask.length > 0);
  // the box you type in
  const m = option(h, 'model'),
    e = option(h, 'effort'),
    head = [fam(named(m)), el('b', null, brief(named(m)) || 'js'), ' ', el('span', null, named(e))],
    wins = h ? [h, ...h.kids] : [];
  strip.classList.toggle('strip', phone);
  strip.classList.toggle('solo', phone && wins.length < 2);
  fill(
    strip,
    [named(m), named(e), S.menu === 'model', phone && wins.map((w) => stateOf(w) + (w === c)).join()].join(),
    () =>
      phone && wins.length > 1
        ? wins.slice(0, 7).map((w, n) =>
          el(
            'button',
            {
              type: 'button',
              className: 'num',
              'data-k': 'n' + n,
              ariaCurrent: String(w === c),
              ariaLabel: `window ${n + 1}, ${n ? titleOf(w) : 'main'}`,
              onclick: () => w === c ? open('chats') : show(w.id),
            },
            String(n + 1),
            mark(w),
          )
        )
        : [
          b(head, () => open(phone ? 'session' : 'model'), {
            'data-k': 'model',
            ariaExpanded: String(S.menu === 'model'),
          }),
        ],
  );
  const lent = elsewhere(h);
  const hint = !h
    ? ''
    : !chats.up
    ? ''
    : lent
    ? 'open in a terminal. You can read along'
    : c?.of
    ? 'to the main chat'
    : on
    ? phone ? 'say something' : 'say something, it is read at the next step'
    : 'what next?';
  if (say.placeholder !== hint) say.placeholder = hint;
  say.readOnly = lent;
  send.querySelector('span').textContent = on ? 'steer' : 'send';
  stop.hidden = !on;
  send.hidden = lent || phone && on && !say.value.trim() && !S.pics.length;
  if (phone && !send.hidden && on) stop.hidden = true;
  stop.disabled = !!h?.stopping;
  const bad = S.off
    ? 'No line to js. Trying again.'
    : chats.up === null && live
    ? `js is not running. ${chats.gone.split('\n').at(-1)}`
    : S.trouble || '';
  trouble.hidden = !bad;
  fill(
    trouble,
    bad,
    () => [
      bad,
      live && !chats.up && !S.off ? b('start it', () => wire.start()) : S.trouble && bad === S.trouble
        ? b('ok', () => {
          S.trouble = '';
          paint();
        })
        : null,
    ],
  );
  drawPins();
  const f = [];
  if (h?.size) f.push(['ctx', tokens(h.used), ` of ${tokens(h.size)}`]);
  if (h?.cache != null) f.push(['cache', h.cache + '%']);
  if (h?.cost) f.push(['cost', '$' + h.cost.toFixed(2)]);
  const took = h ? h.took + (on ? now() - h.since : 0) : 0;
  if (took >= 1000) f.push(['time', clock(took)]);
  const rows = () =>
    f.map(([k, v, s]) =>
      el(
        'div',
        null,
        el('dt', null, k),
        el('dd', { className: k === 'cost' ? 'money' : '', 'data-f': k }, v, s ? el('small', null, s) : null),
      )
    );
  const d = new Date();
  fill(
    facts,
    f.join() + d.getMinutes(),
    () => [
      ...rows(),
      el(
        'div',
        { className: 'hh' },
        el('dd', null, el('small', null, `${d.getHours()}:${String(d.getMinutes()).padStart(2, '0')}`)),
      ),
    ],
  );
  const n = total(h), full = h?.size ? Math.round(100 * h.used / h.size) + '%' : '';
  if (phone) {
    fill(hold, [S.sheet, n.add, n.del, full, h?.cost, ask.length].join(), () => [
      b('chats', () => open('chats'), { 'data-k': 'h1', ariaExpanded: String(S.sheet === 'chats') }),
      n.files
        ? b(
          [
            el('span', { className: 'plus' }, '+' + n.add),
            n.del ? ' ' : '',
            n.del ? el('span', { className: 'minus' }, '−' + n.del) : '',
          ],
          () => open('changes'),
          { 'data-k': 'h2', ariaLabel: 'Changes', ariaExpanded: String(S.sheet === 'changes') },
        )
        : null,
      b(
        [
          fam(named(m)),
          el('span', { className: 'q' }, full ? 'ctx' : 'session'),
          full ? ' ' : '',
          el('span', { className: 'v' }, full),
          h?.cost ? el('span', { className: 'money' }, '$' + h.cost.toFixed(2)) : '',
        ],
        () => open('session'),
        {
          'data-k': 'h3',
          ariaLabel: 'Session: model, effort, cost and look',
          ariaExpanded: String(S.sheet === 'session'),
        },
      ),
    ]);
  }
  session.hidden = !phone || S.sheet !== 'session';
  menu.hidden = S.menu !== 'model' || lent;
  looks.hidden = S.menu !== 'looks' || phone;
  folder.hidden = S.menu !== 'folder';
  if (!folder.hidden) fill(folder.lastChild, [S.dir, ...folders()].join('\n'), pickFolder);
  if (!menu.hidden) fill(menu.lastChild, JSON.stringify([h?.options, S.opt]), () => options(h));
  if (!session.hidden) {
    fill(
      session.lastChild,
      JSON.stringify([h?.options, S.opt, S.look, S.alive, f, all.size]),
      () => [
        el('dl', { className: 'facts' }, ...rows()),
        ...options(h),
        el('h3', null, 'look'),
        el('div', { className: 'eff' }, ...[...all.keys()].map(lookButton), alive()),
      ],
    );
  }
  const first = [...all].filter(([, R]) => !R.js).slice(0, 4).map(([k]) => k),
    worn4 = first.includes(S.look) ? first : [...first.slice(0, 2), S.look];
  fill(
    look,
    [S.look, S.alive, all.size, S.menu === 'looks'].join(),
    () => [
      look.firstChild,
      ...worn4.map(lookButton),
      el('button', {
        type: 'button',
        className: 'b',
        'data-k': 'more',
        ariaLabel: 'All themes',
        ariaExpanded: String(S.menu === 'looks'),
        onclick: () => open('looks'),
      }, 'more'),
      alive(),
    ],
  );
  if (!looks.hidden) {
    fill(looks.lastChild, S.look + all.size, () => [
      el('h3', null, 'the page’s own'),
      ...[...all].filter(([, R]) => !R.js).map(swatch),
      el('h3', null, 'js themes'),
      ...[...all].filter(([, R]) => R.js).map(swatch),
    ]);
  }
  away.hidden = !(phone && (S.sheet || S.menu));
  trail(!away.hidden);
  root.dataset.sheet = phone && S.sheet ? 'yes' : 'no';
  drawCommands(h);
  stage.sync();
}
const mark = (c) => {
  const s = stateOf(c) || (c.of ? c.state || 'done' : '');
  return el(
    'span',
    { className: 'mark', 'data-s': s, title: s },
    { running: '●', asks: '?', done: '✓', failed: '✕', stopped: '■' }[s] || '·',
  );
};
function drawChats(c, h) {
  const rows = S.hits
    ? []
    : [...chats.map.values()].filter((x) =>
      !x.of && !chats.listed.some((s) => s.sessionId === x.id) && (x.items.length || x === h)
    ).map((x) => ({ id: x.id, title: titleOf(x), cwd: x.cwd, t: x.when || now() })).reverse();
  for (const s of S.hits || chats.listed) {
    const x = chats.map.get(s.sessionId);
    rows.push({
      id: s.sessionId,
      title: String(x?.title || s.title || '') || 'new chat',
      cwd: String(s.cwd || ''),
      t: Math.max(x?.when || 0, Date.parse(s.updatedAt) || 0),
      open: !!more(s).open,
    });
  }
  const wins = h?.kids.length ? [h, ...h.kids] : [],
    when = (r) => {
      const s = chats.map.get(r.id), k = s && stateOf(s);
      return k === 'asks'
        ? ['asks', 'asks you']
        : k === 'running'
        ? ['running', '●']
        : r.open
        ? ['open', 'in a terminal']
        : ['old', ago(r.t)];
    };
  const view = rows.map((r) => [r.id, r.title, ...when(r), r.cwd]),
    took = (w) => clock(w.took + (w.since ? now() - w.since : 0));
  fill(
    left.querySelector('.in'),
    JSON.stringify([view, S.hits && S.query, h?.id, chats.more]),
    () => [
      S.hits && !view.length ? el('p', { className: 'grp' }, 'no chat says that') : null,
      ...view.map(([id, t, k, w, dir]) =>
        el(
          'button',
          {
            type: 'button',
            className: 'chat',
            'data-k': id,
            ariaCurrent: String(id === h?.id),
            onclick: () => goTo(id),
          },
          el('span', { className: 't' }, t),
          el('span', { className: 'w ' + k }, w),
          el('span', { className: 'd', title: dir }, '\u2066' + home(dir) + '\u2069'),
        )
      ),
      chats.more && !S.hits ? el('p', { className: 'grp' }, b('older', () => list(chats.more))) : null,
    ],
  );
  left.lastChild.hidden = !wins.length;
  fill(
    left.lastChild,
    JSON.stringify([c?.id, wins.map((w) => [w.id, titleOf(w), stateOf(w), w.state, modelOf(w), w.used, w.cost])]),
    () => [
      el(
        'h2',
        { className: 'name' },
        el('i', { className: 'lead' }),
        el('b', null, '[ windows ]'),
        el('i', { className: 'wire' }),
      ),
      ...wins.map((w, n) =>
        el(
          'button',
          {
            type: 'button',
            className: 'win',
            'data-k': 'w' + w.id,
            'data-deep': w.deep ? 'yes' : 'no',
            ariaCurrent: String(w === c),
            title: [w.agent, modelOf(w)].filter(Boolean).join(', '),
            onclick: () => show(w.id),
          },
          el('span', { className: 'n' }, String(n + 1)),
          el('span', { className: 't' }, n ? titleOf(w) : 'main'),
          mark(w),
          el(
            'span',
            { className: 'f' },
            el(
              'u',
              null,
              fam(modelOf(w)),
              [n ? (w.agent || '').split('/').at(-1) : '', brief(modelOf(w))].filter(Boolean).join(' '),
            ),
            el('span', null, w.used ? tokens(w.used) : ''),
            el('span', null, w.cost ? '$' + w.cost.toFixed(2) : ''),
            el('span', { 'data-took': w.id }),
          ),
        )
      ),
    ],
  );
  for (const e of left.querySelectorAll('[data-took]')) {
    const t = took(chats.map.get(e.dataset.took));
    if (e.textContent !== t) e.textContent = t;
  }
}

// what this chat changed: one entry a file. Changes that follow on each other become one
function changed(c) {
  if (!c) return [];
  let sum = 0;
  const calls = [c, ...(c.kids || [])].flatMap((x) => [...x.calls.values()]).filter((k) =>
    k.diffs.length && k.status === 'completed'
  );
  for (const k of calls) sum += k.t1 + k.diffs.length;
  if (c.made?.sum === sum && c.made.n === calls.length) return c.made.files;
  const by = new Map();
  for (const k of calls) {
    for (const d of k.diffs) {
      const f = by.get(d.path) || by.set(d.path, []).get(d.path), l = f.at(-1);
      if (l && l.now === d.old) f[f.length - 1] = { path: d.path, old: l.old, now: d.now, fresh: l.fresh };
      else f.push(d);
    }
  }
  const files = [...by].map(([path, ds]) => ({
    path,
    ds,
    add: ds.reduce((a, d) => a + change(d).add, 0),
    del: ds.reduce((a, d) => a + change(d).del, 0),
  }));
  c.made = { sum, n: calls.length, files };
  return files;
}
const total = (c) =>
  changed(c).reduce((a, f) => ({ add: a.add + f.add, del: a.del + f.del, files: a.files + 1 }), {
    add: 0,
    del: 0,
    files: 0,
  });
function drawChanges(c, phone) {
  const files = changed(rootOf(c)), f = files.find((x) => x.path === S.file) || files.at(-1), n = total(rootOf(c));
  right.hidden = !files.length || (phone ? S.sheet !== 'changes' : !S.side);
  tab.hidden = phone || !files.length || S.side;
  if (!tab.hidden) {
    tab.querySelector('.plus').textContent = '+' + n.add;
    tab.querySelector('.minus').textContent = n.del ? '−' + n.del : '';
  }
  if (right.hidden) return;
  fill(
    right.querySelector('.files'),
    files.map((x) => [x.path, x.add, x.del, x === f]).join('\n'),
    () =>
      files.map((x) =>
        el(
          'li',
          null,
          el(
            'button',
            {
              type: 'button',
              className: 'file',
              'data-k': x.path,
              title: x.path,
              ariaCurrent: String(x === f),
              onclick: () => {
                S.file = x.path;
                paint();
              },
            },
            el('span', { className: 'p' }, '\u2066' + short(x.path, rootOf(c).cwd) + '\u2069'),
            el('span', { className: 'plus' }, '+' + x.add),
            x.del ? el('span', { className: 'minus' }, '−' + x.del) : null,
          ),
        )
      ),
  );
  const d = right.querySelector('.diff'), key = f.path + f.add + ' ' + f.del + c.made?.sum;
  if (d.sig === key) return;
  const stay = d.path === f.path;
  d.path = f.path;
  const at = d.scrollTop;
  fill(d, key, () => {
    const l = f.ds.flatMap((x) => change(x).lines);
    return [
      lines(l.slice(0, 1500)),
      l.length > 1500
        ? el(
          'p',
          { className: 'aside' },
          `${(l.length - 1500).toLocaleString('en')} more lines. The call in the talk has them all.`,
        )
        : null,
    ];
  });
  d.scrollTop = stay ? at : 0;
}

// what you say yes to is what it is: characters that hide or turn the text around are named
const plain = (s) =>
  String(s).replace(
    /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\u{e0000}-\u{e007f}]/gu,
    (c) => `‹U+${c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}›`,
  );
// js asks. Not to be missed, and not to be hit by a finger that was on its way elsewhere
const QUESTION = {
  execute: 'run this?',
  edit: 'change this file?',
  read: 'read this?',
  delete: 'delete this?',
  fetch: 'fetch this?',
  search: 'search for this?',
};
function drawAsks(list) {
  asks.hidden = !list.length;
  if (!list.length) {
    asks.lastChild.sig = '';
    return;
  }
  const a = list[0], k = a.call, c = a.c, top = rootOf(c), since = performance.now();
  fill(asks.lastChild, [a.id, list.length, titleOf(top), a.whole].join(), () => {
    const input = k.input ?? {}, made = k.diffs.length, gone = [], near = (p) => short(String(p), top.cwd);
    const what = String(made ? near(k.diffs[0].path) : input.command || k.title || k.name || '');
    const upTo = (max, all, unit) => {
      if (a.whole || all.length <= max) return all;
      gone.push(`${(all.length - max).toLocaleString('en')} more ${unit}`);
      return all.slice(0, max);
    };
    const said = upTo(20000, plain(what), 'characters'),
      diffs = upTo(20, k.diffs, 'changes').map((d) => upTo(400, change(d).lines, 'lines')),
      other = k.kind === 'other' || !k.kind,
      // what the call holds beside what stands above
      rest = other
        ? []
        : Object.keys(input).filter((name) =>
          made
            ? !['file_path', 'path', 'content', 'old_string', 'new_string'].includes(name) &&
              !(name === 'edits' && input.edits.length === made && input.edits.every((e) => !e.replace_all))
            : name === 'command'
            ? what !== input.command
            : ![input[name], near(input[name]), home(String(input[name]))].some((v) => what.endsWith(' ' + v))
        ),
      raw = other || a.whole && rest.length ? upTo(20000, plain(JSON.stringify(input, null, 1)), 'characters') : '';
    if (!a.whole) {
      if (diffs.flat().some((l) => l.text.length > 2000)) gone.push('the end of long lines');
      gone.push(...rest.map(plain));
    }
    return [
      el('h3', null, QUESTION[k.kind] || `use ${k.name || 'this tool'}?`),
      el(
        'p',
        { className: 'where' },
        [
          top !== here() ? `in “${titleOf(top)}”` : '',
          c.of ? `helper “${titleOf(c)}”` : '',
          list.length > 1 ? `1 of ${list.length}` : '',
        ].filter(Boolean).join(', '),
      ),
      el(
        'div',
        { className: 'what roll', tabIndex: 0 },
        el('pre', null, said),
        ...diffs.map((d) =>
          el('div', { className: 'diff' }, lines(d.map((l) => ({ ...l, text: plain(l.text) })), a.whole))
        ),
        raw ? el('pre', null, raw) : null,
      ),
      gone.length
        ? el(
          'p',
          { className: 'where' },
          `not shown: ${gone.join(', ')} `,
          b('show it all', () => {
            a.whole = true;
            paint();
          }),
        )
        : null,
      el(
        'div',
        { className: 'acts' },
        ...a.options.map((o) =>
          b(String(o?.name || o?.optionId).toLowerCase(), () => {
            if (performance.now() - since > 350) answer(a, o);
          }, { className: /reject/.test(o?.kind) ? 'no' : '' })
        ),
        allowOf(a) && option(top, 'approval')
          ? b('allow everything', () => {
            if (performance.now() - since > 350) allowAll(a);
          }, { title: 'js asks no more in this chat' })
          : null,
      ),
    ];
  });
}

// ---- menus
function open(what) {
  const m = ['model', 'looks', 'folder'].includes(what);
  if (m) {
    S.menu = S.menu === what ? '' : what;
    S.sheet = '';
  } else {
    S.sheet = S.sheet === what ? '' : what;
    S.menu = '';
  }
  S.opt = '';
  S.pick = 0;
  S.dir = '';
  paint();
  if (what === 'folder' && S.menu) {
    const i = folder.querySelector('input');
    i.value = '';
    folder.hidden = false;
    i.focus();
  }
}
// where a new chat works: a folder that has chats, or one you type
const folders = () => {
  const q = S.dir.toLowerCase();
  return [...new Set([here()?.cwd || S.cwd, S.cwd, ...chats.listed.map((s) => String(s.cwd || ''))])].filter((d) =>
    d && (d.toLowerCase().includes(q) || home(d).toLowerCase().includes(q))
  ).slice(0, 60);
};
const typed = () => {
  const d = S.dir.trim();
  return /^[~/]/.test(d) ? d.replace(/^~(?=\/|$)/, S.home).replace(/(.)\/+$/, '$1') : '';
};
function pickFolder() {
  const to = typed(), all = folders();
  return [to && !all.includes(to) ? to : '', ...all].filter(Boolean).map((d) =>
    el(
      'button',
      { type: 'button', className: 'opt', 'data-k': d, title: d, onclick: () => fresh(d) },
      el('span', { className: 'n' }, home(d)),
    )
  );
}
function options(c) {
  if (elsewhere(c)) return [];
  return (c?.options || []).filter((o) => o && Array.isArray(o.options)).flatMap((o) => {
    const xs = flat(o), long = xs.length > 8, key = (x) => String(x.name ?? x.value);
    const pick = (x) => () => {
      choose(o, x.value);
      if (long) {
        S.menu = '';
        S.opt = '';
      }
      paint();
    };
    if (xs.length > 1 && xs.length <= 9 && xs.every((x) => key(x).length < 20)) {
      return [
        el('h3', null, String(o.name).toLowerCase()),
        el(
          'div',
          { className: 'eff' },
          ...xs.map((x) =>
            el('button', {
              type: 'button',
              className: 'pickme',
              'data-k': o.id + x.value,
              ariaPressed: String(x.value === o.currentValue),
              onclick: pick(x),
            }, key(x))
          ),
        ),
      ];
    }
    const q = S.opt.toLowerCase(), hit = xs.filter((x) => q.split(' ').every((w) => key(x).toLowerCase().includes(w)));
    return [
      el('h3', null, String(o.name).toLowerCase()),
      long
        ? el('input', {
          className: 'find',
          'data-k': 'find',
          placeholder: `find one of ${xs.length}`,
          value: S.opt,
          ariaLabel: 'Find',
          oninput: (e) => {
            S.opt = e.target.value;
            paint();
          },
        })
        : null,
      ...hit.slice(0, 60).map((x) =>
        el(
          'button',
          {
            type: 'button',
            className: 'opt',
            'data-k': o.id + x.value,
            ariaPressed: String(x.value === o.currentValue),
            title: key(x),
            onclick: pick(x),
          },
          o.id === 'model' ? fam(key(x)) : null,
          el('span', { className: 'n' }, key(x)),
          price(x) ? el('span', { className: 'pr', title: 'dollars per million tokens in and out' }, price(x)) : null,
        )
      ),
    ];
  });
}
const price = (x) => {
  const p = more(x).price;
  return p?.some(Boolean) ? p.map((n) => '$' + +n.toFixed(2)).join(' in, ') + ' out' : '';
};
const swap = (name, e) => {
  const r = e.currentTarget.getBoundingClientRect();
  S.look = name;
  store('look', name);
  wear(name, [(r.x + r.width / 2) / innerWidth, (r.y + r.height / 2) / innerHeight]);
  paint();
};
const lookButton = (n) =>
  el('button', {
    type: 'button',
    className: 'pickme',
    'data-k': 'l' + n,
    ariaPressed: String(n === S.look),
    onclick: (e) => swap(n, e),
  }, n);
const alive = () =>
  el('button', {
    type: 'button',
    className: 'b',
    'data-k': 'alive',
    ariaPressed: String(S.alive),
    title: 'whether the drawing moves while js works',
    onclick: () => {
      S.alive = !S.alive;
      store('alive', S.alive ? 'yes' : 'no');
      paint();
    },
  }, S.alive ? 'alive' : 'still');
const swatch = ([n, R]) => {
  const dots = ['COLOR_SUMMARY_FRAME', 'COLOR_SUMMARY_TITLE', 'COLOR_OK', 'COLOR_ERROR', 'COLOR_SUMMARY_MONEY'].map(
    (k) => {
      const i = el('i');
      i.style.background = `rgb(${R[k]})`;
      return i;
    },
  );
  return el(
    'button',
    {
      type: 'button',
      className: 'opt',
      'data-k': 's' + n,
      ariaPressed: String(n === S.look),
      onclick: (e) => swap(n, e),
    },
    el('span', { className: 'n' }, n),
    el('span', { className: 'dots' }, ...dots),
  );
};
function found(h) {
  const m = say.value.match(/^([/$])(\S*)$/);
  if (!m || !h) return [];
  const q = m[2].toLowerCase();
  return h.commands.filter((c) =>
    m[1] === '$' ? c.name[0] === '$' && c.name.slice(1).toLowerCase().includes(q) : c.name.toLowerCase().includes(q)
  ).sort((x, y) =>
    (y.name.toLowerCase().replace('$', '').startsWith(q)) - (x.name.toLowerCase().replace('$', '').startsWith(q))
  );
}
function drawCommands(h) {
  const f = S.quiet === say.value ? [] : found(h);
  cmds.hidden = !f.length;
  if (cmds.hidden) return;
  S.pick = Math.min(S.pick, f.length - 1);
  if (
    fill(
      cmds.lastChild,
      f.map((c) => c.name).join() + S.pick,
      () =>
        f.slice(0, 80).map((c, n) =>
          el(
            'button',
            {
              type: 'button',
              role: 'option',
              tabIndex: -1,
              className: 'opt' + (n === S.pick ? ' on' : ''),
              onclick: () => take(c),
            },
            el('span', { className: 'n' }, (c.name[0] === '$' ? '' : '/') + c.name),
            el('span', { className: 'pr' }, String(c.description || '')),
          )
        ),
    )
  ) cmds.querySelector('.on')?.scrollIntoView({ block: 'nearest' });
}
function take(c) {
  say.value = (c.name[0] === '$' ? '' : '/') + c.name + ' ';
  say.focus();
  if (!c.input) S.quiet = say.value.trim();
  grow();
  paint();
}
function rename() {
  const c = here();
  if (!c || busy(c) || elsewhere(c)) return;
  S.rename = true;
  const i = el('input', { value: titleOf(c), ariaLabel: 'Title', maxLength: 200 }),
    done = (ok) => {
      if (!S.rename) return;
      S.rename = false;
      $('.head b').sig = '';
      const t = i.value.replace(/\s+/g, ' ').trim();
      if (ok && t && t !== titleOf(c)) speak('/name ' + t);
      paint();
    };
  i.onkeydown = (e) => {
    e.stopPropagation();
    if (e.key === 'Enter') done(true);
    if (e.key === 'Escape') done(false);
  };
  i.onblur = () => done(false);
  $('.head b').sig = '';
  $('.head b').replaceChildren('[ ', i, ' ]');
  i.focus();
  i.select();
}

// ---- typing
function grow() {
  say.style.height = '26px';
  if (say.scrollHeight > 27) say.style.height = Math.min(156, say.scrollHeight) + 'px';
}
say.addEventListener('input', () => {
  S.pick = 0;
  S.past = null;
  S.quiet = '';
  if (say.value.includes('\n') || say.scrollHeight > 27 || say.offsetHeight > 27) grow();
  paint();
});
say.addEventListener('keydown', (e) => {
  stage.rest();
  if (e.isComposing) return;
  const menu = !cmds.hidden, f = menu ? found(here()) : [];
  if (menu && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
    e.preventDefault();
    S.pick = (S.pick + (e.key === 'ArrowDown' ? 1 : -1) + f.length) % f.length;
    paint();
    return;
  }
  if (
    menu && (e.key === 'Tab' || e.key === 'Enter' && !e.shiftKey) && f[S.pick] && say.value.slice(1) !== f[S.pick].name
  ) {
    e.preventDefault();
    take(f[S.pick]);
    return;
  }
  if (e.key === 'Enter' && !e.shiftKey && !(matchMedia('(pointer:coarse)').matches && !e.ctrlKey && thin.matches)) {
    e.preventDefault();
    speak();
    return;
  }
  // up: what you said before
  if (
    (e.key === 'ArrowUp' || e.key === 'ArrowDown' && S.past != null) && !e.shiftKey && (S.past != null || !say.value)
  ) {
    const said = (here()?.items || []).filter((i) => i.k === 'user' && i.text).map((i) => i.text),
      n = (S.past ?? said.length) + (e.key === 'ArrowUp' ? -1 : 1);
    if (n < 0) return;
    e.preventDefault();
    if (n >= said.length) {
      S.past = null;
      say.value = '';
    } else {
      S.past = n;
      say.value = said[n];
    }
    grow();
    paint();
  }
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (!cmds.hidden) {
    S.quiet = say.value;
    paint();
  } else if (S.menu || S.sheet) {
    S.menu = S.sheet = '';
    paint();
  } else halt();
});
document.addEventListener('pointerdown', (e) => {
  if (S.menu && !e.target.closest('.menu,.cap,.look')) {
    S.menu = '';
    paint();
  }
});
// a picture goes to js if it said it takes them, made small enough for one line of the protocol
async function pin(files) {
  for (const f of files) {
    if (!f.type.startsWith('image/')) continue;
    if (!chats.caps?.promptCapabilities?.image) {
      S.trouble = 'This js takes no pictures.';
      continue;
    }
    try {
      const bmp = await createImageBitmap(f);
      let url = '';
      for (let side = 2000; side > 300; side *= .7) {
        const k = Math.min(1, side / Math.max(bmp.width, bmp.height)),
          cv = el('canvas', {
            width: Math.max(1, Math.round(bmp.width * k)),
            height: Math.max(1, Math.round(bmp.height * k)),
          });
        cv.getContext('2d').drawImage(bmp, 0, 0, cv.width, cv.height);
        url = cv.toDataURL('image/png');
        if (url.length > 9e5) url = cv.toDataURL('image/jpeg', .88);
        if (url.length < 9e5) break;
      }
      if (S.pics.length >= 3) {
        S.trouble = 'Three pictures at a time.';
        break;
      }
      S.pics = [...S.pics, url];
    } catch {
      S.trouble = 'That is no picture this browser can read.';
    }
  }
  paint();
}
const drawPins = () =>
  fill(
    pinned,
    S.pics.map((p) => p.length + p.slice(-20)).join(),
    () =>
      S.pics.map((p) =>
        el('button', {
          type: 'button',
          title: 'take it out',
          onclick: () => {
            S.pics = S.pics.filter((x) => x !== p);
            paint();
          },
        }, el('img', { src: p, alt: 'picture to send' }))
      ),
  );
say.addEventListener('paste', (e) => {
  const f = [...e.clipboardData.files];
  if (f.length) {
    e.preventDefault();
    pin(f);
  }
});
root.addEventListener('dragover', (e) => e.preventDefault());
root.addEventListener('drop', (e) => {
  e.preventDefault();
  pin(e.dataTransfer.files);
});
addEventListener('pagehide', () => {
  if (S.chat) S.drafts[rootOf(chats.map.get(S.chat))?.id || S.chat] = say.value;
  mine('drafts', JSON.stringify(S.drafts));
  mine('waiting', JSON.stringify(waiting.map(({ id, chat, text, pics }) => ({ id, chat, text, pics }))));
});

// once a second while something runs, once a minute for the clock, and not at all when nobody looks
let timer;
function beat() {
  clearTimeout(timer);
  if (document.hidden) return;
  S.fast = working();
  talk.tick();
  paint();
  timer = setTimeout(beat, S.fast ? 1000 : 60000 - Date.now() % 60000);
}
document.addEventListener('visibilitychange', () => {
  talk.later();
  beat();
  if (!document.hidden && S.begun) list().then(watch);
});
thin.addEventListener('change', shape);
fetch('/themes').then((r) => r.json()).then((t) => {
  all = themes(t);
  if (!all.has(S.look)) S.look = 'exit';
  wear(S.look);
  paint();
}).catch(() => {});
shape();
if (!thin.matches) say.focus();
beat();
