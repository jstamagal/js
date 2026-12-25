# `-C DIR` and the jail; the home; the project chain

## `-C DIR`

`-C DIR` works in every mode (`-p`, REPL, `--commit`, `--bench`, …). js
has no plain "chdir" flag: for an unjailed start directory, `cd DIR && js`.

Order in `cli._setup`: settings are read for DIR (so the model, the agent
and the MCP servers can come from **DIR's** project chain; what shapes the jail
cannot, see below), `.env` is
loaded from DIR upward, the jail is entered and self-tested
(`bwrap … -- true`, 30 s), then js `chdir`s to DIR's real path and sets
`JS_JAIL=DIR` in its own environment.

Refusals (exit 2, one line): not a directory; `/`; `bwrap` not on PATH
(there is no unjailed fallback); DIR inside a `JAIL_HIDE` path (the default
hides `~/.js`, and the `~/.js` entry also covers a `--home`/`JS_HOME` home,
so **`-C` into anything under the js home is refused**, agent
workspaces and `~/.js/home/<agent>/js-<topic>` worktrees included); bwrap
cannot start (`-C: bubblewrap cannot start a jail: …`, e.g. inside another
jail).

### What is jailed

- **Under bubblewrap**: every tool that starts a process — `shell`, the
  Python kernel (and the toolbox on it), `terminal`, `pi_bash`, the `rg` of
  `fs_search`,
  the browsers of `browse` and `browser_probe` (the latter with the GPU:
  `/dev/dri`, and `/sys` read-only),
  MCP stdio servers (one that cannot start in the jail is off
  for the run, and its `tool_discovery` entry says why in one line).
- **Path-checked** (a path outside is one `ERROR: … is outside the
  jail` line, and a link put in a checked path's place since is not
  followed): `read`, `write`, `patch`, `remove`, `fs_search`,
  `pi_read`/`pi_edit`/`pi_write`, `fetch` `file://` and `save=`, local
  pages for `browse`, the `browser_probe` file server.
- **Not jailed**: MCP HTTP servers (js does not start them; a jailed agent
  reaches one over the shared network), `exec` and `on` hooks, envctx, and
  the inline directives of a prompt file outside DIR (they run while the
  prompt is built). Hooks and directives of a file in DIR run in the jail. js's own git
  runs in a jail of its own, with or without `-C` (`js/jailed_git.py`); only
  `git commit` runs on the host, for the repository's hooks and your signing key.
- What js itself reads for the model (skills, agents, instruction files,
  attachments) is not read through a link in DIR that leads out of the jail.
- File tools see less than the shell: DIR, binds, the private tmp, spilled
  tool results and PATH dirs. `read /etc/passwd` is refused while
  `shell cat /etc/passwd` works (the system is read-only, not hidden).

### What a file in DIR cannot set

A jailed run can leave files in DIR for the next `js -C DIR`, so under `-C`
no file in DIR opens the jail. From DIR's `.js/` (settings files, jsrc,
presets, and the files a jsrc there loads):

- `JAIL_*`, `PARANOID_MODE`, `SHELL_ENV_KEEP`, `MODEL_POLICY`, the
  `*_INSTRUCTION_FILES`, and every setting that names a program or a file js
  uses on the host (`HOOK_SHELL_PROGRAM`, `EDITOR_PROGRAM`, `COPY_COMMAND`,
  `HISTORY_FILE`, …; `host=True` in `js/settings.py`) are not taken. One
  startup line names them. They come from the home, a `.js/` above DIR, the
  environment (`JS_JAIL_BIND='["~/data"]' js -C DIR`) or `--extra`.
- A jsrc runs `set`, `fset`, `load`, `exec` and `on EVENT exec …`; the `exec`
  runs in the jail. Any other command (`alias`, `/jail`, …) is refused with a line.
- A `.isolate` in DIR still leaves the home's values of those settings in force.
- js's own `PATH` leaves out the directories in DIR, so a `git` put in
  `DIR/.venv/bin` never runs on the host. Jailed commands have the whole `PATH`.
  For what the operator names (`exec`, inline code, the editor) DIR's
  directories come last.

