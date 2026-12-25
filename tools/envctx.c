#if 0
: <<'//'
  envctx - dense environment context for an agent prompt, in ~3ms.

  This file is BOTH a POSIX shell script and a C program.  Run it as
      sh envctx.c
  The shell half compiles the C half into a cached binary (once, ~45ms) and
  execs it (~3ms) on every later run.  Intended use in a prompt file:

      ```!sh
      sh "$JS_ROOT/tools/envctx.c"
      ```

  or inline:  !{sh sh "$JS_ROOT/tools/envctx.c"}

  js exports JS_ROOT, the directory holding its package and tools/, before
  it expands the prompt.

  Each version of this file has its own cached binary, so checkouts can share
  the cache.
  Set CC to pick a compiler, ENVCTX_BIN to keep the binary elsewhere.  ENVCTX_HIST=n changes the shell-history count;
  ENVCTX_HIST=0 leaves shell history out entirely.

  The scrubber reads its key prefixes and entropy rules from the file named
  by JS_SECRET_PATTERNS, which js exports.  Unset, it is
  ~/.js/etc/secret-patterns when that exists, else defaults/etc/secret-patterns
  beside tools/.
//
set -e
JS_HOME=${JS_HOME:-$HOME/.js}
export JS_HOME
_src=$0
if [ -z "$JS_SECRET_PATTERNS" ]; then
  case $_src in *[/]*) _dir=${_src%[/]*} ;; *) _dir=. ;; esac
  if [ -f "$JS_HOME/etc/secret-patterns" ]; then
    JS_SECRET_PATTERNS=$JS_HOME/etc/secret-patterns
  else
    JS_SECRET_PATTERNS=$_dir/../defaults/etc/secret-patterns
  fi
  export JS_SECRET_PATTERNS
fi
_cache=$JS_HOME/var/cache
_bin=$ENVCTX_BIN
if [ -z "$_bin" ]; then
  _sum=$(cksum <"$_src")
  _bin=$_cache/envctx.${_sum%% *}.bin
fi
case $_bin in *[/]*) ;; *) _bin=./$_bin ;; esac
if [ ! -x "$_bin" ] || { [ -n "$ENVCTX_BIN" ] && [ "$_src" -nt "$_bin" ]; }; then
  mkdir -p "${_bin%/*}"
  ${CC:-cc} -O0 -o "$_bin.$$" -x c "$_src" 2>/dev/null && mv -f "$_bin.$$" "$_bin" || {
    rm -f "$_bin.$$"; echo "envctx: build failed" >&2; exit 1; }
fi
exec "$_bin" "$@"
#endif

#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/utsname.h>
#include <time.h>
#include <unistd.h>

#define HIST_MAX 12
#define LINE 4096

static char HOMEDIR[512];
static size_t HOMELEN;

/* ---------- tiny helpers ---------------------------------------------- */

static char *slurp(const char *path, char *buf, size_t cap) {
  int fd = open(path, O_RDONLY);
  if (fd < 0)
    return NULL;
  ssize_t n = read(fd, buf, cap - 1);
  close(fd);
  if (n <= 0)
    return NULL;
  buf[n] = 0;
  return buf;
}

/* value following `key` in a /proc-style file already in `buf` */
static long procval(const char *buf, const char *key) {
  const char *p = strstr(buf, key);
  if (!p)
    return -1;
  p += strlen(key);
  while (*p && !isdigit((unsigned char)*p))
    p++;
  return strtol(p, NULL, 10);
}

static void chomp(char *s) {
  size_t n = strlen(s);
  while (n && (s[n - 1] == '\n' || s[n - 1] == '\r' || s[n - 1] == ' '))
    s[--n] = 0;
}

/* full path of `prog`: $PATH first so the result agrees with `command -v`
   (the tools cache fingerprints this path; a PATH-shadowed binary must be
   the one fingerprinted or its upgrade never invalidates the cache), then
   the usual bindirs as fallback for stripped environments */
static int which_path(const char *prog, char *out, size_t cap) {
  const char *path = getenv("PATH");
  if (path) {
    char pb[4096];
    snprintf(pb, sizeof pb, "%s", path);
    for (char *t = strtok(pb, ":"); t; t = strtok(NULL, ":")) {
      snprintf(out, cap, "%s/%s", t, prog);
      if (access(out, X_OK) == 0)
        return 1;
    }
  }
  static const char *dirs[] = {"/usr/bin/", "/bin/", "/usr/local/bin/",
                               "/usr/sbin/", "/sbin/"};
  for (unsigned i = 0; i < sizeof dirs / sizeof *dirs; i++) {
    snprintf(out, cap, "%s%s", dirs[i], prog);
    if (access(out, X_OK) == 0)
      return 1;
  }
  out[0] = 0;
  return 0;
}

static int have(const char *prog) {
  char p[512];
  return which_path(prog, p, sizeof p);
}

static int isfile(const char *p) {
  struct stat st;
  return stat(p, &st) == 0 && S_ISREG(st.st_mode);
}
static int isdir(const char *p) {
  struct stat st;
  return stat(p, &st) == 0 && S_ISDIR(st.st_mode);
}

/* collapse $HOME -> ~ */
static const char *tilde(const char *p, char *out, size_t cap) {
  if (HOMELEN && !strncmp(p, HOMEDIR, HOMELEN) &&
      (p[HOMELEN] == '/' || !p[HOMELEN]))
    snprintf(out, cap, "~%s", p + HOMELEN);
  else
    snprintf(out, cap, "%s", p);
  return out;
}

static void human(double bytes, char *out, size_t cap) {
  static const char *u[] = {"B", "K", "M", "G", "T"};
  int i = 0;
  while (bytes >= 1024 && i < 4) {
    bytes /= 1024;
    i++;
  }
  snprintf(out, cap, bytes < 10 && i ? "%.1f%s" : "%.0f%s", bytes, u[i]);
}

