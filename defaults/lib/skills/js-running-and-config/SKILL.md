---
name: js-running-and-config
description: Running and configuring js: `js -p` headless and `--json`, the REPL, ACP, flags such as `-a` `-C` `-n` `--home`, which js binary is running, jsrc, `/set` and `JS_*` precedence, project `.js/` layers, ~/.js home paths, isolation and the `-C` jail. Load when a flag, setting or path does not do what was expected.
paths:
  - "js/cli.py"
  - "js/command_line.py"
  - "js/cli_options.py"
  - "js/settings.py"
  - "js/turn_settings.py"
  - "js/config.py"
  - "js/setting_layers.py"
  - "js/paths.py"
  - "js/jail.py"
  - "js/home.py"
  - "js/setcmd.py"
  - "js/fset.py"
  - "js/dotenv.py"
  - "js/headless.py"
  - "js/prompt_run.py"
  - "js/repl.py"
  - "js/acp_agent.py"
  - "js/web.py"
  - "defaults/settings.json"
  - "settings.json"
  - "settings.local.json"
  - "jsrc"
  - "jsrc.local"
---

# Running and configuring js

Every fact here was checked against the code (and most of them by running
js). When something here and `docs/` disagree, the code wins. Detail lives
in `references/`; the map of source files is at the end.

## First: which js are you running?

- `js` on PATH is `~/.local/bin/js`. It runs the release `just install` made
  last, a frozen copy of the checkout with its own venv, so **an edit in
  `~/js` reaches it with the next `just install`**.
- In a worktree or another checkout, run that tree's code with `just run …`
  (or `uv run js …`) inside it. Never call `.venv/bin/js` directly: nothing
  syncs it to `uv.lock`.
- To test without touching the real profile, use `--home /tmp/jsh` (or
  `JS_HOME=/tmp/jsh`). Every start writes the home skeleton into the
  selected home.
- `*** <home> is in the layout before etc/ and var/, which js does not
  read.` means js cannot use that home, and it exits 2; see
  references/jail-and-home.md "Old layouts".

## Modes at a glance

| You want | Invocation | Notes |
|---|---|---|
| One answer, from a script | `js -q -p "task" </dev/null` | stdout = the answer only; stderr = `js_session`, the model, tool lines. |
| Prompt from stdin | `js -p - < prompt.md` / `cmd \| js` | `cmd \| js -p "TEXT"` sends `TEXT\n\nSTDIN`. |
| Files as the prompt | `js -f a.py -f shot.png -p "review"` | `-f` alone is a run too. |
| Machine-readable | `--json` (one object) / `--json-stream` (JSON Lines) | `--json` drops the error text; the stream has an `error` event. |
| Resume a chat | `js --session NAME -p "…"` / `js -lp "…"` | NAME is created when not found (a generated-looking name that matches nothing exits 2). |
| Throwaway | `js -n -p "…"` | No chat saved (logs still written). |
| Confined to a directory | `js -C DIR -p "…"` | Tools under bubblewrap; see below. |
| Interactive | `js` | REPL; `/help`. |
| Editor/IDE client | `js --acp` | ACP over stdio, each prompt a fresh worker. |
| Browser | `js web [--lan]` | Page over one `js --acp`; `--lan` lets the home network in, without a login. |
| Commit work | `js --commit [DIR] [-p context]` | Built-in commit agent; never pushes. |
| Benchmark agents | `js --bench AGENT[:NN..MM]... --stats-json out.json` | Runs their `NN-benchmark.md`; globs like `benchmarks/*`; `--session RUN` finishes a stopped run. |
| Media | `js generate --t2i -p "…" -o x.png` | Own parser: `js generate --help`. |
| Check config | `js --verify [AGENT] [--json]` | Read-only. |

How js decides (first match wins): a `js <command>` word →
`--loop` → `--verify`/listings → `--compact` → the
agent has `NN-benchmark.md` (auto-bench, **even with `-p`**) → headless
when `-p`, `-f`, **a non-TTY stdin**, or the agent's startup exchanges →
REPL. So cron, CI, `subprocess` and agent shell tools are always headless.

## Recipes

### Run js headless from a script and get the answer

```bash
answer=$(js -q -n -p "Summarise CHANGELOG.md in 5 bullets" </dev/null) || echo "js failed: $?"
```

With structure, resumable, and the error reason when it fails:

```bash
js -q --session nightly-audit --json-stream -p - < task.md \
  | jq -rc 'select(.type=="end" or .type=="error")'
```

From Python, use the tested driver beside this file,
`scripts/run_js.py` (`run_js(prompt, jail=…, session=…)` → answer, ok,
exit_code, session, error, tool_calls). It sends the prompt on stdin
(`-p -`) so any text works, even text starting with `-`, and it closes stdin
so js never waits on it.

