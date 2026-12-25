// Which lines changed, as hunks with a little around them.
const ROOM = 3, DEEP = 2000;
// Myers: the shortest way from a to b. Past DEEP changes it is not worth finding: all of a goes, all of b comes
function way(a, b) {
  const N = a.length, M = b.length, O = Math.min(N + M, DEEP) + 1, V = new Int32Array(2 * O + 1).fill(-1), past = [];
  V[O + 1] = 0;
  const down = (W, o, k, d) => k === -d || k !== d && W[o + k - 1] < W[o + k + 1];
  for (let d = 0; d < O; d++) {
    past.push(V.slice(O - d - 1, O + d + 2));
    for (let k = -d; k <= d; k += 2) {
      let x = down(V, O, k, d) ? V[O + k + 1] : V[O + k - 1] + 1, y = x - k;
      while (x < N && y < M && a[x] === b[y]) {
        x++;
        y++;
      }
      V[O + k] = x;
      if (x < N || y < M) continue;
      const out = [];
      let i = N, j = M;
      for (let e = d; e > 0; e--) {
        const W = past[e], q = i - j, ins = down(W, e + 1, q, e), u = W[e + 1 + (ins ? q + 1 : q - 1)] + (ins ? 0 : 1);
        while (i > u) {
          out.push([' ', a[--i]]);
          j--;
        }
        out.push(ins ? ['+', b[--j]] : ['-', a[--i]]);
      }
      while (i > 0) out.push([' ', a[--i]]);
      return out.reverse();
    }
  }
  return [...a.map((l) => ['-', l]), ...b.map((l) => ['+', l])];
}
const lines = (t) => {
  const l = t.split('\n');
  if (l.at(-1) === '') l.pop();
  return l;
};
export function diff(old, now) {
  const a = lines(old), b = lines(now);
  let s = 0, e = 0;
  while (s < a.length && s < b.length && a[s] === b[s]) s++;
  while (e < a.length - s && e < b.length - s && a[a.length - 1 - e] === b[b.length - 1 - e]) e++;
  const mid = way(a.slice(s, a.length - e), b.slice(s, b.length - e)),
    all = [
      ...a.slice(Math.max(0, s - ROOM), s).map((l) => [' ', l]),
      ...mid,
      ...a.slice(a.length - e, a.length - e + ROOM).map((l) => [' ', l]),
    ];
  const out = [];
  let add = 0, del = 0, at = Math.max(0, s - ROOM) + 1, quiet = 0;
  all.forEach(([sign, text], i) => {
    if (sign === '+') add++;
    if (sign === '-') del++;
    const near = sign !== ' ' || all.slice(Math.max(0, i - ROOM), i + ROOM + 1).some((x) => x[0] !== ' ');
    if (near) {
      if (quiet || !out.length) out.push({ sign: '@', text: at === 1 ? 'top' : 'line ' + at });
      quiet = 0;
      out.push({ sign, text });
    } else quiet = 1;
    if (sign !== '-') at++;
  });
  return { add, del, lines: out };
}
// the hunks in what `patch`, which old chats have, answered, and nothing when it cut them short
export function unified(text) {
  const from = text.search(/^@@ -\d/m);
  if (from < 0 || text.includes('[diff truncated]')) return null;
  const out = [];
  let add = 0, del = 0;
  for (const l of lines(text.slice(from))) {
    const at = l.match(/^@@ -\d+(?:,\d+)? \+(\d+)/);
    if (at) out.push({ sign: '@', text: 'line ' + at[1] });
    else if (/^[ +-]/.test(l)) {
      if (l[0] === '+') add++;
      if (l[0] === '-') del++;
      out.push({ sign: l[0], text: l.slice(1) });
    } else if (l[0] !== '\\') break;
  }
  return { add, del, lines: out };
}
