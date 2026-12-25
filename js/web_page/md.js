// Markdown to nodes. What comes in is hostile: words only ever become text nodes, and a link is http, https or mailto.
export const el = (tag, props, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v != null && v !== false) {
      k in e && k !== 'role' ? e[k] = v : e.setAttribute(k, v);
    }
  }
  e.append(...kids.filter((k) => k != null && k !== false));
  return e;
};
const LONG = 3000, LINES = 100;
// a string of its own: a slice keeps all of the text it was cut from, and one that grows leaves a copy a drawing
const own = (s) => (' ' + s).slice(1);
// long text in pieces the page can hold a few of. A cut falls on a line's end if it can
export function pieces(text, size = LONG, lines = LINES) {
  const out = [];
  for (let at = 0; at < text.length;) {
    let end = at, n = 0;
    while (n < lines && end < text.length) {
      let nl = text.indexOf('\n', end);
      if (nl < 0) nl = text.length;
      if (nl - at > size) {
        if (end === at) end = at + size;
        break;
      }
      end = nl + 1;
      n++;
    }
    end = Math.min(end, text.length);
    if (/[\ud800-\udbff]/.test(text[end - 1]) && end < text.length) end++;
    out.push(own(text.slice(at, end)));
    at = end;
  }
  return out;
}
const FENCE = /^ {0,3}(`{3,}|~{3,})([^`]*)$/,
  HEAD = /^ {0,3}(#{1,6})\s+(.*)$/,
  RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/,
  ITEM = /^( *)([-*+]|\d{1,9}[.)])(?:\s+|$)/,
  QUOTE = /^ {0,3}> ?/,
  CELLS = /^\|? *:?-+:? *(\| *:?-+:? *)*\|?$/;
