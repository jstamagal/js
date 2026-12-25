# js

`js` is a personal terminal LLM harness written in Python. It runs interactive
chat, one-shot prompts, pipe workflows, local tools, parallel
subagents, and commit-agent workflows through the Vercel AI Python SDK (`ai-python`).
This repo is for a power user, not a product team. The design bias is low
friction with lots of settings: direct shell access, explicit sessions, prompt
directories as agents, rich model-facing tool descriptions, and no compatibility
aliases kept around just to make old prompts happy.

## Quick Start

On a bare box (Linux, x86_64 or aarch64, glibc or musl) with curl or wget:

```bash
curl -fsSL https://raw.githubusercontent.com/jstamagal/js/main/install.sh | sh
```

That asks sudo for git and a C compiler only when they are missing; `^C` in the
second it waits, then rerun with `sh -s -- --no-sudo`, keeps everything
rootless. `sh -s -- --yes` asks nothing (keys come from the environment:
`TYPESAFE_API_KEY=... sh -s -- --yes`). `--full` adds the tools agents reach
for. In a checkout, `just install` runs the same script; `just install --update`
moves everything to its latest release.

```bash

js
js -p "summarize this repo"
git diff | js -p "review this patch"
js --commit
js --commit /path/to/repo -p "mostly housekeeping"
```

`jswarm` points many agents at one task, all jailed in one directory and
working together over the swarm bus ([docs/swarm.md](docs/swarm.md)). It takes
js's flags plus `-n`:

```bash
jswarm -n 8 -C ~/sysv -p "rebuild System V unix from first principles"
jswarm -n 12 -u http://qwen4-35b-a3b@box:8317/v1 -m cpa/glm-5.3 -d -C ~/foo -f task.md
jswarm -n 4 -W cpa/glm-5.3 -C ~/foo -p "make the parser pass its tests"
```

`-W MODEL` adds a watcher that, each time the swarm goes quiet, ends the run or
posts the next step; it is the agent `util/swarm-watcher`, replaced by your
copy in `~/.js/etc/agents/util/swarm-watcher/`.

To update: `cd ~/js && git pull && just install`. Open js windows go on in their
own version, and an install that stops half way leaves the js you had. (Not so
when `~/.local/bin/js` still names the checkout's `.venv`: close the windows
before the pull.)

## What `just install` Sets Up

`install.sh` (behind `just install`) gets git, a C compiler and bash from the
package manager when they are missing, or, rootless, git from conda-forge
through pixi and Zig's clang as `cc`. Then eget, and through it the latest
release of every tool in [defaults/etc/tools](defaults/etc/tools/README.md) into
`~/js/tools/bin`: `uv`, `just`, `rg`, `fd`, `bat`, `fzf`, `ast-grep`, `aria2c`,
`obscura`, `nvim`, `go`, `node`; `--full` adds `gh`, `jq`, `yq`, `delta`,
`shellcheck`, `shfmt`, `ruff`, `hyperfine`, `sd`, `xh`, `watchexec`, `difft`,
`dust`, `btop`, `lazygit`, `duckdb`, `cmake`, `ninja`, `bun`, `pnpm`, `direnv`,
`hf` and `sculta` (with its MCP server and skill). js's own Rust programs are
downloaded too. Where there is no build of them for the machine, rustup brings
cargo to compile them, and without either js does their work in Python. Then js
itself: `js` and `jswarm` on PATH, the kernel, vision and browser
packages, the Chromium build `browser_probe` drives. One line at the top of
`~/.bashrc`, `~/.zshrc` and `~/.profile` sources `~/js/tools/env.sh`. Tab
completes `js` commands, options and their values in bash, zsh and fish.

Adding a tool is one file in `defaults/etc/tools/` (or `~/.js/etc/tools/`); see
its README. `scripts/distrobox-matrix.sh` installs js into a distrobox per
distro (and arm64) and checks each one.

A musl box goes without what has no musl build: Playwright (so the `browser`
extra and Chromium), obscura, cmake and ninja; nvim comes from its package
manager there.

An agent has `kernel` and `toolbox` when its agent.yaml lists them, like any
other tool. The `jev` tool needs `TYPESAFE_API_KEY`.

Python 3.12+ is required. The base packages include native extensions: core
tool validation needs `jsonschema`/`rpds-py`, and the provider SDKs need
`pydantic-core` and `jiter`. On Termux/32-bit ARM, these may need a local Rust
toolchain/build rather than an available wheel.

## Documentation

Start here:

