# Configuration And Sessions

## Selecting a profile

`js --home DIR` uses `DIR` for the complete js home. The flag overrides
`JS_HOME`; without either, the home is `~/.js`. Startup resolves it once to an
absolute directory and creates a missing directory. An existing file is an
error. The resolved directory is exported as `JS_HOME` to prompts and shell
commands; `%%JS_HOME%%` is the same value during prompt expansion.

Each selected profile owns its config, agents, themes, skills, snippets,
commands, sessions, credentials, logs, state, cache, work and tmp. A separate
profile does not run migration from the operator's legacy locations. Project
`.js/` layers still apply; starting in the operator's home uses the selected profile for those
home-level layers. Session start records include `home`, and Continue hints
carry `--home` for a separate profile.


Configuration is read by `js.config.from_env()` at run start and stored in a
frozen `Config` dataclass. CLI flags override individual runs where supported.

A program that imports js can build a `Config` in code instead:
`Config(model=..., provider_id=..., provider_api_key=...)`. `model` is the one
required argument. Every other field has a default: no session is written
(the session file is `os.devnull`), and the per-turn settings are the
`defaults/settings.json` values unless `settings=` holds them. No settings file,
jsrc, env var or `~/.js` file is read.

## Config Files And Precedence

Each layer has two files: `settings.json`, its settings, and `jsrc`, the
commands js runs as it starts (`on` handlers, `alias`, `exec`, `load` and any
other command). `js` reads them in this order, lowest to highest:

1. `defaults/settings.json`, shipped in the package: every setting at its stock value
2. the home: `~/.js/settings.json`, then `~/.js/jsrc`
3. each project `.js/` from the repository root down to the working
   directory (outside a repository: from the farthest `.js/` below `$HOME`
   down): its `settings.json`, `jsrc`, `settings.local.json`, `jsrc.local`
4. presets (`--preset NAME`: `settings.NAME.json` then `jsrc.NAME`, in the
   home, then in each project `.js/`)
5. env vars
6. `--extra` CLI flags (may be repeated)

The repository root is the nearest directory at or above the working directory
holding a `.git`; inside a submodule it is the superproject's. Outside any
repository every `.js/` from the working directory up to, not including,
`$HOME` is a project layer (every parent, outside `$HOME`), the nearest
winning, and the directories from the farthest of them down are the chain
whose `JS.md`/`AGENTS.md` are read; a directory with no `.js/` at or above it
has no project layer. Sessions are still filed by the working directory
there: such a directory is not a project root. A `.js/` that is the home is
the global layer only, so a repository rooted at `$HOME` reads `~/.js` once.

### Isolation

A `.isolate` file in a directory, or in its `.js/`, is a border: no layer
above it is read. `~/.js` and every project `.js/` farther up are skipped for
settings, presets, agents, skills, commands,
toolbox, `tools.yaml` and instruction files, and so are the instruction files
of the directories above. The marked directory's `.js/` and every chain layer
below it stack as usual, over stock. js only reads markers; you `touch` and
`rm` them.

- js looks for a marker from the working directory up to, not including,
  `$HOME` (every parent, outside `$HOME`). The nearest one is the border.
- A marker inside a repository borders where it is. A marker above the
  repository root still cuts `~/.js`, but the border sits at the root:
  nothing above the root is read.
- Outside a repository a marked directory is a root of its own, so
  `touch ~/scratch/.isolate` makes `~/scratch/.js` the top layer for runs
  from `~/scratch` and below.
- A marker in `$HOME` or `~/.js` borders nothing, since only stock is under
  the home.
- A marker git tracks is ignored, and startup warns about it. Put `.isolate`
  in your global gitignore (`~/.config/git/ignore`).

`--isolate` uses the nearest project `.js/` as a border if it is closer
than any marker. `--no-isolate` ignores every marker for one run. The two
flags are mutually exclusive.
Neither touches a file. The REPL banner names the border and what set it.
Under isolation `/save` writes the border layer's `settings.json` (and its
`jsrc` for `on` and `alias` lines), the topmost layer the run reads. `~/.js` still holds sessions, logins, `.env`, key bindings, state
and logs.

### settings.json

A settings file is one JSON object, laid out in tabs and sections: each
top-level key is a tab, each key of a tab a section of it, and the settings
sit in the sections. A key starting with `_` is a comment: `_comment` says
what a tab or section holds, `_NAME` what setting `NAME` does. Values are
real JSON, so a list or an object is written across lines as it reads:

```json
{
  "_comment": "Your js settings.",
  "subagents": {
    "_comment": "The agents a task call starts: their model, how many and how deep.",
    "limits": {
      "_SUBAGENT_WORKERS_MAX": "Most subagents running at once in the whole process ...",
      "SUBAGENT_WORKERS_MAX": 16
    }
  },
  "jail": {
    "paths": {
      "JAIL_BIND": [
        "~/.gitconfig",
        "~/.cache/uv:rw"
      ]
    }
  },
  "look": {
    "theme": {
      "THEME": "crush"
    }
  }
}
```

A setting is its registered name (`MODEL`, `MCP_SERVERS`), spelled exactly;
its value is what the setting's type takes: a string, a number, `true` or
`false`, a list or an object; `null` is nothing set and clears what a lower
layer set. The `/fset` entries go in the `look` tab: `THEME`, `HOST_COLOR`,
`CODE_STYLE`, `TURN_RULE`, `MARK_*`, `COLOR_*`, `PALETTE_nn` and a message
format by its name. They are how js looks, so they sit with the display
settings and the settings screen shows them there; their stock values stay
in `defaults/etc/fset`. js reads a setting in whichever section it sits;
`/save` puts one where `defaults/settings.json` has
it, its help above it, and leaves every other key, comment and section as
they are.

A file js cannot use (not JSON, a value its setting does not take, an
unknown or misspelled name, a name set twice) is left out whole: js says
why in one line naming the file and line, and runs on the other layers. In
the REPL an edit of a settings file is picked up within a second: each
setting and `/fset` entry it changed is applied as a `/set` of it would be,
without a word in the chat, and
nothing else moves, so a `/set` of this session on another setting stays. A
broken edit says so in one line and the settings stay as they were until
the file is fixed. env vars and `--extra` still win over the file.

`defaults/settings.json` holds every registered setting, its help and the
layout: the tabs, the sections and their comments, which `/set` and
`/help set NAME` read. Do not edit it; set what you want in your own
`settings.json`. If it is missing, broken or leaves out a registered
setting, js stops at startup with one line naming the file.

### jsrc

A `jsrc` holds the commands js runs as it starts, one per line, `#` comments
allowed. A `set NAME value` or `fset NAME value` line still works there, over
the settings file beside it, and `set -NAME` puts the setting back to what
the layers below that file set; but settings belong in `settings.json`.

### /save