Exit codes: 0 answered · 1 no answer or a turn/provider error · 2 usage or
config error · 124 `--cap` ran out · 130 ^C, **SIGTERM or SIGHUP** during a
turn (a `timeout` wrapper looks like ^C).
Shapes of `--json` and every stream event: references/headless-and-acp.md.

### Run it against another directory safely

```bash
js -C ~/benchmarks/pelican/qwen3-27b -n -p "Draw a pelican on a bicycle as pelican.svg"
```

- DIR becomes the cwd and is the only writable place besides the private
  `/tmp` (one per js process, **deleted at exit**). The system is
  read-only: the whole host `/` (`JAIL_ROOT full`), or only `/usr` `/bin`
  `/sbin` `/lib*` `/etc` `/opt` `/nix` `/proc` `/dev` (`JAIL_ROOT system`,
  the stock default); `/home`, `/run/user`, network mounts, `~/.js`, `~/.ssh`,
  `~/.gnupg`, `~/.aws` … are hidden. The network is on. Connecting to the
  docker, containerd, podman, libvirt, incus and lxd sockets, to a socket
  inside a `JAIL_BIND` path, or to a host abstract socket (X11) is refused
  (Landlock), and so is `sudo` (`no_new_privs`).
- Settings, agents and `.env` come from **DIR's** project chain, but no file
  in DIR sets `JAIL_BIND`, `JAIL_HIDE` or anything else that opens the jail:
  give those with `--extra`, `JS_JAIL_BIND` or in the home.
- **`$JS_WORK` is invisible inside the jail.** Anything to keep must go in DIR.
- More paths: `--extra 'JAIL_BIND=["~/.gitconfig","~/.config/git","~/.local/share/uv","~/.cache/uv","~/inbox:rw"]'`.
  This *replaces* the stock list, so carry the stock entries along.
- In prompts, `%%CURRENT_DIR%%` is DIR; `{{PWD}}` is where js was
  *launched*, not DIR.
- `-C` under the js home (`~/.js`, or the `--home` dir) is refused (it is
  hidden). bwrap must be installed.
- A chat started under `-C` is resumed in its jail; the `Continue:` line names it.
- Separate runs need separate DIRs (and `-n` or distinct `--session`
  names). Runs that share a DIR read each other's output.

### Set X for one run / for a project / for good