### The root view: `JAIL_ROOT`

`JAIL_ROOT` picks what a jailed command sees at `/`:

- `full`: the host's `/`, read-only, with the rows below on top.
- `system` (stock, every model): only the `JAIL_SYSTEM_DIRS` entries of `/` (stock `/usr`, `/bin`,
  `/sbin`, `/lib`, `/lib32`, `/lib64`, `/libx32`, `/etc`, `/opt`, `/nix`;
  missing ones skipped, symlinks kept as symlinks), read-only, bwrap's minimal `/dev`, the private `/tmp`, `/home` and
  `/run/user` as empty tmpfs, and the file `/etc/resolv.conf` points to
  (`/run/systemd/resolve/stub-resolv.conf` with systemd-resolved). DIR, PATH
  directories, `JAIL_BIND` and `/jail add` binds appear at their paths, with only
  the directories leading to them; `/srv`, `/mnt`, `/media`, `/var`, `/root`,
  `/sys`, `/boot` and every other entry of `/` do not exist.
- `auto`: the model's `MODEL_POLICY` `jail_root`, else `full`. Each command
  reads its context's model, so a subagent follows the model it runs; a
  kernel or terminal session started under another view is replaced.

### Mount layout of each jailed command

| Path | Inside the jail |
|---|---|
| `/` | `full`: read-only bind of the host (per entry when a network mount sits in `/`); `system`: only the `JAIL_SYSTEM_DIRS` entries, read-only |
| DIR | read-write, at its real path |
| `/tmp` | a **private** tmp for this js process, shared by its commands, deleted at exit |
| `/home`, `/run/user`, the operator's home, every NFS/CIFS/sshfs mount | empty (`JAIL_BASE_HIDDEN_DIRS`, `JAIL_HIDE_OPERATOR_HOME`, `JAIL_HIDE_NETWORK_FILESYSTEMS`). A write there says `Permission denied`: it would be gone with the command. Only where programs keep caches and state (`~/.cache`, `~/.config`, `~/.local`, `~/.npm`, `~/.cargo`, … `_PROGRAM_DIRS` in `js/jail.py`) and in `/run/user` can a command write, and that is gone with it |
| PATH dirs under a hidden tree, `~/.rustup`, the kernel interpreter | bound back read-only |
| `JAIL_BIND` entries, `/jail add` binds | as given (`:ro` default, `:rw`); a read-only `~/.cache/uv` takes writes that are gone with the command, unless DIR holds it |
| `JAIL_HIDE` entries | blanked even inside DIR or a bind; the writable directories above one cannot be renamed |
| `<home>/tmp` | the private js-tmp (not the real one) |
| `<home>/var/cache/jail/<pid>-XXXX/` | read-only but for its `tmp/` and `js-tmp/`; js's held writes and a chatless run's `tool-results/` |
| `<home>/var/sessions/<project>/<chat>/tool-results/` | read-only, so spilled results can be read |
| `DAEMON_SOCKETS` (`/run/docker.sock`, `/run/docker`, `/run/containerd`, `/run/podman`, `/run/libvirt`, `/run/incus`, incus/lxd `unix.socket`) | visible, but connect() is refused (EACCES), whatever DIR, `JAIL_BIND` and `JAIL_HIDE` say; a socket the daemon makes again later is refused too |
| a unix socket inside a `JAIL_BIND` or `/jail add` path made outside the jail (e.g. `~/.cache/cua-driver/cua-driver.sock`) | connect() refused; the bind's files stay as given; a bind naming the socket itself keeps it |
| abstract unix sockets made outside the jail (`@/tmp/.X11-unix/X0`, ICE) | connect() refused (EPERM) |
| sockets in DIR, the jail's `/tmp`, the kernel's socket dir, ones a jailed command makes, other system sockets (system bus, nix, tailscale, journald) | reachable |
| setuid programs (`sudo`, `pkexec`) | refused: bwrap sets `no_new_privs` |
| network | **shared with the host** (no net unshare), so TCP listeners on the host are reachable |
| processes | one pid namespace for all commands of this js, with its own `/proc` in both views: a background server outlives its command, a later command can see and `kill` it, no host process is visible, and all of it ends with js, also when js is killed |
| kernel keyring | an empty session keyring per command; the operator's keys are not readable |