/* ---------- secret scrubbing ------------------------------------------
   Hand-rolled because importing scrubadub costs ~1.5s; this costs ~0us.
   Token-wise redaction: emails, IPs, phones, URL userinfo, KEY=secret
   pairs, and the key prefixes and entropy rules of the secret-patterns
   file named by $JS_SECRET_PATTERNS (format documented at its top).      */

#define PAT_MAX 128

struct charset {
  char name[32];
  unsigned char in[256];
};
struct prefix_rule {
  char prefix[64];
  size_t min, max;
  int cls;
};
struct entropy_rule {
  size_t min;
  int kinds, cls;
};
struct exempt_rule {
  size_t len;
  int cls;
};

static struct charset CLASSES[PAT_MAX];
static struct prefix_rule PREFIXES[PAT_MAX];
static struct entropy_rule ENTROPY[PAT_MAX];
static struct exempt_rule EXEMPT[PAT_MAX];
static int NCLASSES, NPREFIXES, NENTROPY, NEXEMPT;

static void pattern_error(const char *path, int line, const char *what,
                          const char *field) {
  if (line)
    fprintf(stderr, "envctx: %s:%d: %s%s%s\n", path, line, what,
            field ? ": " : "", field ? field : "");
  else
    fprintf(stderr, "envctx: %s: %s\n", path, what);
  exit(1);
}

static size_t pattern_number(const char *path, int line, const char *f) {
  if (!f)
    pattern_error(path, line, "missing number", NULL);
  char *end;
  long v = strtol(f, &end, 10);
  if (!isdigit((unsigned char)*f) || *end || v < 0 || v > 1 << 20)
    pattern_error(path, line, "not a number", f);
  return (size_t)v;
}

static int pattern_class(const char *path, int line, const char *f) {
  if (!f)
    pattern_error(path, line, "missing class name", NULL);
  for (int i = 0; i < NCLASSES; i++)
    if (!strcmp(CLASSES[i].name, f))
      return i;
  pattern_error(path, line, "unknown class", f);
  return -1;
}

static void load_patterns(void) {
  const char *path = getenv("JS_SECRET_PATTERNS");
  if (!path || !*path)
    pattern_error("JS_SECRET_PATTERNS", 0, "not set", NULL);
  FILE *f = fopen(path, "r");
  if (!f)
    pattern_error(path, 0, "cannot read the secret-patterns file", NULL);
  char raw[LINE];
  int ln = 0;
  while (fgets(raw, sizeof raw, f)) {
    ln++;
    chomp(raw);
    char *kind = strtok(raw, " \t");
    if (!kind || *kind == '#')
      continue;
    char *a = strtok(NULL, " \t"), *b = strtok(NULL, " \t");
    char *c = strtok(NULL, " \t"), *d = strtok(NULL, " \t");
    char *extra = NULL;
    if (!strcmp(kind, "class")) {
      if (!a || !b)
        pattern_error(path, ln, "class needs NAME CHARS", NULL);
      extra = c;
      if (NCLASSES >= PAT_MAX || strlen(a) >= sizeof CLASSES[0].name)
        pattern_error(path, ln, "too many classes or name too long", a);
      struct charset *cs = &CLASSES[NCLASSES++];
      memset(cs, 0, sizeof *cs);
      snprintf(cs->name, sizeof cs->name, "%s", a);
      for (size_t i = 0; b[i]; i++) {
        unsigned char lo = (unsigned char)b[i];
        if (b[i + 1] == '-' && b[i + 2]) {
          unsigned char hi = (unsigned char)b[i + 2];
          if (hi < lo)
            pattern_error(path, ln, "backwards range", b);
          for (unsigned ch = lo; ch <= hi; ch++)
            cs->in[ch] = 1;
          i += 2;
        } else
          cs->in[lo] = 1;
      }
    } else if (!strcmp(kind, "prefix")) {
      if (!a || NPREFIXES >= PAT_MAX ||
          strlen(a) >= sizeof PREFIXES[0].prefix)
        pattern_error(path, ln, "prefix needs PREFIX MIN MAX CLASS", a);
      struct prefix_rule *r = &PREFIXES[NPREFIXES++];
      snprintf(r->prefix, sizeof r->prefix, "%s", a);
      r->min = pattern_number(path, ln, b);
      r->max = pattern_number(path, ln, c);
      r->cls = pattern_class(path, ln, d);
      extra = strtok(NULL, " \t");
    } else if (!strcmp(kind, "entropy")) {
      if (NENTROPY >= PAT_MAX)
        pattern_error(path, ln, "too many entropy rules", NULL);
      struct entropy_rule *r = &ENTROPY[NENTROPY++];
      r->min = pattern_number(path, ln, a);
      r->kinds = (int)pattern_number(path, ln, b);
      r->cls = pattern_class(path, ln, c);
      extra = d;
    } else if (!strcmp(kind, "exempt")) {
      if (NEXEMPT >= PAT_MAX)
        pattern_error(path, ln, "too many exempt rules", NULL);
      struct exempt_rule *r = &EXEMPT[NEXEMPT++];
      r->len = pattern_number(path, ln, a);
      r->cls = pattern_class(path, ln, b);
      extra = c;
    } else
      pattern_error(path, ln, "unknown rule", kind);
    if (extra)
      pattern_error(path, ln, "extra field", extra);
  }
  fclose(f);
}

static int all_in(const char *t, int cls) {
  for (const unsigned char *p = (const unsigned char *)t; *p; p++)
    if (!CLASSES[cls].in[*p])
      return 0;
  return 1;
}

/* the longest prefix rule that matches `t`, or NULL */
static const char *match_prefix(const char *t) {
  const char *best = NULL;
  size_t bl = 0, n = strlen(t);
  for (int i = 0; i < NPREFIXES; i++) {
    const struct prefix_rule *r = &PREFIXES[i];
    size_t pl = strlen(r->prefix);
    if (pl <= bl || strncmp(t, r->prefix, pl))
      continue;
    size_t rest = n - pl;
    if (rest >= r->min && rest <= r->max && all_in(t + pl, r->cls)) {
      best = r->prefix;
      bl = pl;
    }
  }
  return best;
}