js never writes a config file on its own; `/save` does, and `js init` makes
a `settings.json` holding only its comment and an empty `jsrc` where there
are none. A `settings.json` that holds only what the operator set lets a
default changed in `defaults/settings.json` reach the box; a copy of it pins
every setting it holds. `/save` writes what changed in the session since it
started (or since the last `/save`): the settings `/set` changed, the model
`/model` or the picker chose and the `/fset` entries changed go into
`~/.js/settings.json` (the isolation border's under isolation); `on` handlers
and aliases added go into that layer's `jsrc`. Nothing the environment, a
login or js's defaults put in is written. A setting back at its stock value
leaves the file. A setting a
jsrc line, or a file it `load`s, sets back is named. With nothing changed, no file is written.

`PROVIDER`, `BASE_URL`, and `API_KEY` are unset (`null`) in
`defaults/settings.json`. A model routes through a saved login (a `provider/model` prefix
names it), through `PROVIDER`, built with the given base URL and API key, or,
with no provider, through `BASE_URL` as an OpenAI-compatible endpoint. A model
with none of these is refused with a not-logged-in message (`js/routing.py`,
`js/model_client.py`).

## Setting Reference

Every setting is registered in `js/settings.py` `REGISTRY` with its type; its
default, its tab and section and its help text (its `_NAME` comment) are in
`defaults/settings.json`. `/set` with no argument lists every setting and its
current value in that file's order, `/set NAME` shows one, `/set compaction`
one tab, `/set jail.paths` one section (a section's name alone works when no
tab has that name) and `/set *_FILE` the names a wildcard matches; `/help set NAME` prints a setting's help. What a setting
or an /fset entry can be set to is owned by `js/setting_choices.py`: the
choices of a name that takes one of a known set (every on/off setting,
`WINDOW_CLOSE`, `CODE_STYLE`, `THEME`, …) and the
bound of a number. `set` and `fset` refuse a value outside them, naming the
nearest choices; `/set NAME` and `/fset NAME` list them under
the value with the current one in brackets; `/help set NAME` and
`/help fset NAME` list them; Tab completes them after the name. Empty-state rendering uses `off` for false booleans, `<none>` for no-value
settings, and `<unset>` for settings that explicitly defer to provider defaults. With
`PARANOID_MODE` `on`, a set secret setting (`API_KEY`, `ENDPOINT_DEFAULT_KEY`, `EXTRA_HEADERS`,
`EXTRA_PARAMS`, `MCP_SERVERS`, and the tool keys such as `SERPER_API_KEY`) shows as `<set>`; with the default `off` it shows in full.

`PARANOID_MODE` also decides what the processes js's tools start get of its
environment. With the default `off`, the shell and `pi_bash` commands, terminal
sessions and the Python kernel get all of it,
provider keys and tokens included; the shell's `env` parameter changes
nothing. With `on`, a shell or `pi_bash` command gets only the names in
`SHELL_ENV_KEEP` (and the shell's `env` parameter), the `pdftotext` that
`read` runs on a PDF only `PATH HOME USER LANG LC_ALL TERM PWD SHELL`, and under `js -C` the kernel and
terminal sessions only the `SHELL_ENV_KEEP` names. Outside the jail the kernel
always gets all of it, and terminal sessions do unless
`TERMINAL_ENVIRONMENT_INHERIT` is off, which keeps them to `SHELL_ENV_KEEP` in
either mode. Shell and `pi_bash` commands get `JS_HOME`, `JS_WORK`,
`RUSTUP_HOME`/`CARGO_HOME` and the managed tools directory leading PATH in
both modes, and under `js -C` `JAIL_ENV` applies on top of every one of them.
A turn reads the mode as it starts, so `/set PARANOID_MODE on`
reaches the next command; a jailed kernel or terminal session started under
the other mode is restarted or stopped, as for a `SHELL_ENV_KEEP` change.

To keep screen masking after upgrading from `PARANOID_MODE extra`, change the
setting to `"PARANOID_MODE": "on"` in your `settings.json` or replace `JS_PARANOID_MODE=extra` with
`JS_PARANOID_MODE=on` in your environment.

Under `js -C DIR`, `JAIL_HIDE` paths (by default `~/.js`, `~/.ssh`, `~/.gnupg`,
`~/.netrc`, `~/.aws`, `~/.config/gh`) are empty in the jail. The `~/.js`
entry also covers the selected profile; an explicit replacement or empty list
controls the hide rules. These paths stay hidden whatever DIR and
`JAIL_BIND` show and whatever a command renames around them, and `js -C` refuses a DIR inside one. A hidden path created on the host while a long-running jailed
command (kernel or terminal session) is already running can be visible to that
command until it ends; file tools refuse it by name throughout.

Tool alias profiles (`TOOL_ALIASES`, a JSON list) let a model see alternate tool names without changing the
canonical tool handlers. Profiles are evaluated in order; each `match` value is
case-insensitive substring-matched against the active model id and provider id.
`match` may be a single string or a list of strings.
`aliases` maps canonical active tool names to model-facing names, for example
`{"read":"Read"}`. At runtime, a matching profile with no aliases usable for
the active tool registry is skipped, so a later matching profile can apply.
Aliases that collide with an active canonical tool name are also ignored.

## MCP Servers

`MCP_SERVERS` is a JSON-valued setting, in the `mcp` tab of a
`settings.json`; each entry is plain JSON, read the same wherever the
setting is held. A stdio server uses `command` and optional `args`/`env`:

```json
{
  "mcp": {
    "servers": {
      "MCP_SERVERS": {
        "Local Files": {
          "command": "python",
          "args": ["/opt/files-mcp.py"],
          "env": {"FILES_TOKEN": "secret"}
        }
      }
    }
  }
}
```

A streamable-HTTP server uses `url` and optional `headers`:

```text
set MCP_SERVERS {"Project API":{"url":"http://127.0.0.1:8765/mcp","headers":{"Authorization":"Bearer secret"}}}
```

The value is one JSON object, so combine both entries when using both transports.
Server names must normalize uniquely. A server requires exactly one of `command`
or `url`; HTTP URLs must use `http` or `https` and may not contain userinfo.

Either kind takes `load`, how its tools reach every agent:

- `"lazy"` (the default): loadable through `tool_discovery`. Nothing starts
  the server until a discovery or a load asks for it.
- `"eager"`: js connects to the server as a run starts (the REPL as it opens,
  `js -p` and each subagent as its turn starts) and its tools are on the
  agent's surface from the first model call, callable without
  `tool_discovery`, like js's own tools. One that does not start is named in
  one line at the turn's start, and `tool_discovery` lists its error.
- `"off"`: never started; its tools are nowhere, not even in the catalog.
  Turning it back on is changing that one word.

```text
set MCP_SERVERS {"notebooklm":{"command":"notebooklm-mcp"},"ptyd":{"command":"ptyd","args":["mcp"],"load":"eager"},"cua":{"command":"cua-desktop","args":["mcp"],"load":"off"}}
```

`load` replaced the old `enabled` field: an entry that still has `enabled` is
refused with a line saying to write `"load": "off"`. `/tools` in the REPL
lists the servers the model has, each `eager` or `lazy`.

Every agent with a tool list has every configured server's tools, loadable
through the canonical `tool_discovery` tool, whether or not its list names
MCP. The list turns them off with a ban, in the grammar of js's own tools
([tool-system.md](tool-system.md)): `mcp:ban` (every server and the `mcp_*`
controls), `ptyd:ban` (a server, by its normalized name),
`ptyd__term_start:ban` (one tool) or `ptyd__*:ban` (a glob), in `agent.yaml`
`tools:`, `--tools`, a `models:` profile or a tag. `"*:ban"` bans them too
unless a name allows one past it, and js connects only to the servers the
list does not ban. The list also sets a server's `load` for its own agent:
the server's or a tool's own entry (`notebooklm:eager`,
`ptyd__term_start:eager`, a bare `notebooklm`), or a glob over one server's
tools (`ptyd__*:lazy`), makes those tools eager or lazy for that agent;
`mcp` and broader globs (`*:eager`) only ban or let through, and leave each
server's `load` as it is. An agent's tool list is the one per-agent say over
MCP. `--no-mcp` turns every server off for the run and its subagents.

Under `js -C DIR` a stdio server starts inside the jail, and one that cannot
start there is off for the run (the catalog says so in one line); an HTTP
server runs where you put it and is reached over the shared network.

A lazy server's connection waits: configuring it starts no subprocess and
opens no HTTP connection. An MCP-scoped `tool_discovery` call initializes the
matching server(s), and loading one catalog id makes the tool callable from
the next model call on, its definition in an appended message (the tool list
the chat sends never changes); loaded tools last the session. A normal turn-owned host
(`js -p`, a subagent) closes every stdio process and HTTP session on exit; the
REPL's host keeps its connections for the session.

Configured credential values are always redacted, whatever `PARANOID_MODE` says,
from remote schemas, text/structured results, resources, prompts, errors,
progress/log notifications, provider tool results, and append-only session
JSONL. The credentials are every header value, and the environment values, URL
query values and stdio flag values (`--token value` or `--token=value`) whose
name says so. The last few KiB of a stdio
server's stderr go into its errors, redacted like the rest. Redaction is a
last-resort output boundary, not a reason to put secrets in prompts or
server-controlled content.

## Environment Variables

Registry-backed `JS_*` variables overlay all config files and use the same
coercion as `set`. Setting `NAME` reads env var `JS_NAME` (`TOP_P` <->
`JS_TOP_P`, `MODEL` <-> `JS_MODEL`). Three older env names are still read; the
new name wins when both are set:

| Old variable | New variable | Setting |
| --- | --- | --- |
| `JS_REASONING` | `JS_EFFORT` | `EFFORT` |
| `JS_CONTEXT_WINDOW` | `JS_CONTEXT_SIZE` | `CONTEXT_SIZE` |
| `JS_MAX_OUTPUT_TOKENS` | `JS_OUTPUT_TOKENS_MAX` | `OUTPUT_TOKENS_MAX` |

Default values are the values in `defaults/settings.json`.

A provider's own env vars (`OPENAI_API_KEY`, `OPENAI_BASE_URL`,
`ANTHROPIC_API_KEY`, ...) fill its key and base URL when the login and the
settings leave them unset (`js/providers.py`); the key goes only to that base
URL or the provider's own. They do not stand in for a
login, `PROVIDER` or `BASE_URL`: a model with none of them is refused.

The agent of a new chat is the `DEFAULT_AGENT` setting (`JS_DEFAULT_AGENT`,
default `defaultagent` in `defaults/settings.json`). `"DEFAULT_AGENT": "slim"`
in a `settings.json` picks it for every run under that layer; `JS_DEFAULT_AGENT`
beats the config files, and `--agent` or `js --commit` beats both. `--session-key`
looks for a chat of the agent named the same way. A saved chat
opened with `--session CHAT`, `--last`, `JS_SESSION` or the picker runs the agent it had
last, unless `--agent` names another, which then takes the chat over. When that
agent is gone, the chat opens on the default one and one line names the missing
agent. The setting is read once at startup: `/set DEFAULT_AGENT` in the REPL does
not switch the running session (`/agent NAME` does), and `/save` carries it to
later runs. `JS_SESSION` is still
read from the environment. CLI code threads the selected agent and session
through `Config` instead of mutating `os.environ`.

Code-running inline prompt directives are on by default; `JS_INLINE_CODE=0`
disables them (`--im-a-pussy` sets exactly that for one run). See
[inline-directives.md](inline-directives.md).

## `.env` Files

At startup `js` fills **unset** environment names from `.env` files
(`js/dotenv.py`). This is how tool keys that are read straight from the
environment — `SERPER_API_KEY`, `CONTEXT7_API_KEY` — reach a bare `js` on PATH. `just run` already got them
from the justfile's `set dotenv-load`; this makes both entry points behave the
same.

Files consulted, nearest first:

1. `./.env`
2. each parent directory's `.env`, up to the filesystem root, while
   `DOTENV_WALK_UP` is on (the default)
3. `~/.js/etc/auth/.env`

The real process environment always wins, and the nearest file wins over a
farther one: `SERPER_API_KEY=x js ...` beats every file, and a project `.env`
beats `~/.js/etc/auth/.env`. Nothing is ever overwritten — only unset names are
filled. `-C DIR` is applied first, so the walk starts at `DIR`.

Format: `KEY=value` per line, optionally after `export` and spaces or
tabs. A line starting with `#` is a comment, and an unquoted value
ends at a `#` that follows whitespace. A value in single quotes is taken as
written. A value in double quotes uses JSON escapes: `\"`, `\\`, `\/`, `\b`,
`\f`, `\n`, `\r`, `\t` and `\u` with four hex digits (a surrogate pair is one
character); any other backslash is kept as written. A quoted value ends at the
first closing quote followed by nothing or a comment; without one, the value
is read as unquoted text. A line whose double-quoted value would hold NUL
or a lone surrogate, which no environment variable can, is skipped.

Provider credentials are a separate matter: a model with no saved login, no
`PROVIDER` and no `BASE_URL` is refused, whatever SDK keys the environment holds
(`js/model_client.py`). A `.env` sets env vars, so it feeds the same settings
env vars do — including `JS_API_KEY` — but it does not bypass the login gate.
The programs js starts get them too, but for a `JS_API_KEY` whose server the
shell overrides: `JS_BASE_URL=... js` where the `.env` has another one.

## CLI Overrides

Common flags:

```bash
js -m "model/id"
js --agent slim
js --session existing-session
js --no-save
js --debug
js --debug-file /tmp/js-debug.log
js --reasoning off
js --max-out 64000
js --extra SUBAGENT_DEPTH_MAX=3
js --im-a-pussy
js -i                  # --no-shell-history
```

`--extra KEY=VALUE` sets one registered setting for one run and wins over env and
all config files. It may be repeated. KEY is a registered setting name (any case)
or a child of a map setting such as `EXTRA_PARAMS.organization`; any other key is
refused with `Unknown setting`. Registered settings use the same registry
coercion as `set` and env vars, including JSON validation for structured
settings; values store verbatim, with no magic clear/default token (clearing a
setting back to its default is `set -NAME`). Map children use generic
int -> float -> `true`/`false`/`null` -> string coercion. The key splits on the
first `=` only, so values may contain `=`.

In the REPL, `set [key [val]]` uses the same registry: `set` lists settings,
`set key` shows one value, `set key value` changes the live setting, and
`set -key` puts it back to the value the session started with. Under
`PARANOID_MODE` `on`, secret values such as `API_KEY` render as
`<set>` once set; under the default `off` they print in full.

`set` also accepts a setting's short name: `model` (`MODEL`), `provider`
(`PROVIDER`), `baseurl` (`BASE_URL`), and `apikey`
(`API_KEY`).

A `jsrc` file is a file of commands; a leading `/` is optional. While config
loads, the settings layer, after the layer's `settings.json`, (`setcmd.apply_config_line`) applies `set` lines and
short-name lines such as `model X`, so they sit under env and `--extra` in
precedence and apply in `-p` runs too. It follows `load` lines and applies the
same lines from the loaded files. When the REPL starts it runs every other
line (`on`, `alias`, `load`, any command in the table) through the command
table, in file order; errors name the file and line and do not stop startup.
A `-p` run registers only the `on` lines, and only those whose command stands
alone (`docs/user-guide.md`); it reports every other `on` line on stderr.
A relative `load` path in a `jsrc` resolves against that file's directory.
`/load <file>` runs every line of a file through the same table. Registered
event handlers run through it too when an event is emitted. Handler failures
are recorded on the event emission and in debug telemetry rather than raised
through the model loop; recursive event dispatch from inside a handler is
skipped.

js never rewrites a `jsrc` it loads at start. A line that still uses an old setting
name (`model.id`, `limits.max_read_lines`) is an unknown setting at load,
the same as `set model.id x` typed in the REPL or given with `--extra`.

`--im-a-pussy` opts OUT of the code-running inline prompt directives for the
run; they are on by default and compile and run arbitrary code from prompt
files -- see [inline-directives.md](inline-directives.md).

`-i` / `--no-shell-history` keeps your recent shell commands out of the system prompt
for the run: it sets `ENVCTX_HIST=0`, and envctx then prints no
`recent_shell` block. Export `ENVCTX_HIST=0` to make it permanent.

`--reasoning off` is an explicit override. It disables reasoning even when
`JS_EFFORT` is set.

`-m` / `--model` overrides the effective configured/env model for the selected
run or session.

`--max-out` overrides the configured max output tokens for that run. If max
output is unset, the runtime asks models.dev for the active model limit and
otherwise leaves the provider cap alone.
`--refresh-model-catalog` forces an immediate refresh of js's local models.dev
mirror, writes the refreshed timestamp under `~/.js/var/cache/`, and exits unless you
also requested another action such as `--prompt`.

## Agent Directories

Everything js keeps outside a project lives in `~/.js/`; `js/paths.py` is the
one module that names these locations. Project-local `.js/` files stay with the
project.

```text
~/.js/
  settings.json          # the user layer's settings; only /save writes it, in place
  jsrc                   # commands js runs as it starts: on, alias, exec, ...
  JS.md                  # always-on operator context, whatever dir js runs in
  JS.local.md
  tools.yaml
  bin/                   # global tools flat at the top (*.py)
    .shelves/<path hash>/ # project-local saves when there is no .js/bin
    .seeded             # shipped examples already copied here once
  etc/
    agents/<agent_id>/   # global agent prompts
    commands/            # markdown commands, /NAME
    auth/
      logins.toml
      .env
    themes/
    web/                 # themes of `js web`
    keybindings          # key bindings (KEYBINDS_FILE), read at REPL start
    custom/              # the add-in layer the shipped agents include
    help/ fset ...       # a file here replaces the stock one of the same relative path
  lib/
    skills/
  var/
    sessions/
      history.jsonl      # every prompt sent at a REPL prompt (HISTORY_FILE)
      <project>/         # the project root, / and _ as - (~/js -> -home-me-js)
        <chat>/          # one chat: repl-2026-11-28-15-35, or the name it was given
          session.jsonl  # the record, append-only
          session.txt    # its readable transcript
          reads.json     # what the files the model read held
          images/        # images the chat sent: hard links of var/cache/images
          tool-results/  # results too large to inline, pictures kernel cells showed
          probes/browser/ probes/terminal/   # browser_probe runs, terminal_snapshot images
          agents/<name>-NN/   # each subagent run the chat started, the same shape
        swarm-<time>/    # a swarm run: one chat directory per member
          <member>/
    log/                 # logs that belong to no chat
      kill.log           # every process tree js killed (KILL_LOG_FILE)
      schedule/<name>.log  # a scheduled job's output
    cache/               # what js can rebuild exactly or needs only while it runs
      modelsdotdev/
      models-cache.json  # the model lists the logins' servers reported
      sessions.sqlite    # the picker's catalog and search index
      images/<sha256>    # one copy of each image a chat sent
      agents/<agent>/run.lock      # --lock
      jail/              # the jail's private directories
    lib/                 # state that belongs to no chat
      notes/             # :n and :w
      probes/            # what the probe tools wrote in a run that saves no chat
    archive/             # what js rotate compressed, mirroring var/
  tmp/                   # js scratch; entries a day old are removed at start
  home/
    <agent>/<chat>/      # the workspace a chat's agent is given ($JS_WORK); -2 when taken
  agents -> etc/agents   # links, so ~/.js/agents/<name> keeps working
  skills -> lib/skills
```

A project's `.js/` is a layer with the same names for what it has:
`settings.json`, `settings.local.json`, `jsrc`, `jsrc.local`, `JS.md`, `tools.yaml`, `etc/agents/`, `etc/commands/`,
`lib/skills/`, `bin/`, and the two links. It holds no `var/`, `tmp/` or
`home/`: a project's chats are filed in the home's `var/sessions/<project>/`.
A project `.js/` still in the shape before `etc/` and `lib/` (a real
`agents/`, `skills/`, `commands/` or `toolbox/` directory at its top) gets one
line on stderr at each start saying so, and js does not read those directories.

Running js from the home directory makes `~/.js` the project `.js/` too; its
`settings.json` and `jsrc` then load once, as the global layer.

Every start makes the skeleton: `bin/`, `etc/agents/`, `lib/skills/`,
`var/sessions/`, `var/log/`, `var/cache/`, `var/lib/`, `tmp/`, `home/` and the
two links when their names are free (`paths.layout_dirs`, which is also what
`js init` lays). Every other directory is made by the code that first writes
into it; a missing one reads as empty. A start moves, renames and rewrites
nothing else in a home. A home in the layout before `etc/` and `var/`
(top-level `sessions/`, `auth/`, `cache/`, `state/`, `work/` and the rest, or
real `agents/` and `skills/` directories) is neither laid out nor read: js
names those directories and stops; only `js init -b` and `-a`, which start a
new home, run in it. A home has the current layout once `var/` holds a record
(a file outside `var/cache/`; `home.current_layout`).
In a home of the current layout an old-layout directory that comes back
(other programs still write to `~/.js/work` and `~/.js/logs`) does not stop
js: one that holds no file is removed at start, by `rmdir` alone, and the
ones that hold files are named in one warning and left as they are
(`home.settle_strays`).

A chat's whole footprint is its directory. The exceptions are the files
that belong to no single chat: the shared image
copies and the search index under `var/cache/`, the prompt history, and the
chat's workspace under `home/`, which the chat records in its `workspace`
file (the path under the home) so a resume gets the same one.

There are no lock files. A lock is the kernel's `flock` on what it guards
(`js.oslock`): a chat's directory, held shared by each process in the chat
and alone by a subagent or swarm worker and by `js rotate` (a chat is live
while its directory is held); and its `session.jsonl`, held alone by a
reader or writer of the history.
Deleting `var/cache/` at any time loses only what js rebuilds.

The per-agent `var/cache/agents/<agent>/` directory is created when something
is written there. The agent id is validated (`^[A-Za-z0-9_-]+$`) *before* any
directory is created, so a bad id never leaves stray files.

### Agent prompts

Agent prompts are discovered from stock `defaults/etc/agents/`, global `~/.js/etc/agents/`,
and each project `.js/etc/agents/` in the chain. The nearest layer holding an agent's
directory supplies the whole agent; lower copies of it are not read.

Two layers are prepended to every main-agent and subagent system prompt,
blank-line separated:

- `JS.md` and `JS.local.md` (GLOBAL_INSTRUCTION_FILES) from `~/.js/` and from
  each project `.js/` in the chain. `~/.js/JS.md` loads whatever directory js
  runs in. These are deliberately NOT called `AGENTS.md`: that name is the
  per-repo convention a dozen other tools also read, so a global one would
  silently apply repo-shaped instructions everywhere.
- From each directory from the repository root down to the working directory
  (PROJECT_INSTRUCTION_FILES): `JS.md`, else `AGENTS.md`; then `JS.local.md`,
  else `AGENTS.local.md`. Nothing above the root is read. Outside a
  repository the chain starts at the farthest directory below `$HOME`
  holding a `.js/`, and with none no directory's files are read.

The assembled system prompt is run through inline-directive expansion
([inline-directives.md](inline-directives.md)) before it reaches the model.
Agent manifests are an `agent.yaml` beside the prompt files: `tools:`
entries (`NAME` or `NAME:modifier`), and optional `description:` (one line on
what job the agent suits, listed by `--list-agents` and the `task` tool),
`kind:`, `model:`, `secondary_model:`,
`models:`, `reasoning:`, `sampling:`, `max_tokens:` and `aliases:`. Tags used by `tools:` live in
`~/.js/tools.yaml`. See [tool-system.md](tool-system.md).

## Session Resolution

Chats are filed by the project js started in:
`~/.js/var/sessions/<project>/<chat>/`, where `<project>` is the project root (the
project chain's root: the nearest `.git`, lifted out of a submodule), else the
directory js started in, as an absolute path with `/` and `_` replaced by
`-`. A run in `~/js/js/toolkit` files its chats in
`~/.js/var/sessions/-home-me-js/`; each start record holds the directory the run
started in (`cwd`).

When the repository root is your home directory, sessions are filed by the
start directory or its isolation border.

`--session NAME` looks in the project's directory first, then in the start
directory's own, then in every project's; in each, a swarm run's members are
found by their own names too.

Prompt and pipe runs save by default. Without `--session`, a saved run claims
a new chat named `<kind>-YYYY-MM-DD-HH-MM` (local time) in the project's
directory, where the kind is `prompt` (`js -p`), `repl`, `pipe`, `task` (a
subagent run with no parent chat) or `swarm`; a second chat of that kind in
that minute is `-2`, then `-3`. js claims the name by creating the directory,
so two processes never get the same one. The run prints a resume command
after the answer. This
is the normal choice for an agent driver: use the same session for review and
correction rounds so the model does not have to re-read all prior context.

`--session NAME` resumes an existing chat or creates one in the current
project's directory when absent; NAME is the chat directory's name exactly as
given, or refused with the reason: a name that is empty, `.` or `..`, holds
`/`, a control character or bytes that are not UTF-8, starts or ends with
white space, is longer than 255 bytes, or is `session.jsonl`. An existing
name is looked up in the current project's directory first, then in every
project's, so a named chat resumes from any directory. A name that more than
one other place holds is refused with the paths. A generated name that names
nothing is a lookup that missed, not a new name. An existing chat is also
reached by its path under its project's directory, as a subagent run is:

```bash
js --session parser-fix -p "implement the first pass"
js --session parser-fix -p "apply the review corrections"
js --session repl-2026-11-28-15-35/agents/explore-01 -p "go on"
```

`--session` with no name, `js session search`, and `/session` in the REPL open the session picker
(below).

A resumed session continues on the model, provider and reasoning level of its
last stamp (see below) unless the run names them with `--model` or
`--reasoning`; `--model` beats the stamp. That holds when `--agent` gives the
chat to another agent too, unless nothing was said in it yet. When the stamped provider is neither
the configured one nor logged in, the session runs on the configured model
and js prints one line naming the stamped model and the one it continues on.
`--last` resumes the chat you typed in last, wherever it is filed, with the
agent it has now; with `--agent NAME` the last one that is NAME's now. What you
typed is a message in the REPL or in an ACP client, and the prompt of a `-p` run
you started yourself, as the foreground command of a shell: `-lp` follows one up.
A `-p` run of a script, a cron job, another program or a js tool does not count,
nor does the chat of a subagent or a swarm agent, or one with no message in it.

Three notes ride on the next user message as a `<js-reminder>`:

- **Agent switch.** When the newest assistant reply came from another agent than
  the one the chat is with now (after `/agent`, or a resume with `--agent`), the
  message names both and says the system prompt and tools are the current one's.
  It comes once, in an unsaved run too.
- **Model switch.** When the newest assistant reply in the session was stamped
  with a model or provider other than the one this turn runs on (after
  `/model`, or a resume with `--model`), the message says the model changed
  from the stamped one to the current one. The turn's reply carries the new
  stamp, so the note comes once. A stamp without a provider compares on the
  model id alone.
- **Cut-off turn.** When a resumed session's last turn ended without a finished
  reply, the first message of the resume says the last turn was cut off. A
  turn is cut off when the history ends on a user or tool message, or on an
  assistant message with tool calls or an `incomplete_reason` (an interrupted
  stream, a max-output stop). Trailing `<js-reminder>` and
  `<compaction-summary>` user messages that js wrote itself are passed over.

"Newest reply" means the newest one in the replayed history: a reply that a
rollback, a `session_reset` mark or compaction dropped does not count. In the REPL, a turn
that is dropped before the model made any progress puts its queued notes (the
cut-off note, `/cd`, `/jail add`, `/jail drop`) back, and the next message carries them.

Generated session ids can be resumed from the `*** Continue:` hint, which a
one-shot run prints on stderr. Driver
integrations that have a stable caller key can instead derive an opaque name
from agent + resolved working directory + caller key; repeated runs get the same
`derived-<sha256>` session while different agents, directories, or keys remain
isolated.

`--no-save` uses `os.devnull`. In headless prompt and pipe mode it prints
`*** -n: not saved, so this run cannot be resumed.` once on stderr after the run while
keeping stdout answer-only. It does not warn in the interactive REPL, where
`--no-save` reads a session named with `--session` and writes nothing. This is an
expensive throwaway choice because the next run cannot resume and must re-read
context.

A chat another live js holds (its directory is locked; see `js.oslock`)
opens read-only. The run loads its history as a resume does, runs its turns
and shows them as usual, and says once at the start which pid holds the
chat and that nothing from this run is saved to it. It works in a copy of the
chat in a directory of its own under `~/.js/tmp/` (`read-only-*/<chat>/`):
the record and the files that change in place are copied, the images
and spilled results are cloned (copy-on-write where the
filesystem can, a full copy elsewhere; never hard links, so nothing the run
does in its copy changes the held chat), and logs, kernels and subagent chats
stay behind. The run reads the held chat under shared locks only, so it never
keeps you from `js --session` on that chat. Its records, spilled tool results, logs and
subagents go there and are swept with the rest of `tmp/`. It prints no
Continue line and no resume command, and reports no session id under
`--json`. `--no-save` on a held chat reads it and writes nothing, as anywhere.

Beside a `-p` run only the REPL does that. Another `-p` run on the chat, and
`--compact` on one any js has open, say which pid holds it and exit 2 before a
model is called; of several that start at once, one gets the chat.

An absolute session path is accepted only when it names an existing chat
under `~/.js/var/sessions`, its directory or its `session.jsonl`. Relative
traversal is rejected after resolution.

A subagent run is filed inside the chat that started it, as
`<chat>/agents/<agent>-NN/`, one above the agent's highest number there, from 01; its start record
names its parent by the parent's path under `~/.js/var/sessions`
(`parent_session`), so the link survives the home moving. The children of an
unsaved run are not saved either.

A swarm run (`js.swarm_run`) is not inside any chat: it claims a directory of
kind `swarm` in the project's directory, names it in the bus's
`ROOT/.swarm-chat` so every runner of the bus takes the same one, and each
member's chat is a directory in it named by the spec's `session`, as given,
else by the member's name.

An ACP session (`js --acp`) is a chat named by the session id the client holds,
in the project's directory of its `cwd`. The id of a chat the client did not
start is that directory's name, a `/` and the chat's name. Beside its record sit `model` (the
model, effort and agent the client chose), `attachments/`, and `acp-deleted`
once the client deleted it, which only takes it off the client's list.

## The Session Picker

`js session search [WORD...]` (`/session [query]` in the REPL) or `js --session`
with no name lists every session across every directory and agent, in the order `SESSION_SORT` names (`last`,
the default: the one last written to first, so a resumed session moves to the
top). The time column shows what the list is ordered by: when the session was
last written to, or when it started under the `started` order; the header
names it and the title line names the order. `•` marks sessions started in
the current directory. A session started with `--session NAME` shows NAME in
the last column, and a branch shows `⎇` and the message it split at there.
Under the highlighted session two lines show the operator's last text (js
reminders left out) and the agent's last status line, the one that begins
with `SESSION_STATUS_MARK` (📌), else the last line of its last text; both are
taken when the session is written.

`js session` prints the same list without a screen: the newest first, and
with words the chats that match them, in the picker's query language and order
(`js session agent:reviewer week`). `--json` prints one array, each chat with
`agent`, `name`, `folder`, `path`, `mtime`, `size`, `user_turns`, `in_flight`,
`archived`, `cwd`, `caller_key`, `job_id`, `model`, `mode` and `title`; with no
words it holds every chat, subagent runs and those the picker hides included.
`js session show NAME` prints one chat and where its files are, and
`js session rename NAME TITLE` gives it a title, as `/name` does for the open
one.

The picker is the `js-sessions` binary, built from `rust/` by `just install`
(`rust/sessions/README.md` is how js and it talk). A checkout where it is not
built says so and names the command.

| key | does |
|---|---|
| Enter | resume the session in its own directory, with its own agent, on its last-stamped model |
| `s` | cycle the order: last written to, newest start, name (or title) A to Z, most turns; with words in the query the first `s` leaves best-match order |
| `v` | cycle the views: flat, grouped by directory, grouped by agent |
| `/` | type a search query; Enter keeps it, Esc clears it |
| `b` | the message list: Enter branches at the highlighted message, `r` resumes at the end, Esc goes back |
| `i` | the file path, title, command, model stamps and branch parent |
| `a` | also show the hidden kinds (below), marked in the last column |
| Esc | clear the query, or close |
| Ctrl-C, Ctrl-D | pressed twice, close |

Hidden until `a`: **empty** sessions (nothing came back), **quick** ones (one
operator message, at most two tool calls, a final reply under 1,000
characters), **subagent** runs and **script**-started runs (`js --commit`). A
query naming the kind (`mode:quick`, `mode:subagent`, `mode:commit`) shows
them without `a`. In the message list a tool row is labelled with the text the
model wrote alongside the call, or else the call's first line.

In the REPL, choosing another session ends the REPL and js starts again in
that session. A session whose first start ran under `-C` resumes under `-C`
at its start directory. Choosing a branch point creates the branch in the
parent's folder first.

Search terms combine with AND:

| query | meaning |
|---|---|
| `niri motherboard` | BM25 over the conversation text; each word also matches as a prefix |
| `"exact phrase"` | a phrase |
| `>10`, `<2`, `>=10,<=20` | turn count |
| `today` `yesterday` `week` `2026` `2026-09` `2026-09-29` | the session was active in that span; `today:niri` = `today niri` |
| `agent:defaultagent`, `agent:*research*` | agent, glob |
| `dir:~/js` | started in exactly `~/js`; a relative path is taken from the current directory |
| `dir:~/js/*`, `dir:~/js/**` | one level under `~/js` / `~/js` or anywhere under it; `*` and `?` stay within one path component |
| `mode:-p`, `mode:quick` | how it was started, or its kind |
| `model:*qwen*` | any message stamped with a matching model |

Words list the best match first until `s`. They are ranked over what the
operator wrote, what the model wrote, the `/name` title, and each tool row's
label and call line; tool output is not searched. The line under the query
shows how it was read, and each of the first 300 hits shows the part of its
best-matching row around the match. The list follows each key at once; the
matching rows are read on threads of their own, in list order, and appear as
they come. The one-letter searches are run when the picker opens, so the
first letter typed lists at once too.

The list and the search read `~/.js/var/cache/sessions.sqlite`: each session's
summary, its message rows, and an FTS5 table of its text with prefix indexes.
A session's entry is brought up to date when a turn, `/name` or `/model` leaves
the file more than an eighth longer than the entry covers, and when the REPL
ends. For the picker (and before
`js session` lists), `js-sessions stale` names each file whose size or mtime
differs from its entry and each entry whose file is gone; js reads those files
and drops those entries, the files that only grew while the picker is on the
screen already. A missing, unreadable, or older-layout index is
built again from the sessions, which on a home of a few thousand sessions
takes about half a minute once and says so.

## The `session.txt` Transcript

Every write to a chat's `session.jsonl` brings the `session.txt` beside it up to date, except
the note that an old chat was opened again and the saves after each tool batch inside a turn: the
next message and the turn's end catch those up.

```text
agent: defaultagent   dir: /home/me/js   mode: repl
models: deepseek-v4-flash → xiaomi/mimo-v2.6-pro (#0031)
started: 2026-09-29 08:02   last: 2026-09-29 11:40   turns: 41
branched-from: -

#0001 08:02 you  APE
#0015 08:31 tool:shell  look at the spill file  $ wc -lc result.txt  → exit 0, 91984B
#0016 08:32 ape  the file has no real newlines, it's escaped JSON
```

Four header lines and a blank line (`head -5 */session.txt` summarises a project), then
one line per message, numbered by its place among the message records of the
`.jsonl`; a multi-line message continues on indented lines. An assistant
message that calls tools is not a line of its own: its text labels each call,
and each tool result is a line with the tool, that label, the first line of the
call and the result's exit code and size. Tool output is only in the `.jsonl`,
at the same message number. A message a rollback took back out of the
conversation is not shown; compaction removes nothing from the `.txt`. js knows a
`.txt` it wrote by the file's time (its nanoseconds are a checksum), and one that was
changed since is written anew.

## JSONL Record Shape

The memory file is append-only JSONL. Records have:

```json
{"id":"3f9a0c12","parent":null,"kind":"message","ts":1781190000.0,"version":1,"message":{"role":"user","content":"..."}}
{"id":"b07e44d1","parent":"3f9a0c12","kind":"session_metadata","version":3,"ts":1781190000.5,"cwd":"/work/repo","caller_key":"review-42","job_id":"slice-01","agent":"defaultagent","model":"m","mode":"-p","command":["js","-p","..."]}
{"id":"c2d81e5a","parent":"3f9a0c12","kind":"message","ts":1781190002.0,"version":1,"message":{"role":"assistant","content":"..."},"stamp":{"model":"m","provider":"p","reasoning":"high"}}
{"id":"5e6f7a80","parent":"c2d81e5a","kind":"mark","ts":1781190003.0,"version":1,"marker":"session_reset"}
{"id":"91aa02bc","parent":"5e6f7a80","kind":"title","ts":1781190004.0,"title":"parser fix"}
{"id":"0d4e7b19","parent":"5e6f7a80","kind":"usage","version":1,"ts":1781190005.0,"call":{"model":"m","provider":"p","input_tokens":8120,"output_tokens":41,"cache_read_tokens":6000,"cache_write_tokens":0,"reasoning_tokens":0,"cost":0.0031},"totals":{"calls":3,"...":"...","by_model":{}}}
```

Every record starts with an `id`, eight hex digits unique within the file, and
a `parent`. Message and mark records form the conversation path: each one's
`parent` is the id of the message or mark before it in the file, `null` for the
first. A start or title record's `parent` is the message or mark it follows,
and no record names it as its parent. `usage` records are placed the same
way. Older sessions also hold `tags` records; they are skipped when read.
Replay reads the file in order and does not use ids.

A record's `ts` is when its message happened. The operator's message is written
when the turn starts, the rest after each batch of tool calls and when the turn ends, and
each of those records still carries its own time: an assistant message when
the model's response finished, a tool result when the tool finished.

Every start appends a `session_metadata` control record: working directory,
agent, model, caller key and job id, how it was started (`mode`: `repl`, `-p`,
`pipe`, `subagent`, `commit`) and the command line. A subagent run's record
names its `parent_session` file. A branch is a new file holding the parent's
records up to the message it split at, ids kept, except the `usage`
records, so its usage totals start at zero; its start record's
`branched_from` names the parent session file and the `id` of that message,
and the `.txt` shows the message's number. The start record is not
conversation context and the message loader ignores it. A record names a
path inside its own chat (a spilled tool result) as `$JS_CHAT/...`, read back
as the chat's directory, so a moved or branched chat still names its own
copy; a branch links the images and spilled results its copied records name
into its own directory before it writes them.

Every assistant message record carries a `stamp`: the model, provider and
reasoning level it was written under. `/model` appends a `model_switch` record
whose `stamp` is the model it switched to and whose `previous` is the one it
left, in the same shape. Resume uses whichever came last: an assistant stamp, a
`model_switch` stamp, or a start record's model (the `-m` of that start, else
the configured model).