// a line of dashes and bars under a table's head. Short, so that no made-up line can keep the pattern busy
const under = (l) => l !== undefined && l.length < 2000 && l.includes('|') && CELLS.test(l.trim());
const cells = (l) => {
  const out = [];
  let c = '', tick = false;
  const s = l.trim().replace(/^\|/, '');
  for (let i = 0; i < s.length; i++) {
    if (s[i] === '\\' && s[i + 1] === '|') {
      c += '|';
      i++;
    } else if (s[i] === '`') {
      tick = !tick;
      c += '`';
    } else if (s[i] === '|' && !tick) {
      out.push(c.trim());
      c = '';
    } else c += s[i];
  }
  if (c.trim()) out.push(c.trim());
  return out;
};
// one block after the other, each with where it starts
export function blocks(text) {
  const L = text.split('\n'), at = [0];
  for (const l of L) at.push(at.at(-1) + l.length + 1);
  const out = [];
  const starts = (l, n) =>
    FENCE.test(l) || HEAD.test(l) || RULE.test(l) || QUOTE.test(l) || ITEM.test(l) || l.includes('|') && under(n);
  for (let i = 0; i < L.length;) {
    const l = L[i], s = i;
    let m;
    if (!l.trim()) {
      i++;
      continue;
    }
    if (m = l.match(FENCE)) {
      const end = new RegExp(`^ {0,3}${m[1][0]}{${m[1].length},}\\s*$`);
      i++;
      const b = i;
      while (i < L.length && !end.test(L[i])) i++;
      out.push({
        type: 'code',
        at: at[s],
        lang: m[2].trim().split(/\s/)[0].toLowerCase(),
        text: L.slice(b, i).join('\n'),
      });
      i++;
      continue;
    }
    if (m = l.match(HEAD)) {
      out.push({ type: 'head', at: at[s], level: m[1].length, text: m[2].trimEnd().replace(/\s#+$/, '') });
      i++;
      continue;
    }
    if (RULE.test(l)) {
      out.push({ type: 'rule', at: at[s] });
      i++;
      continue;
    }
    if (QUOTE.test(l)) {
      while (i < L.length && L[i].trim() && (QUOTE.test(L[i]) || !starts(L[i], L[i + 1]))) i++;
      out.push({ type: 'quote', at: at[s], text: L.slice(s, i).map((x) => x.replace(QUOTE, '')).join('\n') });
      continue;
    }
    if (l.includes('|') && under(L[i + 1])) {
      const side = cells(L[i + 1]).map((c) =>
        c.endsWith(':') ? (c[0] === ':' ? 'center' : 'right') : c[0] === ':' ? 'left' : ''
      );
      i += 2;
      const b = i;
      while (i < L.length && L[i].trim() && L[i].includes('|')) i++;
      out.push({ type: 'table', at: at[s], head: cells(l), side, rows: L.slice(b, i) });
      continue;
    }
    if (m = l.match(ITEM)) {
      const deep = m[1].length, first = /\d/.test(m[2]) ? parseInt(m[2]) : null;
      let n = first;
      // one entry per item, so that a long list is many short rows
      while (
        i < L.length && (m = L[i].match(ITEM)) && m[1].length <= deep + 1 && (/\d/.test(m[2]) === (first !== null)) &&
        !RULE.test(L[i])
      ) {
        const b = i, pad = m[0].length;
        i++;
        for (; i < L.length; i++) {
          const x = L[i], k = x.match(/^ */)[0].length;
          if (!x.trim()) {
            if (
              i + 1 < L.length && /^ {2,}\S/.test(L[i + 1]) &&
              L[i + 1].match(/^ */)[0].length >= Math.min(pad, deep + 2)
            ) continue;
            break;
          }
          if (k >= Math.min(pad, deep + 2)) continue;
          if (ITEM.test(x) || starts(x, L[i + 1]) || !L[i - 1].trim()) break;
        }
        const body = [L[b].slice(pad), ...L.slice(b + 1, i).map((x) => x.replace(new RegExp(`^ {0,${pad}}`), ''))].join(
          '\n',
        );
        out.push({ type: 'item', at: at[b], n: n === null ? null : n++, text: body });
        while (i < L.length && !L[i].trim()) i++;
      }
      continue;
    }
    while (i < L.length && L[i].trim() && (i === s || !starts(L[i], L[i + 1]))) i++;
    out.push({ type: 'para', at: at[s], text: L.slice(s, i).join('\n').trim() });
  }
  return out;
}

const URL_OK = (u) => {
  try {
    const x = new URL(u);
    return ['http:', 'https:', 'mailto:'].includes(x.protocol) ? x.href : null;
  } catch {
    return null;
  }
};
const link = (href, words, to) => {
  const a = el('a', { href, target: '_blank', rel: 'noopener noreferrer', title: href });
  a.append(...words);
  to.append(a);
};
const TOKEN =
  /\\([\\`*_{}[\]()#+\-.!|~<>])|(`+)|(!?)\[|<((?:https?:\/\/|mailto:)[^\s<>]+)>|(https?:\/\/[^\s<>`]+)|(\*\*|__|~~|\*|_)|( {2,}\n|\\\n)/g;
function inline(text, to, deep = 0) {
  if (text.length > 8000 || deep > 8) {
    to.append(text);
    return to;
  }
  let from = 0, m;
  const re = new RegExp(TOKEN),
    plain = (end) => {
      if (end > from) to.append(text.slice(from, end));
    };
  let budget = 400;
  while (m = re.exec(text)) {
    const s = m.index;
    let end = 0, put = null;
    if (!budget) break;
    if (m[1]) {
      end = re.lastIndex;
      put = () => to.append(m[1]);
    } else if (m[2]) {
      const e = text.indexOf(m[2], re.lastIndex);
      budget--;
      if (e > 0 && text[e + m[2].length] !== '`') {
        const c = text.slice(re.lastIndex, e);
        end = e + m[2].length;
        put = () => to.append(el('code', null, c.replace(/^ (.*\S.*) $/, '$1')));
      } else re.lastIndex = s + m[2].length;
    } else if (m[3] !== undefined && /\[$/.test(m[0])) {
      budget--;
      let d = 1, i = re.lastIndex;
      for (; i < text.length && d; i++) {
        if (text[i] === '\\') i++;
        else if (text[i] === '[') d++;
        else if (text[i] === ']') d--;
      }
      const t = !d && text.slice(i).match(/^\(\s*<?((?:[^\s()<>]|\([^\s()]*\))*)>?(?:\s+["'(][^\n]*?["')])?\s*\)/);
      if (t) {
        const words = text.slice(re.lastIndex, i - 1), href = URL_OK(t[1]);
        end = i + t[0].length;
        put = () => {
          const f = document.createDocumentFragment();
          inline(words, f, deep + 1);
          if (m[3]) f.prepend('picture: ');
          href ? link(href, [f], to) : to.append(f);
        };
      }
    } else if (m[4] || m[5]) {
      let u = m[4] || m[5];
      if (m[5]) {
        u = u.replace(/[.,;:!?'"*_~]+$/, '');
        while (u.endsWith(')') && (u.match(/\(/g) || []).length < (u.match(/\)/g) || []).length) u = u.slice(0, -1);
      }
      const href = URL_OK(u);
      end = m[4] ? re.lastIndex : s + u.length;
      if (href) put = () => link(href, [u], to);
    } else if (m[6]) {
      const k = m[6], c = k[0], inWord = c === '_' && /\w/.test(text[s - 1] || ' ');
      budget--;
      if (!inWord && /\S/.test(text[re.lastIndex] || ' ')) {
        let e = re.lastIndex;
        for (;;) {
          e = text.indexOf(k, e);
          if (e < 0) break;
          const ok = /\S/.test(text[e - 1]) && e > re.lastIndex &&
            (k.length > 1 || text[e + 1] !== c && text[e - 1] !== c) &&
            (c !== '_' || !/\w/.test(text[e + k.length] || ' '));
          if (ok) break;
          e += k.length;
        }
        if (e > 0) {
          const inner = text.slice(re.lastIndex, e);
          end = e + k.length;
          put = () => to.append(inline(inner, el(k === '~~' ? 's' : k.length > 1 ? 'strong' : 'em'), deep + 1));
        }
      }
    } else if (m[7]) {
      end = re.lastIndex;
      put = () => to.append(el('br'));
    }
    if (put) {
      plain(s);
      put();
      from = re.lastIndex = end;
    }
  }
  plain(text.length);
  return to;
}

// code in the theme's colours: enough to see its shape, for any language
const WORDS = new Set(
  'abstract and as assert async await begin bool break case catch char class const continue crate def default defer del delete do done double elif else elsif end enum esac except export extends extern false fi final finally float fn for from func function global go goto if impl implements import in include instanceof int interface is lambda let local long loop match mod module move mut namespace new nil none None nonlocal not null of or package pass private protected pub public raise ref return self Self select short signed sizeof static string struct super switch template then this throw throws trait True False true try type typedef typeof undefined union unless unsafe unsigned until use using var virtual void volatile when where while with yield'
    .split(' '),
);
const HASH =
    /^(py|python|sh|bash|zsh|shell|console|rb|ruby|perl|pl|yaml|yml|toml|r|make|makefile|dockerfile|conf|ini|nix|elixir|ex|fish|just)$/,
  DASH = /^(sql|lua|haskell|hs|ada|elm)$/,
  PLAIN = /^(text|txt|plain|output|log|)$/;
const SPLIT = { hash: /#.*/, dash: /--.*/, slash: /\/\/.*|\/\*[^]*?(?:\*\/|$)/ };
export function paint(text, lang, to) {
  if (lang === 'diff' || lang === 'patch') {
    for (const l of text.split(/(?<=\n)/)) {
      to.append(el('span', { className: l[0] === '+' ? 'plus' : l[0] === '-' ? 'c-q' : l[0] === '@' ? 'c-k' : '' }, l));
    }
    return to;
  }
  if (PLAIN.test(lang) || text.length > 20000) {
    to.append(text);
    return to;
  }
  const note = (HASH.test(lang) ? SPLIT.hash : DASH.test(lang) ? SPLIT.dash : SPLIT.slash).source;
  const re = new RegExp(
    `(${note})|("(?:[^"\\\\\\n]|\\\\.)*"?|'(?:[^'\\\\\\n]|\\\\.)*'|\`(?:[^\`\\\\]|\\\\.)*\`?)|\\b(\\d[\\w.]*)|([A-Za-z_]\\w*)(?=(\\()?)`,
    'g',
  );
  let from = 0, m;
  while (m = re.exec(text)) {
    const c = m[1] !== undefined
      ? 'c-q'
      : m[2] !== undefined
      ? 'c-s'
      : m[3] !== undefined
      ? 'c-n'
      : WORDS.has(m[4])
      ? 'c-k'
      : m[5]
      ? 'c-f'
      : '';
    if (!m[0]) {
      re.lastIndex++;
      continue;
    }
    if (!c) continue;
    if (m.index > from) to.append(text.slice(from, m.index));
    to.append(el('span', { className: c }, m[0]));
    from = re.lastIndex;
  }
  to.append(text.slice(from));
  return to;
}

function table(b, wide) {
  const row = (tag, cs) =>
    el(
      'tr',
      null,
      ...b.head.map((_, i) => {
        const c = el(tag, b.side[i] ? { className: b.side[i] } : null);
        return inline(cs[i] || '', c);
      }),
    );
  return el(
    'div',
    { className: 'scroll' },
    el(
      'table',
      wide ? { className: 'even' } : null,
      b.first === false ? null : el('thead', null, row('th', b.head)),
      el('tbody', null, ...b.rows.map((r) => row('td', cells(r)))),
    ),
  );
}
function draw(b, deep = 0) {
  switch (b.type) {
    case 'head':
      return inline(b.text, el('h3', { className: 'h' + b.level }));
    case 'rule':
      return el('hr');
    case 'code':
      return paint(b.text, b.lang, el('pre', { tabIndex: -1 }));
    case 'table':
      return table(b, b.wide);
    case 'quote':
    case 'item': {
      const box = el(
        b.type === 'quote' ? 'blockquote' : 'div',
        b.type === 'item' ? { className: b.n === null ? 'li' : 'li n' } : null,
      );
      if (b.n != null) box.append(el('i', { className: 'num-of' }, b.n + '.'));
      if (deep > 5) {
        box.append(b.text);
        return box;
      }
      for (const x of blocks(b.text)) box.append(draw(x, deep + 1));
      return box;
    }
    default:
      return inline(b.text, el('p'));
  }
}
// what a block is in rows of the page: most are one, a long one is many
function* rows(b) {
  if (b.type === 'code' && b.text.length > LONG || b.type === 'code' && b.text.split('\n').length > LINES) {
    let i = 0;
    for (const p of pieces(b.text, LONG * 2)) yield { ...b, text: p.replace(/\n$/, ''), cut: i++ };
  } else if (b.type === 'table' && b.rows.length > LINES) {
    for (let i = 0; i < b.rows.length; i += LINES) {
      yield { ...b, rows: b.rows.slice(i, i + LINES), first: i === 0, wide: true, cut: i };
    }
  } else if ((b.type === 'para' || b.type === 'quote' || b.type === 'item') && b.text.length > LONG) {
    let i = 0;
    for (const p of pieces(b.text, LONG, 1e9)) yield { type: 'para', text: p, cut: i++ };
  } else yield b;
}
const sign = (b) =>
  b.type + '\0' + (b.lang || b.level || b.n || '') + '\0' + (b.cut || '') + '\0' +
  (b.type === 'table' ? (b.wide ? 'w' : '') + b.head.join('|') + '\n' + b.rows.join('\n') : b.text || '');
// Outside of `rows`: made in there, each would hold on to all the text there was when it was drawn
const rowOf = (b, key) => ({
  key,
  sig: sign(b),
  est: b.type === 'code'
    ? 20 + 21 * b.text.split('\n').length
    : b.type === 'table'
    ? 30 + 27 * b.rows.length
    : 16 + 26 * Math.ceil((b.text || '').length / 72),
  cls: 'md t-' + b.type + (b.cut ? ' cut' : ''),
  make: () => draw(b),
});
// A text that grows: all but its last block is finished and never looked at again.
export class Md {
  src = ''; // what is not finished, from the `from`th character on
  from = 0;
  done = [];
  tail = [];
  over = false;
  add(s) {
    this.src += s;
    this.fresh = true;
  }
  end() {
    if (!this.over) this.over = this.fresh = true;
  }
  rows() {
    if (this.fresh) {
      this.fresh = false;
      const found = blocks(this.src), left = this.over ? this.src.length : found.at(-1)?.at || 0;
      this.tail = [];
      for (const b of found) {
        const to = b.at < left ? this.done : this.tail;
        let k = 0;
        for (const r of rows(b)) to.push(rowOf(r, `${this.from + b.at}/${k++}`));
      }
      this.from += left;
      this.src = this.src.slice(left);
    }
    return this.tail.length ? [...this.done, ...this.tail] : this.done;
  }
}
