# Settings files, jsrc, presets, env, /set, /save, fset, instruction files, hooks

## The registry

Every setting is one `SettingSpec` row in `REGISTRY` (`js/settings.py`):
key, type (`str int float bool json map`), an older env name if any, how an
empty value shows, `secret`, and jsrc verb aliases. Its stock value, its
place (a tab and a section) and its help (`_NAME`, the comment above it) are
in `defaults/settings.json`; a setting missing there, or a missing/broken
file, stops startup. `/help set NAME` prints the help and the place.

A setting a turn reads is also a `TurnSetting` row in `js/turn_settings.py`:
the row makes it a `Config` field, and with `on_context` a `ToolContext`
field that subagents inherit.

### Naming rules (for adding a setting)

- UPPER_SNAKE, words spelled out (`CONTEXT_SIZE`, never `CTX`; `ENV`, `URL`,
  `API` are fine).
- A cap ends `_MAX`. A timeout that kills ends `_TIMEOUT` (seconds). A wait
  that returns a handle ends `_WAIT` (seconds). One file ends `_FILE`, a
  directory `_DIR` (so `/set *_FILE` lists the files).
- Setting `NAME` is env var `JS_NAME` (`settings.env_names_for`).
- COLOR, not COLOUR, in a name; the other spelling finds it anyway.
- A setting reachable only through an env var or a hardcoded default is not
  finished: add the registry row and its value and `_NAME` help in the
  right section of `defaults/settings.json`.
- js output says "setting" and "directory".

### Listing every setting