An assistant message whose reasoning came signed (an Anthropic thinking
signature, an OpenAI Responses encrypted reasoning item) also carries `reasoning_parts`,
each part's text and provider metadata, `reasoning_layout`, the order of the
reply's parts, and `reasoning_from`, the provider and model that signed them. An
OpenAI Responses reply keeps the `phase` of its texts in `part_metadata`. Replay
sends the signed parts back only to that provider and model. A record after an edit to earlier history (tool-result
clearing, the kept tail of a compaction, a user message whose attachments are
left out) loses all of these; a compaction mark drops
them from its kept tail on load.

`/name <text>` appends a `title` record; `/name` alone prints the title. The
newest title is the session's `title` in `js session`. A title js wrote
(`AUTO_TITLE`, `/name auto`) carries `"auto": true`: a check
(`AUTO_TITLE_CHECK`) replaces only those.

`load_replay_messages()` ignores:

- malformed JSON lines
- unknown versions
- unknown kinds
- messages whose role is not `user`, `assistant`, `tool`, or `system`

The writer uses `fcntl` locks and `fsync`. The fsync follows on a thread of
its own, so a turn does not wait for the disk; one that failed is raised by
the file's next save. Bookkeeping records (usage, the prompt seen, the turn
mode, the tool list) and all but the last message of a save are written
without an fsync of their own: the next message's covers the whole file.