- [docs/README.md](docs/README.md): documentation map.
- [docs/user-guide.md](docs/user-guide.md): commands, workflows, and daily use.
- [docs/technical-guide.md](docs/technical-guide.md): architecture and runtime internals.
- [docs/tool-system.md](docs/tool-system.md): registry, schemas, dispatch, and descriptions.
- [docs/tools-reference.md](docs/tools-reference.md): all public tools.
- [docs/subagents.md](docs/subagents.md): `task`, which agents may call which (`subagents/`, `media/`, `util/`), creating global/project agents, `agent.yaml`, isolation, and limits.
- [docs/inline-directives.md](docs/inline-directives.md): `{{VAR}}` / `!{sub}` / `` ```!lang `` expansion and the inline-code flag.
- [docs/configuration-and-sessions.md](docs/configuration-and-sessions.md): config precedence, full key reference, env vars, sessions, memory, and compaction.
- [docs/models-and-providers.md](docs/models-and-providers.md): ai-python routing, proxies, Claude naming, reasoning, vision.

## Project Map

```text
js/model_client.py                model I/O boundary over the `ai` SDK
js/runtime.py                     streaming tool-use loop
js/turn_dispatch.py               a turn's tool calls run and capped
js/toolkit/core.py                Tool, ToolContext, call_tool
js/toolkit/registry.py            registry assembly and selector filtering
js/toolkit/fs_tools.py            the file tools' table
js/toolkit/fs.py                  read/write/edit/remove
js/toolkit/pi_text.py             Pi's rules for them, in rust/files (or pi_plain.py)
js/toolkit/file_search.py         fs_search
js/toolkit/shell.py               shell
js/toolkit/fetch.py               fetch
js/toolkit/skill.py               skill
js/toolkit/subagents.py           task and subagents
defaults/etc/tool_descriptions/     model-facing tool contracts
defaults/                         stock settings.json, fset, agents, themes, help, skills and snippets
                                  each file can be shadowed in the selected home;
                                  agents also use project .js/etc/agents/