| Scope | How |
|---|---|
| One run | `--extra KEY=VALUE` (repeatable; beats env and every config file), a dedicated flag (`-r high`, `--max-out 8000`, `--temperature 0.2`, which beat `--extra`), or `JS_KEY=VALUE js …`. On a resumed session the model and effort move only with `-m`/`-r`. |
| A named bundle | `~/.js/settings.NAME.json` or `.js/settings.NAME.json`, then `--preset NAME`. |
| A project (shared) | `"KEY": value` in `<repo>/.js/settings.json` (`js init` makes it). |
| A project (you only) | `<repo>/.js/settings.local.json` (wins over `.js/settings.json`; `js init --full` gitignores it). |
| For good | `"KEY": value` in `~/.js/settings.json` (the REPL takes the edit live), or `/set KEY VALUE` then `/save`. |
| Back to the layer below | `/set -KEY` (the session's start value); in a settings.json, take the key out (`null` clears it). |

The keys are setting names, in any case. Find them with `/set`, `/set GLOB`
(`/set *_TIMEOUT`), `/help set NAME`, or read `defaults/settings.json`
(every setting at its stock value, with what it does, in its tab and section).

Examples: the context window is `CONTEXT_SIZE` (env `JS_CONTEXT_SIZE`;
the older `JS_CONTEXT_WINDOW` is still read), and per model
`"CONTEXT_SIZE_PER_MODEL": {"provider/model": 524288}`. The agent is
`DEFAULT_AGENT`, or the one a resumed chat had last. A turn has no cap on model calls: it ends when the model stops.

### Resume what you ran

`js --session NAME` (create or resume) · `js --last` / `js -lp "…"` (this
agent's latest) · bare `js --session` (picker, needs a TTY, re-applies `-C`)
· `js --list-sessions --json` · `--session-key KEY` (stable
`derived-<hash>` per agent+cwd+key). A typo in NAME starts an empty chat.

## Settings in one screen

- Every setting is a `REGISTRY` row in `js/settings.py` with its stock
  value, tab, section and help in `defaults/settings.json`. Setting
  `NAME` = env `JS_NAME`.
- Settings live in `settings.json` per layer: JSON in tabs and sections,
  `_`-keys comments, real JSON values. A layer's `jsrc` is the commands js
  runs as it starts (`on`, `alias`, `exec`); a `set` line there still
  works, over the settings.json.
- **Precedence** (low → high, verified): `defaults/settings.json` <
  `~/.js/settings.json` < `~/.js/jsrc` < each `.js/` from the repo root down
  to the cwd (`settings.json`, `jsrc`, `settings.local.json`, `jsrc.local`)
  < presets < env `JS_NAME` < `--extra` < run flags. For `EFFORT`,
  `CONTEXT_SIZE`, `OUTPUT_TOKENS_MAX` and sampling, saved-login defaults sit
  above the config files and agent.yaml below env; **a resumed session's stamped model
  and effort beat env, `--extra` and `-u`**: use `-m`/`-r`.
- jsrc lines: `set KEY value`, `set -KEY`, `model x` (short names
  `model provider baseurl apikey`), `fset NAME value`, `load FILE`,
  `on EVENT ["PATTERN"] COMMAND` (or a `{ }` block of commands, over several lines),
  `alias`, `echo TEXT`, `say TEXT`. Comments are **whole lines only**: a trailing
  `# …` becomes part of the value.
- `/save` writes only what changed in this session, to `~/.js/settings.json`
  (or the isolation border's `.js/settings.json`); `on`/`alias` lines to the
  jsrc beside it. Nothing else writes the user's config.
- Names: UPPER_SNAKE, words spelled out; caps `_MAX`, killing timeouts
  `_TIMEOUT`, handle-returning waits `_WAIT`, files `_FILE`, dirs `_DIR`.
- Full detail (settings.json, jsrc syntax, `/set` forms, fset, `.env`, instruction files,
  hooks): references/settings-and-config.md.

## Where things live

`~/.js/` (or `--home`/`JS_HOME`): `jsrc`, `JS.md`, `bin/` (toolbox),
`etc/{agents,commands,auth,themes,keybindings,custom}`, `lib/skills/`,
`var/{sessions,log,cache,lib,archive}`, `tmp/`,
`home/<agent>/<chat>/` (= `$JS_WORK`), links `agents → etc/agents`,
`skills → lib/skills`. A chat is `var/sessions/<project>/<chat>/`
(`session.jsonl`, `session.txt`, `tool-results/`,
subagents in `agents/<name>-NN/`). Project overrides live in `<repo>/.js/`
(outside a repository, in any `.js/` from the start dir up to `$HOME`),
and the nearest layer wins. An untracked `.isolate` cuts off everything
above it, the home included. Instruction files: `~/.js/JS.md`,
`JS.local.md`, then for each dir from the repo root down: `.js/JS.md`,
`.js/JS.local.md`, `JS.md` else `AGENTS.md`, `JS.local.md` else
`AGENTS.local.md`. `CLAUDE.md` is never read. Detail:
references/jail-and-home.md.

## Mistakes agents make

1. **Flags are exact**: case-sensitive (`-c`, `-P`, `--Help` exit 2), no
   abbreviations, and no glued short values (`-sNAME`, `-C/dir`, `-p"x"` exit
   2). Clusters of bare switches are fine (`-qn`).
2. Unquoted prompts: `js -p fix the bug` → `unrecognized arguments: the bug`.
3. A prompt starting with `-`: use `--prompt=-x`, or stdin with `-p -`.
4. A parent that leaves stdin open: `-p TEXT` reads a stdin pipe to EOF and
   hangs. Use `</dev/null`.
5. Expecting a REPL from a non-TTY: you get headless and `Prompt is empty.`
6. `--json` and looking for the error text: it is on stderr only.
7. `--list-sessions`, `--list-providers`, `--list-logins` without `--json`
   (refused). No listing takes `--json-stream`.
8. `js acp`, `js --init`, `js --rotate`: these do not exist. Use `js --acp`, `js init`, `js rotate`.
9. A command after an option: `js -q rotate`. The command must be the first
   word (only `--home` may precede it).
10. `js -a AGENT -p …` on an agent with `NN-benchmark.md` files benches it
    instead of answering.
11. `--you-are` for a tools test: it runs with zero tools. Use
    `--append-system-prompt`.
12. Copying `defaults/*` into `~/.js/etc/`: a home file shadows the stock
    one forever. Override single entries (`fset NAME v` in jsrc) instead.
13. `js --home X init` to scaffold a *project*: with `--home` it initialises
    the home. Use `JS_HOME=X js init`.
14. Expecting hooks (`on … exec`) to be jailed by `-C`: they run on the
    host. MCP stdio servers are jailed, and one that cannot start in the
    jail is off for the run; an HTTP server runs wherever it runs.
15. `just install` from a worktree (refused), or `just commit ARGS` (just
    reads the args as recipe names).
16. Expecting `--tools jev` (or an agent.yaml list) to be jev alone: every
    MCP server's tools stay loadable through `tool_discovery` (or on the
    surface, for a server whose `MCP_SERVERS` `load` is `eager`) unless the
    list bans them. `--tools "jev, mcp:ban"` or `--tools "*:ban, jev"` is
    jev alone; `ptyd:ban` drops one server; `--no-mcp` drops them all; a
    server's `"load": "off"` drops it from every run until you change it.

## References

- references/command-line.md: every option by group, the parsing rules,
  the `js <command>` table.
- references/headless-and-acp.md: mode selection, prompt assembly,
  sessions, stdout/stderr, exit codes, `--json`/`--json-stream` shapes,
  listings, `--loop`/`--lock`, ACP, mode detection.
- references/settings-and-config.md: registry and naming, precedence,
  jsrc syntax, `/set` `/save` `/load`, presets, env and `.env`, context
  window, fset, stock-file overrides, instruction files, hooks.
- references/jail-and-home.md: `-C` mounts and limits, `JAIL_BIND`,
  resume and subagents under a jail, home layout, old-layout map, chat
  directory, project chain and `.isolate`, `js init`.
- references/repl.md: line handling, every slash command, markdown
  commands, keys and editing.
- references/install-and-dev.md: the launcher, `just install|run|sync`,
  changing js, testing with a throwaway home and a fake endpoint.
- scripts/run_js.py: headless driver (CLI and importable).

## Source map

| File | Holds |
|---|---|
| `js/entry.py` | Console entry; bare `-h` prints usage without loading the rest. |
| `js/cli.py` | `main`: home, startup, commands, login words, refusals, `_setup` (`-u`, `.env`, jail), mode dispatch (`_run_args`), `_run_headless`. |
| `js/command_line.py` | The argparse parser (every option, groups, help) and argv re-writing helpers. |
| `js/cli_options.py` | `RunOptions`: the prompt-shaping switches (`--chat`, `--you-are`, `--tools` …) and what each turns off. |
| `js/commands.py` | The `js <command>` table → `generate_cli`, `init_cli`, `rotate_cli`, `cleanup_cli`, `schedule_cli`. |
| `js/home_cli.py` | `--home` extraction. |
| `js/prompt_run.py` | The `-p` run: prompt assembly, the turns, the answer, the Continue line. |
| `js/headless.py` | `--json` / `--json-stream` event writer and final object. |
| `js/listings.py` | `--list-*` output. |
| `js/loop_controller.py`, `js/agent_lock.py` | `--loop`, `--lock`. |
| `js/acp_agent.py`, `js/acp_turn.py` | ACP server; per-prompt worker. |
| `js/web_cli.py`, `js/web.py`, `js/web_page/` | `js web`: the command, the server, the page. |
| `js/repl.py`, `js/repl_*_commands.py`, `js/repl_commands.py` | REPL loop; the slash command table. |
| `js/run_opening.py` | A session opened for `-p`, the REPL, `--compact` and `--bench`: settled run, history, notices. |
| `js/run_assembly.py` | Config + agent + model → a settled run (shared by `-p`, REPL, `--bench`, swarm). |
| `js/settings.py` | `REGISTRY`, env names, `defaults/settings.json` loading and layout (tab, section, doc), `knob`/`live_value`. |
| `js/turn_settings.py` | `TurnSetting` rows → `Config` / `ToolContext` fields, subagent inheritance. |
| `js/setting_layers.py` | Layer collection: settings files, jsrc files, env, `--extra`; `set -KEY` baselines. |
| `js/settings_file.py`, `js/settings_watch.py` | settings.json read, checked and edited in place; the REPL's live re-read. |
| `js/config.py` | `run_settings`, `config_files`, presets, session lookup, instruction files, `Config`. |
| `js/setcmd.py`, `js/jsrc_line.py`, `js/setting_values.py` | `set`/`fset`/`on`/`load` lines, line syntax, value coercion. |
| `js/settings_save.py`, `js/repl_settings_commands.py` | `/save` editing; `/set` `/save` commands, a live reload applied. |
| `js/fset.py` | Formats, palette, themes. |
| `js/dotenv.py` | `.env` loading. |
| `js/paths.py` | The home map (docstring), project chain, `.isolate`, chat dirs, names. |
| `js/home.py` | Old-layout refusal and notes, `tmp/` sweep. |
| `js/jail.py` | bubblewrap jail, `JAIL_*`. |
| `js/events.py`, `js/hookexec.py`, `js/standalone_hooks.py` | `on` hooks. |
| `js/install.py`, `justfile` | Install-time prompts; recipes and the launcher. |
| `defaults/settings.json`, `defaults/etc/fset` | Stock settings with their help and layout, stock look. |