## Control Marks

`session_reset` clears the loaded message list at that point in the file.

`rollback_to:N` truncates the loaded message list to `N`. The REPL writes this
when a turn is aborted or a runtime exception happens after the user message was
already appended, and `/rewind` when it moves the chat back. `rollback_to:N:K`
first undoes the last `K` compactions: `N` then counts in the messages the first
of them summarized.

`compaction:{...}` marks rebuild loaded context as one `<compaction-summary>` user message plus a safe tail.

`agent:{...}` says the chat goes on with another agent (`/agent NAME`, or
`--agent OTHER` on a saved chat) and on which model. That agent's `system:` and
`prompt_seen:` marks follow in the same write. Loading drops the signed reasoning
of the messages before it.

`system:{...}` records the system prompt the session's agent started with: a REPL
chat's, a `-p` run's and a subagent's. The newest one counts, and every launch
of that session with that agent sends those bytes, so a resumed request shares
its prefix with the one that built the conversation; a subagent's place note and
ENV block are those of its first launch.

`tool_list:{...}` records the tool specs the chat's model calls send, as its
first call sent them. Every later call and launch sends those bytes; a tool
loaded or changed since reaches the model in a message (see the tool system).

`prompt_seen:<hash>` is appended at every launch (the REPL's after
`session_start`, `-p`'s and a subagent's). The
hash covers the agent prompt files before directive expansion, so output such
as a clock does not count as a change. When the hash differs from the previous
launch's mark, one `<js-reminder>` says the prompt files changed on disk and
the session keeps its original prompt: on the next user message in the REPL
and `-p`, in a message of its own by `js` in a subagent's chat. A
session with no earlier `prompt_seen:` mark gets no notice.