tests/                            offline, harness, smoke, and live/proxy tests
docs/                             full user and technical documentation
```

## Tool Surface

The public registry exposes canonical tool names only; use the names documented
in [docs/tools-reference.md](docs/tools-reference.md), not compatibility
spellings like `fs_read`, `fs_write`, `cat`, `grep`, or `semantic_search`.

## Config And Model Defaults

`--home DIR` selects a complete profile; otherwise `JS_HOME` or `~/.js` is used.
The chosen directory is resolved once and created if needed. Config, agents,
skills, sessions, logs, state, cache and scratch data stay within that profile.
Project `.js/` layers still apply in the working directory.

Settings are JSON: `~/.js/settings.json`, laid out in tabs and sections
(`model`, `subagents`, `look`, `mcp`, `jail`, `compaction`, ...), with real
JSON values and `"_comment"` keys for notes. `defaults/settings.json`, shipped
with js, holds every setting at its stock value with what it does, in the same
layout. Files layer lowest-to-highest as `defaults/settings.json`, then
`~/.js/settings.json`, then each project `.js/settings.json` and
`.js/settings.local.json` from the repository root down to the working
directory; env vars override files and CLI `--extra key=value` overrides env.
The REPL picks up an edit of a settings file as you save it. A `jsrc` beside
each settings file holds the commands js runs as it starts (`on`, `alias`,
`exec`, ...); a `set` line there still works. js never writes a config file on its
own: one exists once you write it, run `/save`, or run `js init`.
`defaults/settings.json` names no model: `MODEL` is the role `default`, which you
fill on `js --login`'s Roles tab, and `EFFORT` is `medium`; `-m` and `JS_MODEL` take
a role or a `provider/model`. Explicit
`PROVIDER`, `BASE_URL` and `API_KEY` are opt-in only; `JS_PROVIDER`, `JS_BASE_URL`,
and `JS_API_KEY` are env overrides. A model runs through a saved login, `PROVIDER`
or `BASE_URL`. OpenRouter also accepts `-m openrouter/<model>` with
`OPENROUTER_API_KEY` set. A provider's own env vars
(`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`, ...) fill its key and
base URL when nothing else sets them. Tune any setting live with
`/set <key> <value>` (and list them with bare `/set`). Files of commands run
with `/load <file>`; any REPL command works there without the `/`, including
typed event hooks (`on <event> <handler>`) and aliases (`alias <name>
<command>`). `/save` writes what you changed this session into
`~/.js/settings.json` in place: the settings you `/set`, the model you picked
and the entries you `/fset`, each in its section; new handlers and aliases go
into `~/.js/jsrc`. A setting you set back to stock leaves the file. Nothing from
the environment, a login or the defaults goes in, and every other key and
comment is left alone.

Everything js keeps outside a project lives in `~/.js/`, laid out like a
Unix filesystem: `settings.json` and `jsrc`; `bin/` for the tools agents saved; `etc/` for
configuration (`agents/`, `commands/`, `auth/` for logins, `themes/`,
`custom/`); `lib/skills/`; `var/` for what js writes, with one directory per
chat at `var/sessions/<project>/<chat>/`, filed by the project root (else the
directory js started in), holding the record `session.jsonl`, its readable
`session.txt`, its logs, images and subagent runs, and beside it
`var/log/`, `var/cache/`, `var/lib/` and `var/archive/`; `tmp/` for scratch;
and `home/<agent>/<chat>/`, each chat's workspace. The links
`agents -> etc/agents` and `skills -> lib/skills` keep the old names working. Session memory is
append-only JSONL with control marks; see the compaction section for
compaction commands.

## Setup Layers And Profiles

js includes seven reference skills for working with the harness. To make them
available globally in other agents, run this from the checkout with Node.js
and npx on PATH. Pass the agent IDs you use. Rerun after updating js to
refresh the exported copies. js does not read `~/.agents/skills`; it keeps
using its stock guides.

```bash
scripts/install-js-skills claude-code codex opencode
```

Stock files live under `defaults/`, which is laid out as `~/.js/` is:
`cp -a defaults/* ~/.js/` copies the whole stock setup into yours to tune, its
`settings.json` over the one you have. A file such as `~/.js/etc/themes/paper`
shadows the stock file `defaults/etc/themes/paper`, even when empty: a file in the
home's `etc/` replaces the stock file of the same relative path.
Agents and skills replace a whole directory by name. Nested agents use `/`
between directory names, so `js -a meta/workflow-creator` selects
`etc/agents/meta/workflow-creator/`. The `task` tool runs only the agents
under a `subagents/` directory (`js init agent subagents/NAME` makes one). Names in listings are the union of the layers.
Project `.js/` overrides agents (`.js/etc/agents`), skills (`.js/lib/skills`),
commands (`.js/etc/commands`), tools (`.js/bin`), settings.json and jsrc.
Themes, tool descriptions, help, snippets and scaffold templates use stock and home.
Settings files and jsrc files layer settings, and `defaults/etc/fset` loads before the /fset entries they set.

```bash
js --home ~/profiles/review -p "review this change"
JS_HOME=~/profiles/chat js --chat -p "hello"
js --list-agents
js --list-agents subagent,healthy
js init
js --list-models --json
js --list-sessions --json
js --list-providers --json
js --list-logins --json
js --verify --json
js -p "summarize this repo" --json
js -p "summarize this repo" --json-stream
```

`--home` beats `JS_HOME`, which beats `~/.js`. The directory is created when
missing; all configuration, credentials, sessions, logs, state, cache and tmp
use that home. Prompts can use `{{JS_HOME}}` or `%%JS_HOME%%`; shell commands
receive `$JS_HOME`. A missing named agent, theme or snippet is an error naming
the search directories.

`--json` writes one final object; `--json-stream` writes typed events while a run
executes. They are mutually exclusive. Models and agents have text and JSON
listings; sessions, providers and logins require `--json`.

Sampling flags override `--extra`, agent sampling and the config files: `--temperature`,
`--top-p`, `--top-k`, `--min-p`, `--top-n-sigma`, `--repetition-penalty`,
`--presence-penalty`, `--xtc-probability`, `--xtc-threshold`, `--dry-multiplier`,
`--dry-base`, `--dry-allowed-length`, `--dry-penalty-last-n` and
`--dry-sequence-breakers`. For example, `js -p "hello" --temperature 0.7 --top-k 40`.
The Continue line carries the effective model, effort, samplers, profile and
prompt/tool switches. A resumed chat session keeps chat mode.

## In the browser

`js web` serves your chats to the browser of this machine, and `js web --lan`
to the computers and phones of your home network, without a login.
See [In the browser](docs/user-guide.md#in-the-browser).

## T3 Code

Run `js --acp` to use js as a local Agent Client Protocol provider. In T3 Code,
open **Settings → Providers → Add provider → Show more → Local ACP command**.
Use the absolute path printed by `command -v js` as the executable, enter
`--acp` as one argument, and name the provider `js`. Select it in a thread.
The project's js configuration supplies the agent, model and tools.
See [ACP sessions and launch options](docs/user-guide.md#agent-client-protocol).

## Provider Management

`js --login` opens one full-screen app with four tabs: Providers, Keys, Roles
and Settings. Tab / Shift-Tab or 1-4 switch tabs; Esc or q leaves. Everything
happens on the screen, in the theme's colours: forms, pickers, checklists and
the wait while a server answers. A hint bar names the keys of the view you
are in, and the mouse wheel scrolls and a click selects.

Providers lists each saved login with a dot (green: a key and kept models;
gold: no models kept yet; red: no key where one is needed), its model count
and URL. Enter shows its address, masked key, API shape, headers and inference
parameters. Choose Update connection (`u`), Models (`m`), Parameters (`p`), Test
(`t`, sends `1+1=` and shows the answer), Rename (`r`) and Remove (`d`, asks
first). `a` (`+ Add provider…`) opens a type-to-filter list of every provider
js knows, saved logins and those your environment sets up first; `c`
(`+ Custom endpoint…`) adds a server under a name of your own with an API
shape (openai-completions, openai-responses, anthropic-custom, cliproxyapi).
Either opens a form for the base URL, the API key (it offers a key the
environment holds, never takes one unasked) and headers (`Name=value, …`);
Fetch models lists the server's models, then a checklist keeps the ones you
want: space keeps or drops one, `a` all or none of those shown, `/` filters,
`p` sets a model's own parameters, `+` adds an id the server did not list, `t`
tests one, `r` re-fetches, Enter saves. A server that is down can be saved
without models. Update is the same form, filled in: Save keeps the models,
Save and fetch models lists them again.

In the API key field or with `--api-key`, enter `file:PATH:VAR` for a variable
in a file or `file:PATH` for the whole file. js saves the link instead of the
key and reads the file each time it loads logins. It never writes to that file.

Keys lists the keys js asks for at install (`TYPESAFE_API_KEY`,
`SERPER_API_KEY`, `CONTEXT7_API_KEY`) and
every other name in `~/.js/etc/auth/.env`: whether js gets each from that
file, from the environment it started in (which wins), or nowhere, with its
value masked as PARANOID_MODE masks keys. Enter edits a key in place (the file
stays mode 600), `a` adds one, `d` clears one after asking.

Roles gives each model role (`js.model_roles`) its main model, its fallbacks and
an effort. DEFAULT is the main chat; LOOK, DO, CHECK and CUSTOM are the subagents
of those names, which run on the main agent's model while empty. js ships no
model, and the first login you save here offers to fill DEFAULT. Each row shows
the main model, the effort and how many fallbacks there are; an empty role shows
`auto →` the model it takes instead. Enter sets the main model: every kept
`provider/model` with its context window and price where the model catalog knows
them (type to search, Tab to pick a provider, a typed id no login lists can be
used as typed, and a family from a version up, `gpt-luna >= 6`), then the effort.
`f` opens the fallbacks in order, with what each one is here: `f` adds a family out
of those your logins list, `m` adds one model, Enter changes the row, `K` and `J`
move it up and down, `d` removes it. `e` changes only the effort, `n` adds a role,
`d` clears a stock role or removes one of your own. Roles are written to
`~/.js/settings.json`.

Settings holds every setting `/set` changes, in the tabs and sections of
`defaults/settings.json`, each with a plain-English description, an example,
its stock value, where its value comes from (stock, home, jsrc, project or
environment) and when a running js takes a change. ←/→ switch tabs, Enter or
space changes the row (a toggle, a choice, a value typed in place, a JSON
editor, the model picker), `r` takes it back to stock, `/` searches every
setting by its label, name and description. Changes are saved to
`~/.js/settings.json` at once; the labels and descriptions live in
`defaults/etc/settings_ui.json`. Keys stay in the Keys tab.

`js --login <id>` opens that login's details, or the form that adds it when it
is not saved; `js --models-edit <id>` opens its model checklist without
contacting the server; `js --logout <id>` removes it without a screen.

`js auth login` logs in from flags alone, with no screen, so an agent can do
it: it saves the login where the screen does, caches the models asked for, can
set the default model and can prove the key with one request. `js --login`,
`js --logout` and `js --models-edit` are `js auth login`, `js auth logout` and
`js auth models` under their short names, with the same flags; with no flags
`js --login [NAME]` opens the screen. `js auth list` shows the saved logins.

```bash
js auth login cpa-openai --api openai-completions --base-url http://box:8099/v1 \
  --api-key-env CPA_KEY --all-models --non-interactive
js auth login deepseek --api-key-env DEEPSEEK_API_KEY --test --json
js auth logout cpa-openai
```

`js auth login --help` documents every flag, the exit codes and what is saved.

## Compaction

`/compact [-m <model>] [focus]` and `/compact up to here` compact the focused
chat while it is idle (a worker window needs a saved chat). `js --compact <session>`
selects a chat offline. Compaction appends a mark to JSONL instead of rewriting history.

## Credits

What js reads in a provider's error message, to try again, take the next model or
stop, comes from [Hermes Agent](https://github.com/NousResearch/hermes-agent) by
Nous Research (MIT); the license text is in `js/failures.py`.

## Verification

```bash
just test        # the tests your change touches; `just test FILE` for the ones you name
just test-all    # the whole offline suite, once before a change lands
```

Live tests marked `ai_provider`, `e2e`, or `vision` need configured provider
credentials or a local OpenAI-compatible endpoint: `just test-live`,
`just test-vision`.