static int match_entropy(const char *t) {
  size_t n = strlen(t);
  for (int i = 0; i < NEXEMPT; i++)
    if (n == EXEMPT[i].len && all_in(t, EXEMPT[i].cls))
      return 0;
  int lo = 0, up = 0, dg = 0;
  for (const char *p = t; *p; p++) {
    lo |= islower((unsigned char)*p) != 0;
    up |= isupper((unsigned char)*p) != 0;
    dg |= isdigit((unsigned char)*p) != 0;
  }
  if (!dg)
    return 0;
  for (int i = 0; i < NENTROPY; i++)
    if (n >= ENTROPY[i].min && lo + up + dg >= ENTROPY[i].kinds &&
        all_in(t, ENTROPY[i].cls))
      return 1;
  return 0;
}

static const char *SECRET_KEY[] = {
    "password", "passwd",     "secret",      "token", "apikey",
    "api_key",  "access_key", "private_key", "auth",  "credential",
    "session",  "cookie",     "bearer",      NULL};

static int ci_has(const char *hay, const char *needle) {
  size_t hn = strlen(hay), nn = strlen(needle);
  if (nn > hn)
    return 0;
  for (size_t i = 0; i + nn <= hn; i++) {
    size_t j = 0;
    while (j < nn && tolower((unsigned char)hay[i + j]) == needle[j])
      j++;
    if (j == nn)
      return 1;
  }
  return 0;
}

static int looks_ipv4(const char *t) {
  int parts = 0, d;
  const char *p = t;
  while (parts < 4) {
    if (!isdigit((unsigned char)*p))
      return 0;
    d = 0;
    int n = 0;
    while (isdigit((unsigned char)*p) && n < 3) {
      d = d * 10 + (*p++ - '0');
      n++;
    }
    if (d > 255)
      return 0;
    parts++;
    if (parts < 4) {
      if (*p != '.')
        return 0;
      p++;
    }
  }
  return !*p || ispunct((unsigned char)*p) ? parts == 4 : 0;
}

static int looks_phone(const char *t) {
  int digits = 0, seps = 0;
  for (const char *p = t; *p; p++) {
    if (isdigit((unsigned char)*p))
      digits++;
    else if (*p == '-' || *p == '.' || *p == '(' || *p == ')' || *p == '+')
      seps++;
    else
      return 0;
  }
  return digits >= 10 && digits <= 13 && seps >= 1;
}

static void scrub_token(const char *t, char *out, size_t cap) {
  /* KEY=VALUE with a sensitive-looking key */
  const char *eq = strchr(t, '=');
  if (eq && eq != t) {
    char k[128];
    size_t kl =
        (size_t)(eq - t) < sizeof k - 1 ? (size_t)(eq - t) : sizeof k - 1;
    memcpy(k, t, kl);
    k[kl] = 0;
    for (int i = 0; SECRET_KEY[i]; i++)
      if (ci_has(k, SECRET_KEY[i])) {
        snprintf(out, cap, "%s=<redacted>", k);
        return;
      }
  }
  const char *pre = match_prefix(t);
  if (pre) {
    snprintf(out, cap, "<key:%s..>", pre);
    return;
  }
  const char *at = strchr(t, '@');
  if (at && at != t && strchr(at, '.') && !strchr(t, '/') &&
      !strchr(at, ':')) {
    /* bare email: no slash, no colon after the @ — otherwise it is an
       scp-style remote (git@host:path) or URL, handled below/left alone */
    snprintf(out, cap, "<email>");
    return;
  }
  if (at && at != t) {
    const char *scheme = strstr(t, "://");
    if (scheme && scheme < at) { /* url userinfo */
      char host[256];
      snprintf(host, sizeof host, "%s", at + 1);
      size_t sl = (size_t)(scheme + 3 - t);
      char sch[32];
      if (sl > sizeof sch - 1)
        sl = sizeof sch - 1;
      memcpy(sch, t, sl);
      sch[sl] = 0;
      snprintf(out, cap, "%s<user:pw>@%s", sch, host);
      return;
    }
  }
  int p172 = !strncmp(t, "172.", 4) && atoi(t + 4) >= 16 && atoi(t + 4) <= 31;
  if (looks_ipv4(t) && strncmp(t, "127.", 4) && strncmp(t, "0.0.0.0", 7) &&
      strncmp(t, "192.168.", 8) && strncmp(t, "10.", 3) && !p172) {
    snprintf(out, cap, "<ip>");
    return;
  }
  if (looks_phone(t)) {
    snprintf(out, cap, "<phone>");
    return;
  }
  if (match_entropy(t)) {
    snprintf(out, cap, "<secret:%zub>", strlen(t));
    return;
  }
  snprintf(out, cap, "%s", t);
}

/* whether a file name goes on at p: /home/u2 and /home/u.old are not in /home/u */
static int name_goes_on(const char *p) {
  while (*p == '.')
    p++;
  return isalnum((unsigned char)*p) || (*p && strchr("_-+@~", *p)) || (*p & 0x80);
}

/* whether the path at p starts there, not in /mnt/home/u: after a space or a
   mark that ends a word, and in file:///home/u and -I/home/u */
static int path_starts(const char *line, const char *p) {
  const char *w = p;
  while (w > line && isalnum((unsigned char)w[-1]))
    w--;
  if (w < p)
    return w > line && w[-1] == '-' && (w - 1 == line || isspace((unsigned char)w[-2]));
  return p == line || isspace((unsigned char)p[-1]) || strchr("\"'`=:,;(<>|&{[@", p[-1]) ||
         (p - line > 2 && !strncmp(p - 3, "://", 3));
}