`turn_mode:<mode>` records the mode a turn ran in: `repl`, or `-p` for a
one-shot or piped run. It is appended when a turn's mode differs from the newest
mark's, so the newest mark is always the last turn's mode. When a turn changes
the mode, its user message carries one `<js-reminder>`: after `-p`, that the
conversation now continues in interactive chat and the human can answer; after
the REPL, that it now continues as a one-shot run and the human cannot answer.
A launch with no turn changes nothing. A session with no earlier `turn_mode:`
mark gets no reminder.

The message loader ignores `system:`, `prompt_seen:`, `tool_list:`, `turn_mode:` and every
other mark; they remain in JSONL as audit notes.

## Usage And Cost

Every model call a session makes is charged to it (`js/usage.py`): the turn's
own calls, the compaction summaries made for it, what the `generate` tool
made and its prompt writer's call, and the calls of the `task` workers it started, which are charged to
their own session and to every session above them. A call adds its input, output, cache-read, cache-write and
reasoning tokens. `input_tokens` counts every prompt token, cache reads and
writes included, for every provider, also one that reports them beside the
rest. Tokens nobody reported are `null`, in the record and in totals that have
none but those, and so is `cost` when no call has a price. A reply that was
cancelled or broke off once it had begun is a call too and adds to
`unpriced_calls`: Anthropic says the prompt's tokens as a reply begins, so
the call has those and their price, `output_tokens` is `null`, and it counts
in `partly_priced_calls` too; the others say nothing before the end.