- REPL: `/set` (every setting, effective value, and `(live: SOURCE)` where a
  flag, `/model`, a login or agent sampling overrides the store), `/set TAB`
  (e.g. `/set compaction`, `/set jail`), `/set TAB.SECTION`
  (`/set jail.paths`; a section's name alone when no tab has it),
  `/set *_TIMEOUT`, `/set KEY`.
- Outside the REPL: `defaults/settings.json` is the full list with stock
  values and what each does. The effective values for a directory, without a
  model:

```bash
cd /path/to/project && uv run --project ~/js python -c '
from js import config, settings
s = config.run_settings()
for spec in settings.REGISTRY:
    print(spec.key, settings.knob(s, spec.key))'
```

## Precedence, lowest to highest (verified)

```
defaults/settings.json
  < <home>/settings.json, then <home>/jsrc         (skipped: --no-global-config, or isolated)
  < for each project .js/ from the repo root down to the start dir
    (no repo: each .js/ from the start dir up to, not including, $HOME):
        .js/settings.json, .js/jsrc, .js/settings.local.json, .js/jsrc.local
                                                   (skipped: --no-local-config)
  < presets: for each --preset NAME in order:
        <home>/settings.NAME.json, <home>/jsrc.NAME, then each chain .js/ root→start the same
  < env JS_NAME (then the older env name)
  < --extra KEY=VALUE
  < run flags (-r, --max-out, --template-kwargs, sampling flags)
```

Checked with SHELL_WAIT in a repo `r/` started in `r/sub/`: home 11 <
`r/.js/jsrc` 22 < `r/.js/jsrc.local` 33 < `r/sub/.js/jsrc` 44 < preset
`jsrc.fast` 55 < `JS_SHELL_WAIT=66` < `--extra SHELL_WAIT=77`.

**The per-turn model settings have more layers.** For `EFFORT`,
`CONTEXT_SIZE`, `OUTPUT_TOKENS_MAX`, `VISION`, `THINKING_BUDGET` and the
sampling settings, `js/login_defaults.py` merges, low → high:

```
agent.yaml max_tokens < config files < saved-login server defaults < login model defaults
  < agent.yaml (reasoning, sampling) < env < --extra / flags < resumed session stamp < typed /set
```

So a saved login's `model_defaults` (written by `/save server`) beat your
settings.json, and **on a resumed session the stamped model and effort beat env,
`--extra` and `-u`**: only `-m`, `-r` or a typed `/set` change them. Model
routing itself is the models skill's subject.

- `set -KEY` **in a jsrc file** puts KEY back to what the files before it
  left (`r/sub/.js/jsrc` with `set -SHELL_WAIT` gave 22, from `r/.js/jsrc`).
  A `null` in a settings.json clears the setting: nothing set.
- `set -KEY` **typed in the REPL** puts KEY back to the value the session
  started with (all layers, env and `--extra` included).
- A bad env value is ignored with a notice
  (`*** JS_SHELL_WAIT: expected an integer. Ignored.`); the layers below
  stand. A bad `--extra` exits 2 (under `--json-stream` with the error in the
  stream). A bad jsrc line warns (banner) and the file
  goes on; inside a `load`ed file the first bad line stops that file. A
  settings.json js cannot use (not JSON, a wrong type, an unknown name, a
  name twice) is left out whole with one line naming file:line and why.
- Isolation (`.isolate` / `--isolate`) drops the home layer: no home
  settings.json or jsrc, no home presets, no home `JS.md`.

## settings.json

One JSON object per layer (`js/settings_file.py`). Top-level keys are tabs
(`model agent subagents look repl tools shell jail mcp compaction requests
sessions logs system`), their keys sections, and the settings sit in the
sections; `_`-keys are comments (`_comment`, `_NAME`). Values are real
JSON of the setting's type; `null` clears. js reads a setting in any
section; `/save` writes it where the stock file has
it. `/fset` entries (`THEME`, `COLOR_*`, `PALETTE_nn`, a format name) go in
the `look` tab. The REPL polls its settings files each second
(`js/settings_watch.py`) and applies only what an edit changed, as a `/set`,
printing nothing; a broken edit is one line and nothing changes.

```json
{
  "subagents": {"limits": {"SUBAGENT_WORKERS_MAX": 16}},
  "jail": {"paths": {"JAIL_BIND": ["~/.gitconfig", "~/.cache/uv:rw"]}},
  "look": {"theme": {"THEME": "crush"}}
}
```

## jsrc syntax

A jsrc is the commands js runs as it starts, one per line
(`js/setting_layers.py`, `js/jsrc_line.py`, `js/setcmd.py`). `set`/`fset`
lines still work there, over the layer's settings.json, but belong in
settings.json. The syntax:

```
# Comments are whole lines only. A trailing "# ..." is part of the value:
#   set BANNER hi # c        -> BANNER is "hi # c"
#   set SHELL_WAIT 200 # c   -> error: expected an integer
set SHELL_WAIT 200
set MODEL cpa/claude-opus-5-6
# short-name verbs: model, provider, baseurl, apikey
model cpa/claude-opus-5-6
# unset here = fall back to what the layers below set
set -CONTEXT_SIZE
set JAIL_BIND ["~/.gitconfig", "/srv/data:rw"]
# one key of a map setting
set EXTRA_PARAMS.organization acme
# a JSON string literal keeps edge spaces, empty values, line breaks
set BANNER "  padded  "
# $NAME of a setting or fset entry expands once; $$ is a literal $
set BANNER $MODEL
fset MARK_USER >
# also `source`; a relative path is taken from this file's directory
load ~/.js/jsrc.d/extra
on tool_call exec ~/bin/guard.sh
# only an `on` handler goes over several lines, in a { } block
on turn_end "error*" {
    xecho -b that did not work
    exec notify-send js "turn failed"
}
alias gs exec git status
# a leading / is optional
/set SHELL_WAIT 60
```

- Verb lowercased, the key any case; the value is the rest of the line.
- `set`, `fset` and short-name lines are applied while config loads, so they
  hold in `-p`, pipes, ACP and swarm runs too. Every other line (`on`,
  `alias`, any command) is run by the REPL at startup; outside the REPL only
  hooks whose command stands alone are kept (see Hooks).
- Values: bool takes on/off-style words; ints and floats are range-checked;
  `json` and `map` values go through `json.loads`. There is no magic
  `default`/`none` value: clear with `set -KEY`.
- A theme named by `fset THEME x` that does not exist stops config load with
  the directories searched.
- `load` depth is capped at 16 and cycles are refused.

## /set, /save, /load (REPL)

- `/set` · `/set KEY` · `/set GROUP` · `/set GLOB` (any of `* ? [`) ·
  `/set KEY VALUE` · `/set MAP.subkey VALUE` · `/set -KEY`. Tab completes keys and, for a setting with a known set of
  values, those values; `/set KEY`, `/fset NAME` and
  `/help set|fset NAME` list the choices, numbers their bounds, and a refused
  value names the nearest choices (`js/setting_choices.py`). Unknown key → `Unknown setting: KEY`. There is no
  `/unset`.
- COLOR and COLOUR are one word in a name (`js/spelling.py`): `/set`,
  `/fset`, jsrc and fset lines, themes, `set -NAME`, wildcards, the `JS_`
  environment form and `--extra` all find a name in either spelling, and js
  prints and saves the registered one (`COLOR_*`).
- A display setting (tab `look`, what only the operator's terminal
  shows) is read as it is drawn (`settings.display_value`), so a `/set`
  reaches every running agent's window at once; any other setting a running
  subagent was started with stays as it was for that subagent's run.
- `/save` writes to `paths.save_settings_file()`: the home `settings.json`,
  or the isolation border's `.js/settings.json` when isolated; new
  `on`/`alias` lines go to that layer's jsrc. Never a project layer otherwise.
  It writes **only what changed in this session after the startup replay**:
  changed settings, a changed model (as `provider/model`), changed fset
  entries, new `on`/`alias` lines; else `Nothing changed this session. Nothing saved.` It edits in place
  (flock, atomic temp file): sets the key where it sits, or adds it to its
  stock tab and section with its help; a value back at stock leaves the
  file. A setting the jsrc or a file it `load`s sets back is named.
  `/save` is the only thing that writes the user's config (plus `js init`
  creating a settings.json and an empty jsrc).