static void scrub(const char *in, char *out, size_t cap) {
  char home_folded[LINE * 2];
  /* fold $HOME to ~ first so paths do not leak the account name */
  if (HOMELEN) {
    size_t o = 0;
    for (const char *p = in; *p && o < sizeof home_folded - 2;) {
      if (!strncmp(p, HOMEDIR, HOMELEN) && !name_goes_on(p + HOMELEN) && path_starts(in, p)) {
        home_folded[o++] = '~';
        p += HOMELEN;
      } else
        home_folded[o++] = *p++;
    }
    home_folded[o] = 0;
    in = home_folded;
  }
  size_t o = 0;
  const char *p = in;
  char tok[LINE], red[LINE];
  int pending = 0; /* KEY=<redacted> just emitted with an empty value: the
                      quote-split detached the secret; swallow the quoted
                      value instead of letting it through as its own token */
  while (*p && o < cap - 1) {
    if (isspace((unsigned char)*p) || *p == '"' || *p == '\'' || *p == '`') {
      if (pending && (*p == '"' || *p == '\'' || *p == '`')) {
        char q = *p++;
        while (*p && *p != q)
          p++;
        if (*p == q)
          p++;
        pending = 0;
        continue;
      }
      out[o++] = *p++;
      continue;
    }
    size_t n = 0;
    while (*p && !isspace((unsigned char)*p) && *p != '"' && *p != '\'' &&
           *p != '`' && n < sizeof tok - 1)
      tok[n++] = *p++;
    tok[n] = 0;
    scrub_token(tok, red, sizeof red);
    size_t rl = strlen(red);
    pending = n && tok[n - 1] == '=' && rl >= 10 &&
              !strcmp(red + rl - 10, "<redacted>");
    if (o + rl >= cap - 1)
      break;
    memcpy(out + o, red, rl);
    o += rl;
  }
  out[o] = 0;
}

/* ---------- shell history --------------------------------------------- */

struct hist {
  char cmd[512];
  long ts;
};
static char SKIP[10][64];
static int NSKIP;

static void add_skip(const char *s) {
  if (!s || !*s || NSKIP >= 10)
    return;
  const char *b = strrchr(s, '/');
  b = b ? b + 1 : s;
  for (int i = 0; i < NSKIP; i++)
    if (!strcmp(SKIP[i], b))
      return;
  snprintf(SKIP[NSKIP++], sizeof SKIP[0], "%s", b);
}

static void build_skiplist(void) {
  add_skip("envctx");
  const char *sh = getenv("SHELL");
  const char *shb = sh ? (strrchr(sh, '/') ? strrchr(sh, '/') + 1 : sh) : "";
  const char *e = getenv("ENVCTX_SKIP");
  if (e) {
    char t[256];
    snprintf(t, sizeof t, "%s", e);
    for (char *x = strtok(t, ","); x; x = strtok(NULL, ","))
      add_skip(x);
  }
  int pid = (int)getppid();
  char buf[512], path[64];
  for (int d = 0; d < 8 && pid > 1; d++) {
    snprintf(path, sizeof path, "/proc/%d/cmdline", pid);
    if (slurp(path, buf, sizeof buf) && buf[0]) {
      const char *b = strrchr(buf, '/');
      b = b ? b + 1 : buf;
      if (strcmp(b, shb))
        add_skip(b); /* never skip the shell itself */
    }
    snprintf(path, sizeof path, "/proc/%d/stat", pid);
    if (!slurp(path, buf, sizeof buf))
      break;
    char *rp = strrchr(buf, ')');
    if (!rp || sscanf(rp + 2, "%*c %d", &pid) != 1)
      break;
  }
}

/* a leading NAME=value word, as in `JS_PROVIDER=x js -p foo` */
static int is_assignment(const char *w, size_t n) {
  if (!n || !(isalpha((unsigned char)*w) || *w == '_'))
    return 0;
  for (size_t i = 1; i < n; i++) {
    if (w[i] == '=')
      return 1;
    if (!(isalnum((unsigned char)w[i]) || w[i] == '_'))
      return 0;
  }
  return 0;
}

static int skip_cmd(const char *cmd) {
  for (;;) {
    while (*cmd == ' ' || *cmd == '\t')
      cmd++;
    size_t w = 0;
    while (cmd[w] && cmd[w] != ' ' && cmd[w] != '\t')
      w++;
    if (!is_assignment(cmd, w))
      break;
    cmd += w;
  }
  size_t n = 0;
  while (cmd[n] && cmd[n] != ' ' && cmd[n] != '\t')
    n++;
  char first[128];
  if (n > sizeof first - 1)
    n = sizeof first - 1;
  memcpy(first, cmd, n);
  first[n] = 0;
  const char *b = strrchr(first, '/');
  b = b ? b + 1 : first;
  for (int i = 0; i < NSKIP; i++)
    if (!strcmp(b, SKIP[i]))
      return 1;
  return strstr(cmd, "envctx") ? 1 : 0;
}
static int read_history(struct hist *h, int want) {
  const char *shell = getenv("SHELL");
  const char *base = shell ? strrchr(shell, '/') : NULL;
  base = base ? base + 1 : (shell ? shell : "sh");
  char path[1024];
  const char *hf = getenv("HISTFILE");
  if (hf && isfile(hf))
    snprintf(path, sizeof path, "%s", hf);
  else if (!strcmp(base, "zsh"))
    snprintf(path, sizeof path, "%s/.zsh_history", HOMEDIR);
  else if (!strcmp(base, "bash"))
    snprintf(path, sizeof path, "%s/.bash_history", HOMEDIR);
  else if (!strcmp(base, "fish"))
    snprintf(path, sizeof path, "%s/.local/share/fish/fish_history", HOMEDIR);
  else
    snprintf(path, sizeof path, "%s/.%s_history", HOMEDIR, base);
  if (!isfile(path)) {
    snprintf(path, sizeof path, "%s/.zsh_history", HOMEDIR);
    if (!isfile(path))
      return 0;
  }

  /* only the tail matters; history files get huge */
  struct stat st;
  if (stat(path, &st))
    return 0;
  off_t off = st.st_size > 65536 ? st.st_size - 65536 : 0;
  FILE *f = fopen(path, "rb");
  if (!f)
    return 0;
  if (off) {
    fseeko(f, off, SEEK_SET);
    char junk[LINE];
    (void)!fgets(junk, sizeof junk, f);
  }

  /* ring buffer of the last `want` entries */
  int n = 0;
  char raw[LINE];
  while (fgets(raw, sizeof raw, f)) {
    chomp(raw);
    char *cmd = raw;
    long ts = 0;
    if (*cmd == ':') { /* zsh extended: ": <ts>:<dur>;cmd" */
      char *semi = strchr(cmd, ';');
      if (semi) {
        ts = strtol(cmd + 1, NULL, 10);
        cmd = semi + 1;
      }
    } else if (!strncmp(cmd, "- cmd: ", 7))
      cmd += 7; /* fish */
    else if (*cmd == '#' && isdigit((unsigned char)cmd[1]))
      continue; /* bash ts line */
    while (*cmd == ' ')
      cmd++;
    if (!*cmd)
      continue;
    size_t cl = strlen(cmd);
    if (cl && cmd[cl - 1] == '\\')
      continue; /* skip continuation fragments */
    /* drop self-invocations and consecutive dupes */
    if (skip_cmd(cmd))
      continue;
    int slot = n % want;
    if (n && !strcmp(h[(n - 1) % want].cmd, cmd))
      continue;
    snprintf(h[slot].cmd, sizeof h[slot].cmd, "%s", cmd);
    h[slot].ts = ts;
    n++;
  }
  fclose(f);
  if (!n)
    return 0;
  /* unroll ring into chronological order */
  struct hist tmp[HIST_MAX];
  int have_n = n < want ? n : want;
  for (int i = 0; i < have_n; i++)
    tmp[i] = h[(n - have_n + i) % want];
  memcpy(h, tmp, sizeof(struct hist) * have_n);
  return have_n;
}