A call's cost comes from the models.dev catalog js caches. Price lookups
check for updates and can start a background refresh when the catalog is
stale and `MODEL_CATALOG_AUTO_REFRESH` is on. The cost counts fresh input,
cache reads, cache writes and output each at
their own rate per million tokens, cache rates falling back to the input rate.
A cache write that is kept for an hour (Anthropic) costs 2 times the input
rate and one kept for 12 hours (OpenAI) 2.5 times. The whole request is
charged at the price tier its prompt, cached part included, is over
(`min_context`); xAI's higher price starts at the edge itself. Media costs
what its provider reports, and has no price when it reports none. The price is the
model's, not the route's, so on a subscription login js shows what the calls
would cost at the API price. Route prefixes are dropped (`cpa/exp/free/`), known
other spellings of a model count as it (`deepseek-flash-latest` and
`deepseek-v4.1-1214` are DeepSeek V4.1 Flash), and the maker's row prices it
first (claude: anthropic, deepseek: deepseek, glm: zai), then the route's own
row of that model (opencode-go's), then opencode's, then openrouter's, then
any seller's. The user's own hardware, the `local`
login and a local server provider (ollama, llama.cpp), costs $0. A model
with no price counts tokens only and adds to `unpriced_calls`, as does a call
whose provider sent no usage.

A call that went through opencode-go (an opencode-go login under any name, or
cpa's `opencode-go/` and `go/` routes) costs what opencode-go deducts at the
call's own UTC time, the `ts` of its `usage` record: opencode-go's models
endpoint (`https://opencode.ai/zen/go/v1/models`) gives some models
`multipliers`, rules like DeepSeek's x2 on weekdays 01:00-04:00 and
06:00-10:00 UTC, and every rule in force multiplies the call's cost. The model
is found there by its `id` or `canonical_id`. js caches that list in
`~/.js/var/cache/opencode-go/models.json` and refreshes it in the background
on the models.dev catalog's schedule, only when an opencode-go login exists or
a call went through opencode-go; offline the cached list is used. A rule
with a condition js does not know (only `utc_days.in`, `utc_hours`
`gte`/`gt`/`lt`/`lte`, `all` and `any`) does not apply. `js --list-models`
price filters use the base, off-peak price.

Each call appends a `usage` record holding the call and the session's totals
after it. The newest one is where a resumed session's totals start; `/new`
starts them again at zero. `/stats` prints the totals, the tokens by kind, and
each model's share. The status bar shows the session's cost; `+` after it
means some calls had no price, and a session with no priced call shows its
token count instead. `js -p "task" --json` carries the same figures in its final `usage`
object; `--json-stream` includes them in `end` ([Headless JSON](headless-json.md)).

A record of a call js timed also carries `seconds`, from request to the end
of its reply. Tokens per second are the output tokens, reasoning included,
over the time from the first piece of the reply to the last, so neither
reading the prompt nor waiting is in it. It is left out (null in the stats)
for a reply of a few tokens, one that came in a burst and one whose provider
reported no tokens. When the REPL ends (exit, ^D, /quit) it prints the run's
summary box after the screen closes, so it stays in the scrollback, and
`/stats` prints the same box mid-run, above the chat's totals (`js/session_summary.py`): the chat and
the command that resumes it; wall time, active time and the API and tool
shares of it; tool calls, ok, failed and the success rate, and the
subagents' apart; one row per model, subagent models tagged `subagents` and
the user's own hardware `local`, with its cost (`—` with no price), a bar of
that cost against the priciest row's, and requests, input, cache reads and
output; the total, how many rows have no price, and what the cache reads
saved in dollars against the input price. A run is the records from when
it started, so a resumed chat is summed from there; a subagent's calls are
the records of the chats under `agents/`. A plain `js -p --debug` ends with the same
figures on stderr (not `js --commit` or `js --bench`), one `-:-` line of totals and one per model; without --debug,
under `--json`, headless and ACP nothing is printed. Every glyph, word and
layout is an /fset format (`SUMMARY_*`, `RUN_*`) and every colour a
`COLOR_SUMMARY_*` role. A session that is not saved has no records to sum.

## New chat

`/new` leaves the chat exactly where it is, whole, and the REPL continues
in a new chat of the same kind in the same project directory (`repl` for a
named chat). Nothing is moved; the line it prints names both chats.

## Rewind

`/rewind [N]` moves the chat back to before the Nth-last message you wrote (the
last one by default), and `/rewind tool` to before the last turn's last tool
call, or all the calls of that step. It appends one `rollback_to:` mark: the
session file keeps every message, and what stays in the chat is sent as it was,
so the provider's cache of it still holds.

## Rotation

`js rotate [AGE]` moves old chats out of `var/sessions/`, and old logs that
belong to no chat out of `var/log/`, into `~/.js/var/archive/`, compressed, one
archive file per original. The archive mirrors `var/`: a file's archive
path is its path under `var/`, under `var/archive/`, with the compression
suffix added, so a chat's directory is archived as files under
`var/archive/sessions/<project>/<chat>/`.

```
~/.js/var/sessions/-home-me-proj/repl-2026-10-01-12-00/session.jsonl
  -> ~/.js/var/archive/sessions/-home-me-proj/repl-2026-10-01-12-00/session.jsonl.xz
~/.js/var/sessions/-home-me-proj/repl-2026-10-01-12-00/session.txt
  -> ~/.js/var/archive/sessions/-home-me-proj/repl-2026-10-01-12-00/session.txt.xz
~/.js/var/sessions/-home-me-proj/repl-2026-10-01-12-00/agents/explore-01/session.jsonl
  -> ~/.js/var/archive/sessions/-home-me-proj/repl-2026-10-01-12-00/agents/explore-01/session.jsonl.xz
```

AGE is `ROTATE_AGE` (default `30d`) when the command names none. `30d` and `>30d`
take files not modified in 30 days or more; `<7d` takes files modified
within the last 7 days. Units are `h`, `d` and `w`. Nothing modified within
`ROTATE_AGE_MIN` (default `1h`) is taken, whatever AGE says.
`ROTATE_FORMAT` is `xz` (default) or `gz`.

A rotation takes each chat in the project directories of `var/sessions/` (the
ones named `-...`, a swarm run's members each as a chat) whose newest session
file, its subagent runs' included, was last modified in AGE: every file of
the chat's directory but its `images/` (hard links of the shared copies,
compressed already) and files already compressed, holding the chat's
directory and its subagent runs' alone, and each of their records, from the
first file to the last: a chat any process is in is skipped, and one opened
while it rotates waits for it. Then it takes every file under `var/log/` whose
own modification time falls in AGE, except a file already compressed and
anything under `var/log/archive/` or `var/log/schedule/`. Scheduled logs stay
live for cron's append redirection. Rotation holds each selected log
exclusively while moving it. A chat with files left live after a partial
rotation is eligible for retry.
In a home that holds sessions of the layout before one directory per chat,
`js rotate` and `js cleanup` of the home's workspaces do nothing and say why
in one line.

Each file is compressed beside its archive name, checked to decompress to
exactly the original bytes, given the original's mode and times, fsynced and
renamed into place; then, if the original has not changed since, it is
removed. A stop at any point leaves the original, or the checked archive, or
both identical. Where both exist the live file wins and the archive stays
until the next rotation of that file replaces it; an archive that is not a
prefix of its live file is left alone and reported.

`--dry-run` lists every file it would take, the bytes now and an estimate of
the bytes after (each of the largest files compressed from its first 8 MiB),
and changes nothing. A real run prints one line: files, bytes before, bytes
after, how many it skipped.

A rotated session stays in the picker, in `--list-sessions --json` (with
`"archived": true`; `size` is then the archive's) and in search, and its
transcript reads from the archive. Resuming it (`--session`, `--last`, the
picker) puts every file of the chat back at its live path
first and says so in one line on stderr, as does anything that loads or
appends to the conversation; a rotated log is put back when it is next
written.

`js rotate --restore` puts back rotated files from the `sessions/` and
`log/` branches of the archive. `js rotate --restore SESSION` puts back
files from a single chat and its subagent runs. A damaged archive stays in
place and restore continues with the other files. `--dry-run` lists what it
would restore.
`js rotate --extra KEY=VALUE` sets `ROTATE_*` for one run, as `JS_ROTATE_AGE`
and the other env names do.

## Scheduling

Nothing is scheduled by default. `js schedule` sets up a job for the
current user when asked for one by name:

```
js schedule                      list what js has scheduled here and when each next runs
js schedule rotate [--at HH:MM]  run `js rotate` every day (default 05:00)
js schedule cleanup --allow-unattended-cleanup [--at HH:MM]
js schedule bump-deps [--at HH:MM]  run `js bump-deps` on the 1st of every month (default 03:00)
js schedule --remove JOB         remove it; removing what is not there is not an error
```

`js bump-deps` bumps js's own dependencies and lands them only when
`just lint` and the offline suite pass; a failure lands nothing and appends a
dated line to `BUMP_DEPS_THREADS_FILE`. It is in the
[user guide](user-guide.md). Scheduling it needs js to run from a git checkout
(`just install`).

The job goes to the first backend that works on the machine: a systemd user
manager (`systemctl --user`), then the user's crontab. A job already
scheduled stays on the backend that has it, and scheduling it again leaves
one job. With neither backend, `js schedule` prints the cron line to add by
hand and exits 1.

The job runs js by absolute path: the launcher `just install` writes to
`~/.local/bin/js`, else the `js` on PATH. Its PATH holds that launcher's
directory and the directory of `uv`, which the launcher starts; bump-deps,
which builds and tests js, also gets the PATH `js schedule bump-deps` was run
with, less any virtualenv's `bin`. A home other
than the default one (`--home DIR`, `JS_HOME`) is passed as `--home DIR`
and has a job of its own beside the default home's.

- systemd: `js-<job>.service` and `js-<job>.timer` in
  `~/.config/systemd/user/` (`$XDG_CONFIG_HOME/systemd/user/`), and
  `js-<job>-<hash>` for another home. The bump-deps timer fires on the 1st of the
  month, the others every day. The timer is `Persistent=true`, so a
  machine that was off runs the job when it comes back; the service runs at
  `Nice=10` with idle IO priority. Output goes to the journal:
  `journalctl --user -u js-rotate`. A `js-rotate` pair already in that
  directory is taken as the rotate job and replaced.
- cron: one line in the crontab, tagged at its end with
  `# js schedule <job> <home>`. `--remove` and the listing find only lines
  carrying that tag; every other line is kept byte for byte. A crontab that
  cannot be read is not written. Output goes to `<home>/var/log/schedule/<job>.log`.

What is installed comes from `defaults/etc/schedule/service`, `timer` and `cron`,
found through the setup layers, so `~/.js/etc/schedule/service` (and `timer`,
`cron`) replaces the stock file. They are `${NAME}` templates with `JOB`,
`COMMAND`, `PATH`, `AT`, `HOUR`, `MINUTE`, `DAY` (`*` every day, `1` for
bump-deps), `EVERY` (`every day`, `on the 1st of every month`) and `LOG`. A
home `timer` or `cron` without `${DAY}` runs bump-deps on the days it names. The unit names, the
service's first line naming the home and the cron tag are added by js, so an
edited template is still found and removed.

`js schedule cleanup` prints this first and refuses without
`--allow-unattended-cleanup`: js cleanup runs with nobody watching, and it
deletes and archives files in the directories it is pointed at. Most people
should run js cleanup by hand and read what it reports instead.

## Compaction

Compaction is append-only: the JSONL file is never rewritten. `/compact [focus]`
and `/compact up to here` append a compaction mark; `js --compact <session>` does
the same offline. On load, the mark rebuilds in-memory context as:

1. the unchanged system prompt,
2. one user message containing `<compaction-summary>...`,
3. a recent tail (`COMPACTION_KEEP_RECENT_TOKENS`, default `16384`, held to
`COMPACTION_KEEP_RECENT_SHARE` of the context window, default `0.125`, so 8k at 64k)
whose boundary backs up so an assistant `tool_calls` message is not separated from its
tool results.

In a worker window, `/compact` reconstructs the worker's saved history before
compacting. Only that window must be idle; the main chat is unaffected. The
summary model is the target chat's `COMPACTION_EXTERNAL_MODEL`; literal `same`
uses that chat's model. `/compact -m <model>` overrides it for that one manual
compaction. Optional focus text and `COMPACTION_HINT_COMMAND` stdout are supplied
as guidance.
Hook failures warn but do not block compaction.