The socket rules are one Landlock domain per command (`js/jail.py`
`_SOCKET_GUARD`, run on js's own interpreter inside bwrap after its mounts):
`LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET` plus `LANDLOCK_ACCESS_FS_RESOLVE_UNIX`
granted on every entry off the way to a denied path. It needs Landlock ABI 9;
without it every jailed command, and so `js -C`'s self-test, fails with one
line. Two jailed commands are two domains: a server one shell call starts on
an abstract socket, or on a path socket inside a `JAIL_BIND` path, is not
reachable from the next call; one in DIR or `/tmp` is.

Environment inside the shell tool: with `PARANOID_MODE off` (the default)
all of js's environment, provider keys and `JS_JAIL` included, plus
`JS_HOME`, `JS_WORK`. With `PARANOID_MODE on` only `SHELL_ENV_KEEP` (`PATH
HOME USER LANG LC_ALL TERM PWD SHELL BEADS_ACTOR`), the `env` names, `JS_HOME`
and `JS_WORK`; provider keys and `JS_JAIL` are not there. With
`PARANOID_MODE off`, `JAIL_ENV {"HF_TOKEN": "HF_READ_ONLY_TOKEN"}`
passes a host variable in under another name; with it on, `JAIL_ENV` adds
nothing. An unset or empty source
removes the destination from the child environment. `TMPDIR` is unset unless a
`JAIL_BIND` entry covers `/tmp` read-only, in which case it points at the
private tmp.

### The js home inside the jail

Only `<home>/tmp` (private), the jail's own private dir and each chat's
`tool-results/` (read-only) are visible. **`$JS_WORK`
(`<home>/home/<agent>/<chat>/`) does not exist inside**, although the
variable is set; anything the model should keep must go in DIR. Binding it
needs both `--extra 'JAIL_HIDE=["~/.ssh", …without ~/.js…]'` and
`--extra 'JAIL_BIND=["<home>/home:rw"]'`: a bind inside a hidden path is
skipped.

### `JAIL_BIND`

A JSON list of `"path"`, `"path:ro"` or `"path:rw"`; `~` expands; the path
must be absolute; missing paths are skipped. One that goes through a link
inside DIR is left out with a line that says what the link leads to. Stock:
`["~/.gitconfig", "~/.config/git", "~/.local/share/uv", "~/.cache/uv"]`.
Errors at `/set`/`--extra`: `bind path must be absolute or start with ~`,
`JAIL_BIND is a JSON list of "path[:rw]" strings`. Setting it **replaces**
the stock list, so carry the stock entries along:

```bash
js -C ~/bench/run1 \
  --extra 'JAIL_BIND=["~/.gitconfig","~/.config/git","~/.local/share/uv","~/.cache/uv","~/inbox:rw","/srv/models:ro"]' \
  -p "…"
```

Under `-C` in the REPL: `/jail add PATH[:rw]` binds a path for the session,
`/jail drop PATH` removes one, `/cd DIR` only moves inside the jail.

### Prompt variables under `-C`

`%%CURRENT_DIR%%` = DIR. `%%JAIL_DIR%%` = DIR, also under a bench fresh
directory, and empty with no jail. `%%CURRENT_PROJECT_ROOT%%` = DIR's repo root (or
DIR). `{{PWD}}` = **the directory js was launched from** (it reads js's
`$PWD`, which `chdir` does not change) — use `%%CURRENT_DIR%%` to point a
prompt at the jail. `%%JS_WORK%%` names a directory the jail cannot show.

### Subagents and resume

- Subagents run in-process: same jail, same binds, the parent's cwd; every
  `on_context` setting (JAIL_* included) is inherited.
- **A chat started under `-C` is resumed in its jail**, however it is named:
  the picker, `--session`, `--last`, `--session-key`, `JS_SESSION` (also from a
  `.env`) or a REPL `/session` switch. `-C` on the command line wins. The
  `Continue:` line names it too. `JAIL_BIND` is read again as at any start;
  `/jail add` binds return only under the same jail root.