- `/save server` stores the session's model settings into the saved login's
  `model_defaults[model]` instead.
- `/load FILE` runs a file's lines through the command
  table; the first error stops it.

## Presets

`--preset NAME[,NAME…]` (repeatable, comma-split). Each NAME loads
`<home>/settings.NAME.json` and `<home>/jsrc.NAME`, then each chain
`.js/`'s root→start; later presets win; all sit above the base config files
and below env. A name that matches no file warns. `js --verify` checks every
`settings*.json` and `jsrc.*`.

```bash
printf '{"model": {"model": {"EFFORT": "high", "OUTPUT_TOKENS_MAX": 64000}}}\n' > ~/.js/settings.deep.json
js --preset deep -p "…"
```

## Env and `.env`

- `JS_<KEY>` for every setting, then the older name where one exists:
  `JS_REASONING` → EFFORT, `JS_CONTEXT_WINDOW` → CONTEXT_SIZE,
  `JS_MAX_OUTPUT_TOKENS` → OUTPUT_TOKENS_MAX; vendor keys also read
  `TYPESAFE_API_KEY`, `SERPER_API_KEY`,
  `CONTEXT7_API_KEY`. `JS_<KEY>` wins.
- `JS_BASE_URL` written in the `-u` form (`openai+http://model@host/v1`)
  sets MODEL, PROVIDER and BASE_URL together, and API_KEY when it has a key.
- `API_KEY` goes along with any model named while no layer sets `PROVIDER` or
  `BASE_URL`. With one set it is for the server its own file names, else for
  the one the layers below name: a project that sets another one does not get
  the home's key.
- `.env` (`js/dotenv.py`): `./.env`, then each parent up to `/` (when
  `DOTENV_WALK_UP` is on), then `<home>/etc/auth/.env`. Fill-only: the real
  environment always wins and the nearest file wins among files. Under `-C`
  the walk starts at DIR. `export ` prefixes, quotes and JSON escapes are
  understood; `just install` writes missing tool keys to
  `<home>/etc/auth/.env` (mode 600).
- Not settings, but read by js: `JS_HOME`, `JS_SESSION`, `JS_MODE`
  (set by js), `JS_WORK` (set by js), `ENVCTX_HIST=0` (envctx skips shell
  history), `NO_COLOR`.

### The context window

`CONTEXT_SIZE` (env `JS_CONTEXT_SIZE`, older `JS_CONTEXT_WINDOW`) overrides
the active model's window and beats every other source. Per model:
`"CONTEXT_SIZE_PER_MODEL": {"cpa/qwen3-27b": 524288}`. For models nothing
knows: `CONTEXT_SIZE_UNKNOWN`. Compaction thresholds are fractions of it:
`COMPACTION_WARN_AT`, `COMPACTION_START_AT`, `COMPACTION_FORCE_AT`.

## fset: the look

Everything that looks like something (`js/fset.py`): one format per
`js/messages.py` entry (same name), `PALETTE_00`–`PALETTE_98`, `COLOR_<ROLE>`,
`THEME`, `HOST_COLOR`, `CODE_STYLE`, `MARK_USER` (`❯`), `MARK_AGENT`,
`MARK_GAP`, `TURN_RULE` (the line after each REPL turn: `tight`, `dotted`,
`spaced`, `none`). Layers: operator `fset` lines > theme (palette only) > the fset
defaults file > the message's own text. The defaults file is
`<home>/etc/fset` when it exists (even empty) — it **replaces**
`defaults/etc/fset` whole — else `defaults/etc/fset`. To change one entry put a
single `"NAME": "value"` in the `look` tab of `~/.js/settings.json` (or
`/fset NAME value` then `/save`); never copy `defaults/etc/fset` into the home, which freezes every
entry. Themes: `<home>/etc/themes/NAME`, else `defaults/etc/themes/NAME`;
those of the `js web` page: `etc/web/NAME` in the same two places.
Format codes: `$0..$9`, `$N-`, `$*`, `%Cnn`, `%{COLOR_NAME}`, `%{*COLOR_NAME}` (bold), `%C`, `%G`, `%%`, `$$`.