/* ---------- package manager / project detection ----------------------- */

static const char *pkgmgr(void) {
  struct {
    const char *bin, *label;
  } m[] = {{"xbps-install", "xbps"}, {"pacman", "pacman"}, {"apt-get", "apt"},
           {"dnf", "dnf"},           {"zypper", "zypper"}, {"apk", "apk"},
           {"emerge", "portage"},    {"nix-env", "nix"},   {"brew", "brew"},
           {"pkg", "pkg"},           {NULL, NULL}};
  static char out[128];
  out[0] = 0;
  for (int i = 0; m[i].bin; i++)
    if (have(m[i].bin)) {
      size_t l = strlen(out);
      snprintf(out + l, sizeof out - l, "%s%s", l ? "," : "", m[i].label);
    }
  return out[0] ? out : "?";
}

int main(void) {
  const char *noenv = getenv("JS_NOENV");
  if (noenv && (!strcasecmp(noenv, "true") || !strcasecmp(noenv, "on") ||
                !strcasecmp(noenv, "yes") || !strcmp(noenv, "1")))
    return 0;
  load_patterns();
  setvbuf(stdout, malloc(1 << 16), _IOFBF, 1 << 16);
  char buf[1 << 16], b2[LINE], b3[LINE];

  snprintf(HOMEDIR, sizeof HOMEDIR, "%s", getenv("HOME") ? getenv("HOME") : "");
  HOMELEN = strlen(HOMEDIR);
  while (HOMELEN > 1 && HOMEDIR[HOMELEN - 1] == '/')
    HOMEDIR[--HOMELEN] = 0;

  char cwd[1024];
  if (!getcwd(cwd, sizeof cwd))
    snprintf(cwd, sizeof cwd, "?");

  /* ---- line 1: identity + time ---- */
  struct utsname un;
  uname(&un);
  time_t now = time(NULL);
  struct tm lt;
  localtime_r(&now, &lt);
  char ts[64];
  strftime(ts, sizeof ts, "%Y-%m-%d %H:%M %Z", &lt);
  double up = 0;
  if (slurp("/proc/uptime", buf, sizeof buf))
    up = strtod(buf, NULL);
  printf("ENV %s host=%s up=%dd%dh\n", ts, un.nodename, (int)(up / 86400),
         (int)(up / 3600) % 24);

  /* ---- os ---- */
  char osname[128] = "", osver[64] = "";
  if (slurp("/etc/os-release", buf, sizeof buf)) {
    char *p = strstr(buf, "\nPRETTY_NAME=");
    if (p)
      p++;
    else if (!strncmp(buf, "PRETTY_NAME=", 12))
      p = buf;
    if (p) {
      p = strchr(p, '=') + 1;
      if (*p == '"')
        p++;
      size_t i = 0;
      while (*p && *p != '"' && *p != '\n' && i < sizeof osname - 1)
        osname[i++] = *p++;
      osname[i] = 0;
    }
    char *v = strstr(buf, "VERSION_ID=");
    if (v)
      sscanf(v + 11, "\"%63[^\"]\"", osver),
          sscanf(v + 11, "%63[^\n\"]", osver);
  }
  int wsl =
      strstr(un.release, "microsoft") || strstr(un.release, "WSL") ? 1 : 0;
  const char *initsys = isdir("/run/systemd/system") ? "systemd"
                        : isdir("/run/runit")        ? "runit"
                        : isfile("/sbin/openrc")     ? "openrc"
                        : isdir("/etc/svc/volatile") ? "smf"
                        : isfile("/etc/inittab")     ? "sysvinit"
                                                     : "?";
  printf("os=%s%s%s arch=%s kern=%s init=%s\n", osname[0] ? osname : un.sysname,
         osver[0] ? " " : "", osver, un.machine, un.release, initsys);

  /* ---- hardware ---- */
  int cpus = (int)sysconf(_SC_NPROCESSORS_ONLN);
  char cpumodel[128] = "?";
  if (slurp("/proc/cpuinfo", buf, sizeof buf)) {
    char *p = strstr(buf, "model name");
    if (!p)
      p = strstr(buf, "Model");
    if (p && (p = strchr(p, ':'))) {
      p += 2;
      size_t i = 0;
      while (*p && *p != '\n' && i < sizeof cpumodel - 1)
        cpumodel[i++] = *p++;
      cpumodel[i] = 0;
      /* trim marketing noise: " with ...", " Processor", " 16-Core" */
      char *cut = strstr(cpumodel, " with ");
      if (cut)
        *cut = 0;
      if ((cut = strstr(cpumodel, " Processor")))
        *cut = 0;
      if ((cut = strstr(cpumodel, "-Core"))) {
        char *sp = cut;
        while (sp > cpumodel && sp[-1] != ' ')
          sp--;
        if (sp > cpumodel && !cut[5])
          sp[-1] = 0;
      }
    }
  }
  long mt = -1, ma = -1;
  if (slurp("/proc/meminfo", buf, sizeof buf)) {
    mt = procval(buf, "MemTotal:");
    ma = procval(buf, "MemAvailable:");
  }
  char load[64] = "?";
  if (slurp("/proc/loadavg", buf, sizeof buf)) {
    sscanf(buf, "%63s", load); /* 1-minute average */
  }
  human((double)mt * 1024, b2, sizeof b2);
  human((double)ma * 1024, b3, sizeof b3);
  struct statvfs vf;
  char dfree[32] = "?", dtot[32] = "?";
  if (!statvfs(cwd, &vf)) {
    human((double)vf.f_bavail * vf.f_frsize, dfree, sizeof dfree);
    human((double)vf.f_blocks * vf.f_frsize, dtot, sizeof dtot);
  }
  printf("cpu=%dx %s load=%s mem=%s/%s avail disk=%s/%s free\n", cpus, cpumodel,
         load, b3, b2, dfree, dtot);

  /* ---- session ---- */
  /* js exports JS_SHELL: the shell its shell tool runs commands in
     (SHELL_PROGRAM), which need not be the operator's login $SHELL. */
  const char *sh = getenv("JS_SHELL"), *venv = getenv("VIRTUAL_ENV");
  if (!sh || !*sh)
    sh = getenv("SHELL");
  /* js exports JS_JAIL under `js -C DIR`: the directory the tools are kept in */
  const char *jail = getenv("JS_JAIL");
  char jb[1024] = "";
  if (jail && *jail)
    tilde(jail, jb, sizeof jb);
  const char *jsmode = getenv("JS_MODE");
  printf("user=%s shell=%s pkg=%s%s%s%s%s%s%s%s%s%s\n",
         getenv("USER") ? getenv("USER") : "?", sh ? sh : "?", pkgmgr(),
         jsmode ? " mode=" : "", jsmode ? jsmode : "",
         jb[0] ? " confined=" : "", jb,
         venv ? " venv=" : "",
         venv ? tilde(venv, b2, sizeof b2) : "",
         isfile("/.dockerenv") ? " container=docker" : "", wsl ? " wsl=1" : "",
         getenv("SSH_CONNECTION") ? " ssh=1" : "");

  /* ---- cwd + git (single popen for every git fact) ---- */
  printf("cwd=%s", tilde(cwd, b2, sizeof b2));
  char gitdir[1400];
  int in_repo = 0;
  {
    char probe[1024];
    snprintf(probe, sizeof probe, "%s", cwd);
    for (;;) {
      snprintf(gitdir, sizeof gitdir, "%s/.git", probe);
      if (isdir(gitdir) || isfile(gitdir)) {
        in_repo = 1;
        break;
      }
      char *slash = strrchr(probe, '/');
      if (!slash || slash == probe)
        break;
      *slash = 0;
    }
    if (in_repo && strcmp(probe, cwd))
      printf(" repo_root=%s", tilde(probe, b3, sizeof b3));
    /* a linked worktree or submodule has .git as a FILE holding
       "gitdir: <path>"; follow it or the STATE probes below all miss */
    if (in_repo && isfile(gitdir)) {
      char link[1400];
      if (slurp(gitdir, link, sizeof link)) {
        char *g = strstr(link, "gitdir:");
        if (g) {
          g += 7;
          while (*g == ' ')
            g++;
          chomp(g);
          if (*g == '/')
            snprintf(gitdir, sizeof gitdir, "%s", g);
          else if (*g)
            snprintf(gitdir, sizeof gitdir, "%s/%s", probe, g);
        }
      }
    }
  }
  /* what kind of project is this */
  struct {
    const char *f, *tag;
  } marks[] = {{"pyproject.toml", "python:pyproject"},
               {"requirements.txt", "python:reqs"},
               {"uv.lock", "uv"},
               {"poetry.lock", "poetry"},
               {"package.json", "node"},
               {"pnpm-lock.yaml", "pnpm"},
               {"yarn.lock", "yarn"},
               {"bun.lockb", "bun"},
               {"package-lock.json", "npm"},
               {"Cargo.toml", "rust"},
               {"go.mod", "go"},
               {"CMakeLists.txt", "cmake"},
               {"Makefile", "make"},
               {"justfile", "just"},
               {"Dockerfile", "docker"},
               {"compose.yaml", "compose"},
               {"docker-compose.yml", "compose"},
               {".venv", "venv"},
               {"flake.nix", "nix"},
               {NULL, NULL}};
  char proj[512] = "";
  for (int i = 0; marks[i].f; i++) {
    char p[1300];
    snprintf(p, sizeof p, "%s/%s", cwd, marks[i].f);
    struct stat st;
    if (!stat(p, &st)) {
      size_t l = strlen(proj);
      snprintf(proj + l, sizeof proj - l, "%s%s", l ? "," : "", marks[i].tag);
    }
  }
  int nfiles = 0, ndirs = 0;
  DIR *d = opendir(cwd);
  if (d) {
    struct dirent *e;
    while ((e = readdir(d)) && nfiles + ndirs < 5000) {
      if (e->d_name[0] == '.')
        continue;
      if (e->d_type == DT_DIR)
        ndirs++;
      else
        nfiles++;
    }
    closedir(d);
  }
  printf(" entries=%df/%dd%s%s\n", nfiles, ndirs, proj[0] ? " proj=" : "",
         proj);

  if (in_repo) {
    /* js exports JS_GIT_JAIL: the words that run a command in a jail, since the
       repository's config can name commands for git to run */
    const char *gitjail = getenv("JS_GIT_JAIL");
    if (!gitjail)
      gitjail = "";
    static const char GITCMD[] =
        "git status --porcelain=v2 --branch 2>/dev/null; echo @@L; "
        "git log -1 --format=\"%h%x09%s%x09%cr%x09%an\" 2>/dev/null; echo @@S; "
        "git stash list 2>/dev/null | wc -l; echo @@R; "
        "git config --get remote.origin.url 2>/dev/null; echo @@U; "
        "git branch --no-merged 2>/dev/null | wc -l";
    size_t gitlen = strlen(gitjail) + sizeof GITCMD + 16;
    char *gitcmd = malloc(gitlen);
    if (gitcmd)
      snprintf(gitcmd, gitlen, "%s sh -c '%s'", gitjail, GITCMD);
    FILE *g = gitcmd ? popen(gitcmd, "r") : NULL;
    free(gitcmd);
    if (g) {
      char branch[128] = "?", upstream[128] = "", ab[64] = "", head[64] = "";
      int mod = 0, add = 0, del = 0, unt = 0, stg = 0, cfl = 0;
      char logline[LINE] = "", stash[32] = "0", remote[512] = "", unmerged[16] = "0";
      int sect = 0;
      while (fgets(buf, sizeof buf, g)) {
        chomp(buf);
        if (!strcmp(buf, "@@L")) {
          sect = 1;
          continue;
        }
        if (!strcmp(buf, "@@S")) {
          sect = 2;
          continue;
        }
        if (!strcmp(buf, "@@R")) {
          sect = 3;
          continue;
        }
        if (!strcmp(buf, "@@U")) {
          sect = 4;
          continue;
        }
        if (sect == 0) {
          if (!strncmp(buf, "# branch.head ", 14))
            snprintf(branch, sizeof branch, "%.127s", buf + 14);
          else if (!strncmp(buf, "# branch.upstream ", 18))
            snprintf(upstream, sizeof upstream, "%.127s", buf + 18);
          else if (!strncmp(buf, "# branch.ab ", 12))
            snprintf(ab, sizeof ab, "%.63s", buf + 12);
          else if (!strncmp(buf, "# branch.oid ", 13))
            snprintf(head, sizeof head, "%.9s", buf + 13);
          else if (buf[0] == '?')
            unt++;
          else if (buf[0] == 'u')
            cfl++;
          else if (buf[0] == '1' || buf[0] == '2') {
            /* porcelain v2: buf[2] is the index column, buf[3] the worktree
               one. A only ever appears staged, so read both and bucket each
               file once, else staged adds and deletes report as zero. */
            char x = buf[2], y = buf[3];
            if (x != '.')
              stg++;
            if (x == 'A')
              add++;
            else if (x == 'D' || y == 'D')
              del++;
            else if (x == 'M' || y == 'M' || x == 'R' || y == 'R')
              mod++;
          }
        } else if (sect == 1) {
          if (!logline[0])
            snprintf(logline, sizeof logline, "%.*s", LINE - 1, buf);
        } else if (sect == 2) {
          if (isdigit((unsigned char)buf[0]))
            snprintf(stash, sizeof stash, "%.16s", buf);
        } else if (sect == 3) {
          if (buf[0])
            snprintf(remote, sizeof remote, "%.500s", buf);
        } else if (isdigit((unsigned char)buf[0]))
          snprintf(unmerged, sizeof unmerged, "%.15s", buf);
      }
      pclose(g);
      printf("git branch=%s", branch);
      if (upstream[0])
        printf(" <-%s", upstream);
      if (ab[0] && strcmp(ab, "+0 -0"))
        printf(" %s", ab);
      /* last_commit carries the hash; head= only when there is none */
      if (!logline[0])
        printf(" head=%s", head);
      if (mod || add || del || unt) {
        printf(" dirty=");
        if (mod)
          printf("%dM", mod);
        if (add)
          printf("%dA", add);
        if (del)
          printf("%dD", del);
        if (unt)
          printf("%d?", unt);
      } else
        printf(" clean");
      if (cfl)
        printf(" CONFLICTS=%d", cfl);
      if (stg)
        printf(" staged=%d", stg);
      if (strcmp(stash, "0"))
        printf(" stash=%s", stash);
      if (strcmp(unmerged, "0"))
        printf(" unmerged=%s", unmerged);
      if (remote[0]) {
        scrub(remote, b2, sizeof b2);
        char *r = b2;
        if (!strncmp(r, "https://", 8))
          r += 8;
        size_t rl = strlen(r);
        if (rl > 4 && !strcmp(r + rl - 4, ".git"))
          r[rl - 4] = 0;
        printf(" remote=%s", r);
      }
      /* in-progress operations are high-signal for an agent */
      char p[1536];
      snprintf(p, sizeof p, "%s/MERGE_HEAD", gitdir);
      if (isfile(p))
        printf(" STATE=merging");
      snprintf(p, sizeof p, "%s/rebase-merge", gitdir);
      if (isdir(p))
        printf(" STATE=rebasing");
      snprintf(p, sizeof p, "%s/BISECT_LOG", gitdir);
      if (isfile(p))
        printf(" STATE=bisecting");
      putchar('\n');
      if (logline[0]) {
        char *t1 = strchr(logline, '\t');
        if (t1) {
          *t1++ = 0;
          char *t2 = strchr(t1, '\t');
          if (t2)
            *t2++ = 0;
          char *t3 = t2 ? strchr(t2, '\t') : NULL;
          if (t3)
            *t3++ = 0;
          scrub(t1, b2, sizeof b2);
          printf("last_commit=%s \"%.90s\" (%s%s%s)\n", logline, b2,
                 t2 ? t2 : "", t3 ? ", " : "", t3 ? t3 : "");
        }
      }
    }
  } else {
    printf("git=not-a-repo\n");
  }

  /* ---- toolchain ------------------------------------------------------
     Spawning `foo --version` for a dozen tools costs ~18ms — more than
     everything else here combined.  Versions change only when the binaries
     do, so cache the rendered line and invalidate on a stat() fingerprint
     of each tool's path+mtime+size.  Steady state: a few stat calls.      */
  {
    static const char *TOOLS[] = {"python3", "node", "cc",     "git",
                                  "rustc",   "go",   "uv",     "just",
                                  "rg",      "jq",   "docker", "fd",
                                  NULL};
    /* "v2;" is the rendered-line format; bumping it orphans old cache files */
    char fp[2048] = "v2;";
    size_t fl = strlen(fp);
    for (int i = 0; TOOLS[i]; i++) {
      /* search $PATH, not just the system bindirs: the version line below is
         produced by `command -v`, so anything it can find must be fingerprinted
         here or a version bump never invalidates the cache */
      char full[512];
      struct stat st;
      if (!which_path(TOOLS[i], full, sizeof full) || stat(full, &st))
        continue;
      fl += (size_t)snprintf(fp + fl, sizeof fp - fl, "%s:%s:%ld:%lld;",
                             TOOLS[i], full, (long)st.st_mtime,
                             (long long)st.st_size);
      if (fl >= sizeof fp - 64)
        break;
    }
    unsigned long hash = 5381;
    for (char *p = fp; *p; p++)
      hash = hash * 33u + (unsigned char)*p;

    char cachedir[900], cachefile[1024];
    const char *js_home = getenv("JS_HOME");
    if (js_home && *js_home)
      snprintf(cachedir, sizeof cachedir, "%s/var/cache", js_home);
    else
      snprintf(cachedir, sizeof cachedir, "%s/.js/var/cache", HOMEDIR);
    snprintf(cachefile, sizeof cachefile, "%s/envctx.tools.%lx", cachedir,
             hash);

    char tools[2048];
    if (!slurp(cachefile, tools, sizeof tools)) {
      FILE *t = popen(
          "v(){ command -v $1 >/dev/null 2>&1 || return; "
          "printf '%s=%s\\n' \"$1\" \"$($1 $2 2>&1 | head -1 | "
          "tr -cd '[:alnum:]._+-' | cut -c1-22)\"; }; "
          "{ v python3 -V & v node -v & v cc -dumpversion & v git --version & "
          "v rustc -V & v go version & v uv -V & v just --version & "
          "v rg --version & v jq --version & v docker -v & v fd --version & "
          "wait; } "
          "2>/dev/null | sort",
          "r");
      size_t o = 0;
      tools[0] = 0;
      if (t) {
        char line[256];
        while (fgets(line, sizeof line, t)) {
          chomp(line);
          if (!line[0])
            continue;
          char *eq = strchr(line, '=');
          if (eq) {
            size_t nl = (size_t)(eq - line);
            char *v = eq + 1;
            /* "Python3.14.6", "versiongo1.26.5linuxamd64", "v24.14.1" all carry
               a name/word prefix and sometimes a platform suffix; keep the
               number. */
            while (isalpha((unsigned char)*v))
              v++;
            while (*v && !isdigit((unsigned char)*v))
              v++;
            char num[32];
            size_t j = 0;
            for (char *p = v; *p && j < sizeof num - 1; p++) {
              if (isdigit((unsigned char)*p) || *p == '.')
                num[j++] = *p;
              else
                break; /* first letter/dash after the digits = build metadata */
            }
            num[j] = 0;
            while (j && num[j - 1] == '.')
              num[--j] = 0;
            o += (size_t)snprintf(tools + o, sizeof tools - o, " %.*s=%s",
                                  (int)nl, line, j ? num : eq + 1);
          } else
            o += (size_t)snprintf(tools + o, sizeof tools - o, " %s", line);
          if (o >= sizeof tools - 80)
            break;
        }
        pclose(t);
      }
      /* best-effort cache write; a stale/unwritable cache is not an error */
      char tmp[1100];
      snprintf(tmp, sizeof tmp, "%s.tmp%d", cachefile, (int)getpid());
      FILE *w = fopen(tmp, "w");
      if (!w) {
        /* make var/ and var/cache/, each when missing */
        char mk[1024];
        snprintf(mk, sizeof mk, "%s", cachedir);
        char *slash = strrchr(mk, '/');
        if (slash) {
          *slash = 0;
          mkdir(mk, 0700);
          *slash = '/';
        }
        mkdir(mk, 0700);
        w = fopen(tmp, "w");
      }
      if (w) {
        fputs(tools, w);
        fclose(w);
        if (rename(tmp, cachefile))
          unlink(tmp);
      }
    }
    printf("tools:%s\n", tools);
  }

  /* ---- recent shell commands, scrubbed ---- */
  /* ENVCTX_HIST=0 drops the whole block */
  for (int once = 1; once; once = 0) {
    int want = 5;
    const char *hn = getenv("ENVCTX_HIST");
    if (hn) {
      want = atoi(hn);
      if (want < 0)
        want = 0;
      if (want > HIST_MAX)
        want = HIST_MAX;
    }
    if (!want)
      break;
    build_skiplist();
    struct hist h[HIST_MAX];
    int n = read_history(h, want);
    printf("recent_shell(scrubbed, oldest first):%s\n", n ? "" : " -");
    for (int i = 0; i < n; i++) {
      scrub(h[i].cmd, b2, sizeof b2);
      char age[32] = "";
      if (h[i].ts) {
        long dt = (long)now - h[i].ts;
        if (dt < 0)
          dt = 0;
        if (dt < 60)
          snprintf(age, sizeof age, "now ");
        else if (dt < 3600)
          snprintf(age, sizeof age, "-%ldm ", dt / 60);
        else if (dt < 86400)
          snprintf(age, sizeof age, "-%ldh ", dt / 3600);
        else
          snprintf(age, sizeof age, "-%ldd ", dt / 86400);
      }
      printf("  %s%.180s%s\n", age, b2, strlen(b2) > 180 ? ".." : "");
    }
  }

  /* ---- standing rules for the agent reading this context ---- */
  const char *jd = getenv("JS_JAIL");
  if (jd && *jd) {
    char jt[1024];
    printf("rule: confined to %s (js -C): jailed commands, home hidden, /tmp "
           "private; file tools refuse paths outside %s and its bound paths.\n",
           tilde(jd, jt, sizeof jt), jt);
  }
  return 0;
}