- `%%LOOP%%` and `--loop` repeats run in the jail of the run before them.
- Sessions are filed under DIR's project: `var/sessions/<slug of DIR's root>/`.
- The jail tests (`tests/test_jail.py`) cannot run inside a jail: nested
  bwrap is skipped.

## The home

`--home DIR` > `JS_HOME` > `~/.js`, resolved once to an absolute path,
created when missing, exported as `JS_HOME`. A custom home adds `--home` to
every Continue line.

```
<home>/
  settings.json         operator settings (only /save and js init write it)
  jsrc                  commands run at start
  settings.NAME.json  jsrc.NAME   presets
  JS.md  JS.local.md    global instructions
  tools.yaml            tool rules
  bin/                  saved toolbox tools
  etc/
    agents/             agent prompt dirs        (link: agents -> etc/agents)
    commands/           NAME.md = /NAME
    auth/               logins.toml, .env (mode 600)
    themes/  web/  keybindings  custom/
    <rel path>          replaces defaults/<rel path> (fset, help/…, scaffold/…, schedule/…)
  lib/skills/           skills                   (link: skills -> lib/skills)
  var/
    sessions/<project>/<chat>/   chats; history.jsonl = prompt history
    log/                logs that belong to no chat (kill.log, board.log, schedule/)
    cache/              rebuildable: models-cache.json, modelsdotdev/, images/<sha256>,
                        agents/<agent>/{latest.json,run.lock}, jail/<pid>-…/, sessions.sqlite
    lib/                notes/, probes/
    archive/            js rotate / js cleanup output
  tmp/                  scratch; top-level entries older than TMP_AGE_MAX (86400 s) removed at start
  home/<agent>/<chat>/  the chat's workspace = $JS_WORK (made with the prompt)