## Stock files and the home's `etc/`

A file at `<home>/etc/<rel>` replaces only `defaults/<rel>` (e.g.
`etc/themes/paper`, `etc/help/fset.txt`, `etc/scaffold/…`,
`etc/schedule/cron`); an empty file shadows too; listings union names.
Agents and skills shadow whole directories by name. A blind
`cp -a defaults/* ~/.js/etc/` freezes every copied file at today's version.

## Instruction files

Read at config build, lowest first, each file once and only if present
(`config.instruction_files_for`):

1. Home: `<home>/JS.md`, `<home>/JS.local.md` (`GLOBAL_INSTRUCTION_FILES`).
   Skipped when isolated. `~/.js/AGENTS.md` is **not** read.
2. For each directory D from the project root down to the start dir:
   - `D/.js/JS.md`, `D/.js/JS.local.md` (when `D/.js/` is a project layer);
   - `D/JS.md`, else `D/AGENTS.md`;
   - `D/JS.local.md`, else `D/AGENTS.local.md`
   (`PROJECT_INSTRUCTION_FILES` = `[["JS.md","AGENTS.md"],["JS.local.md","AGENTS.local.md"]]`).

They are joined and put **ahead of** the agent's prompt, then the whole
system prompt goes through directive expansion, so `!{sh …}` in an
instruction file runs (when `INLINE_CODE` is on). Nothing above the repo
root is read; outside a repository the chain starts at the farthest
directory below `$HOME` holding a `.js/`, and with none only the home files
are read. `CLAUDE.md` is
never read (add it to a `PROJECT_INSTRUCTION_FILES` entry to change that).
Off with `--no-agents-md`, and also under `--chat`, `--you-are`,
`--system-prompt-file`. A REPL session keeps the system prompt it started
with until `/agent NAME`; changed files on disk give the model a prompt-changed notice.

## Hooks

There are no per-event hook settings. Hooks are ircII-style `on` lines in
any jsrc or `/load` file, or typed as `/on`:

```
on tool_call exec ~/bin/guard.sh
on turn_end exec notify-send js "turn done"
on                                  # list
```

Events (case-insensitive, `-` = `_`): `input`, `prompt`, `stream`,
`tool_call`, `tool_result`, `response`, `turn_start`, `turn_end`, `error`,
`cancel`, `session_start`, `session_end`, `pre_compact`, `post_compact`,
`mcp_log`, `mcp_progress`, `mcp_resource_updated`, `mcp_catalog_collision`,
`mcp_server_error`. A leading `^` keeps back what js prints for the event
(`/help on`). `on EVENT "PATTERN" COMMAND` runs only when the event's text fits the
wildcard (`*`, `?`, in any case); when several fit, only the one with the most
other characters runs. `{ }` holds several commands, one a line or `;` between
them, `#` starts a comment line, `\;` `\{` `\}` are the plain characters.

`exec` as a handler:
- runs `[HOOK_SHELL_PROGRAM or $SHELL or /bin/sh, "-c", CMD]` in its own
  session, cwd = the run's working directory (DIR under `-C`), **on the host** (not in the
  `-C` jail), with js's environment plus `JS_EVENT=<event>`;
- stdin: one JSON object, the event payload plus `"event"` (e.g. `tool_call`
  gives `id`, `name`, `arguments` as JSON text);
- killed with all it started after `EXEC_TIMEOUT` (30 s; 0 = none), and when
  js or the window it was typed in ends; output capped at
  `EXEC_OUTPUT_MAX` per stream;
- exit 0: non-blank stdout reaches the model as a `<js-reminder>` on the
  next user message;
- under `tool_call`: exit 2 refuses the call (the model reads the first
  stderr line, else stdout, as `ERROR: …`); exit 3 rewrites the arguments
  (stdout must be a JSON object); a timeout refuses;
- any other non-zero exit, including 127 for a missing script: one
  `exec: CMD exited N` line, nothing queued, the tool call still runs.

Outside the REPL (`-p`, pipe, `js --commit`, swarm agents) only `on` lines
whose command stands alone are registered: `exec`, `name` and `stats`; output goes to stderr and queued reminders are
dropped. Subagents answer only `tool_call` handlers.

The other hook: `COMPACTION_HINT_COMMAND` — its stdout guides the summarizer
before each compaction (`COMPACTION_HINT_SHELL_PROGRAM`,
`COMPACTION_HINT_TIMEOUT`; no stdin, no `JS_EVENT`).