```

Made at every start (`paths.layout_dirs`): `bin etc etc/agents lib
lib/skills var/sessions var/log var/cache var/lib tmp home` and the two
links. Everything else is made by its first writer; a missing directory
reads as empty. **Even `--help`-adjacent runs create this skeleton in the
selected home**, so test with a throwaway `--home /tmp/jsh`.

### Old layouts

A home with top-level `agents skills toolbox commands auth config custom
sessions logs state cache work worktrees plans probes archive` as real
directories is the layout before `etc/` and `var/`. js prints
`<home> is in the layout before etc/ and var/, which js does not read: …`
and **does not start** (exit 2); `js rotate` and `js cleanup` refuse such a
home too. `js init -b` (rename the home aside, lay a fresh one) or
`js init -a [DIR]` (also a verified tarball) runs there. In a home of the current layout an old-layout directory
that comes back is removed at start when empty, or named in one warning
when it holds files, and js starts.

| Old place | Now |
|---|---|
| `~/.config/js/`, `~/.local/share/js/` | `~/.js/` |
| `~/.js/agents/` | `~/.js/etc/agents/` (`agents` is a link) |
| `~/.js/skills/` | `~/.js/lib/skills/` (`skills` is a link) |
| `~/.js/toolbox/` | `~/.js/bin/` |
| `~/.js/auth/`, `~/.js/.env` | `~/.js/etc/auth/`, `~/.js/etc/auth/.env` |
| `~/.js/commands/`, `custom/` | `~/.js/etc/commands/`, `etc/custom/` |
| `~/.js/sessions/` | `~/.js/var/sessions/` |
| `~/.js/logs/` | `~/.js/var/log/` |
| `~/.js/cache/`, `state/` | `~/.js/var/cache/`, `~/.js/var/lib/` |
| `~/.js/work/` | `~/.js/home/<agent>/<chat>/` |
| `~/.js/keys` | `~/.js/etc/keybindings` |

## A chat directory

`var/sessions/<project>/<chat>/`. `<project>` is the slug (`/` and `_` →
`-`) of the project root (nearest `.git`), else the isolation border, else
the start directory: `-home-ronald-rump-js`. Files: `session.jsonl`
(append-only; first line `session_metadata` with cwd, home, agent, model,
mode, command), `session.txt`, `workspace`,
`tool-results/`; when used: `reads.json`, `images/`
(hard links of `var/cache/images`), `kernel/`, `attachments/` (ACP). Subagents: `<chat>/agents/<agent>-NN/`;
swarm runs: a `swarm-…/` chat holding one directory per member. Locks are
`flock` on the chat dir / `session.jsonl`; there are no lock
files.

## The project chain

- **Root**: the nearest directory at or above the start holding `.git` (dir
  or file). A submodule's `.git` file is lifted to the superproject; a
  worktree's `.git` file is a root of its own. No repository and no border →
  the chain runs from the farthest directory below `$HOME` holding a `.js/`
  (every parent, outside `$HOME`) down to the start dir, so each `.js/` up
  to `$HOME` is a layer (reel's per-project `.js/jsrc` is read); no `.js/`
  at or above → no chain, home only. That directory is not a root:
  sessions are still filed by the start dir.
- **Layers**: stock `defaults/` < home (unless isolated) < each `.js/` from
  the root down to the start dir. Nearest wins. An agent or skill directory
  in a nearer layer replaces lower ones whole.
- **What uses the chain**: `settings.json`, `settings.local.json`, `jsrc`,
  `jsrc.local`, presets,
  agents (`.js/etc/agents`), commands (`.js/etc/commands`), toolbox
  (`.js/bin`), skills (`.js/lib/skills`), `tools.yaml`, instruction files. **Not**: themes, help, fset,
  snippets, scaffold, secret-patterns (stock, then the home's `etc/`), and
  logins, `.env`, keybindings, sessions, logs, cache, tmp (always the home).
- **Project `.js/` layout**: `settings.json settings.local.json jsrc
  jsrc.local JS.md JS.local.md tools.yaml etc/agents/ etc/commands/ lib/skills/ bin/` + links `agents`, `skills`.
  `js init` makes it. A `.js/` that *is* the home is skipped as a project
  layer (a repo rooted at `$HOME` reads `~/.js` once, as the home).
- **`.isolate`**: an untracked `.isolate` (or `.js/.isolate`) in the start
  dir or a parent is a border: nothing above it is read, **the home
  included** (no home settings, agents, skills, `JS.md`); `/save` writes the
  border's `.js/settings.json`. The nearest untracked marker wins; a git-tracked one
  is ignored with a warning. Outside a repository the marked directory
  becomes the root and the sessions namespace. `--isolate` puts the border
  at the nearest project `.js/`; `--no-isolate` ignores every marker; the
  Continue line repeats either. The REPL banner shows
  `Config: isolated at LAYER`.

Verified with a repo `r/` holding `.js/` in `r`, `r/a`, `r/a/b`, started in
`r/a/b`: plain → home, r, a, a/b · `a/.isolate` → a, a/b · `--no-isolate` →
all · `--isolate` → a/b.

## `js init`

- **Project mode** (anywhere but the home): `git init -q` when not inside a
  work tree, then the `.js/` skeleton (`settings.json`, an empty `jsrc`,
  `etc/agents/`, `etc/commands/`, `lib/skills/`, `bin/`, each with
  `.gitkeep`, and the two links). `--full` adds `README.md`, an MIT `LICENSE`, `.gitignore` from
  `defaults/etc/scaffold/` (replaceable in `<home>/etc/scaffold/`). Never
  overwrites. Refused in `$HOME` itself.
- **Home mode** when cwd is the home, or holds it as `.js`, **or `--home`
  is on the command line**: missing layout dirs, a `settings.json` and an
  empty `jsrc`; copies no stock files. `-b` / `-a [DIR]` as above (refused while a chat is held).
- `js init agent NAME` → `<home>/etc/agents/NAME/{agent.yaml,01-prompt.md}` (prompt empty unless `-p`; `-t/-m/-r/--max-tokens/--secondary-model` or `-j JSON` set agent.yaml keys)
  (`a/b` nests). Always the home.
