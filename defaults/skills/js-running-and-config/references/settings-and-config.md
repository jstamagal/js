# Settings, jsrc, presets, env, /set, /save, fset, instruction files, hooks

## The registry

Every setting is one `SettingSpec` row in `REGISTRY` (`js/settings.py`):
key, type (`str int float bool json map`), an older env name if any, how an
empty value shows, `secret`, jsrc verb aliases, and the `/set` group. Its
stock value is one line in `defaults/jsrc` (one line per registered setting;
a missing line, or a missing/broken `defaults/jsrc`, stops startup). Its help
is the entry in `defaults/help/set.txt` (`/help set NAME`).

A setting a turn reads is also a `TurnSetting` row in `js/turn_settings.py`:
the row makes it a `Config` field, and with `on_context` a `ToolContext`
field that subagents inherit.

### Naming rules (for adding a setting)

- UPPER_SNAKE, words spelled out (`CONTEXT_SIZE`, never `CTX`; `ENV`, `URL`,
  `API` are fine).
- A cap ends `_MAX`. A timeout that kills ends `_TIMEOUT` (seconds). A wait
  that returns a handle ends `_WAIT` (seconds). One file ends `_FILE`, a
  directory `_DIR` (so `/set *_FILE` lists the files).
- Setting `NAME` is env var `JS_NAME` (`settings.canonical_env_name`).
- COLOR, not COLOUR, in a name; the other spelling finds it anyway.
- A setting reachable only through an env var or a hardcoded default is not
  finished: add the registry row, the `defaults/jsrc` line and the help entry.
- js output says "setting" and "directory".

### Listing every setting

- REPL: `/set` (every setting, effective value, and `(live: SOURCE)` where a
  flag, `/model`, a login or agent sampling overrides the store), `/set GROUP`
  (e.g. `/set events`, `/set compaction`), `/set *_TIMEOUT`, `/set KEY`.
- Outside the REPL: `defaults/jsrc` is the full list with stock values;
  `defaults/help/set.txt` says what each does. The effective values for a
  directory, without a model:

```bash
cd /path/to/project && uv run --project ~/js python -c '
from js import config, settings
s = config.run_settings()
for spec in settings.REGISTRY:
    print(spec.key, settings.knob(s, spec.key))'
```

## Precedence, lowest to highest (verified)

```
defaults/jsrc
  < <home>/jsrc                                    (skipped: --no-global-config, or isolated)
  < for each project .js/ from the repo root down to the start dir
    (no repo: each .js/ from the start dir up to, not including, $HOME):
        .js/jsrc, then .js/jsrc.local              (skipped: --no-local-config)
  < presets: for each --preset NAME in order:
        <home>/jsrc.NAME, then each chain .js/jsrc.NAME root→start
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
agent.yaml max_tokens < jsrc < saved-login server defaults < login model defaults
  < agent.yaml (reasoning, sampling) < env < --extra / flags < resumed session stamp < typed /set
```

So a saved login's `model_defaults` (written by `/save server`) beat your
jsrc, and **on a resumed session the stamped model and effort beat env,
`--extra` and `-u`**: only `-m`, `-r` or a typed `/set` change them. Model
routing itself is the models skill's subject.

- `set -KEY` **in a jsrc file** puts KEY back to what the files before it
  left (`r/sub/.js/jsrc` with `set -SHELL_WAIT` gave 22, from `r/.js/jsrc`).
  In `defaults/jsrc` it means unset.
- `set -KEY` **typed in the REPL** puts KEY back to the value the session
  started with (all layers, env and `--extra` included).
- A bad env value is ignored with a notice
  (`*** JS_SHELL_WAIT: expected an integer. Ignored.`); the layers below
  stand. A bad `--extra` exits 2 (1 under `--json`/`--json-stream`, with the
  error in the stream). A bad jsrc line warns (banner) and the file
  goes on; inside a `load`ed file the first bad line stops that file.
- Isolation (`.isolate` / `--isolate`) drops the home layer: no home jsrc,
  no home presets, no home `JS.md`.

## jsrc syntax

A jsrc is a script of commands, one per line (`js/setting_layers.py`,
`js/jsrc_line.py`, `js/setcmd.py`):

```
# Comments are whole lines only. A trailing "# ..." is part of the value:
#   set BANNER hi # c        -> BANNER is "hi # c"
#   set SHELL_WAIT 200 # c   -> error: expected an integer
set SHELL_WAIT 200
set MODEL cpa/claude-opus-5-5
# short-name verbs: model, provider, baseurl, apikey
model cpa/claude-opus-5-5
# unset here = fall back to what the layers below set
set -CONTEXT_SIZE
set JAIL_BIND ["~/.gitconfig", "/srv/data:rw"]
# one key of a map setting
set EXTRA_PARAMS.organization acme
# a JSON string literal keeps edge spaces, empty values, line breaks
set TRANSCRIPT_ASSISTANT_LABEL "  padded  "
# $NAME of a setting or fset entry expands once; $$ is a literal $
set BANNER $MODEL
fset MARK_USER >
# also `source`; a relative path is taken from this file's directory
load ~/.js/jsrc.d/extra
on tool_call exec ~/bin/guard.sh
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
  `/set KEY VALUE` · `/set MAP.subkey VALUE` · `/set -KEY`. `/show [KEY]` is
  the same view. Tab completes keys and, for a setting with a known set of
  values, those values; `/set KEY`, `/show KEY`, `/fset NAME` and
  `/help set|fset NAME` list the choices, numbers their bounds, and a refused
  value names the nearest choices (`js/setting_choices.py`). Unknown key → `Unknown setting: KEY`. There is no
  `/unset`.
- COLOR and COLOUR are one word in a name (`js/spelling.py`): `/set`,
  `/fset`, jsrc and fset lines, themes, `set -NAME`, wildcards, the `JS_`
  environment form and `--extra` all find a name in either spelling, and js
  prints and saves the registered one (`COLOR_*`).
- A display setting (group `display`, what only the operator's terminal
  shows) is read as it is drawn (`settings.display_value`), so a `/set`
  reaches every running agent's window at once; any other setting a running
  subagent was started with stays as it was for that subagent's run.
- `/save` writes to `paths.save_config_file()`: the home `jsrc`, or the
  isolation border's `.js/jsrc` when isolated. Never a project jsrc otherwise.
  It writes **only what changed in this session after the startup replay**:
  changed settings, a changed model (as `provider/model`), changed fset
  entries, new `on`/`alias` lines; else `Nothing changed this session. Nothing saved.` It edits in place
  (flock, atomic temp file, no backup): rewrites the setting's last live
  line or uncomments its `#set KEY` line; a value back at stock gets its
  line commented out; a line after a `load` is appended at the end instead.
  `/save` is the only thing that writes the user jsrc (plus `js init`
  creating an empty one).
- `/save server` stores the session's model settings into the saved login's
  `model_defaults[model]` instead.
- `/load FILE` (alias `/source`) runs a file's lines through the command
  table; the first error stops it.

## Presets

`--preset NAME[,NAME…]` (repeatable, comma-split). Each NAME loads
`<home>/jsrc.NAME` then each chain `.js/jsrc.NAME` root→start; later presets
win; all sit above the jsrc files and below env. A name that matches no file
warns (`*** --preset zzz: no jsrc.zzz. Looked in …`). `js --verify` checks
every `jsrc.*`.

```bash
printf 'set EFFORT high\nset OUTPUT_TOKENS_MAX 64000\n' > ~/.js/jsrc.deep
js --preset deep -p "…"
```

## Env and `.env`

- `JS_<KEY>` for every setting, then the older name where one exists:
  `JS_REASONING` → EFFORT, `JS_CONTEXT_WINDOW` → CONTEXT_SIZE,
  `JS_MAX_OUTPUT_TOKENS` → OUTPUT_TOKENS_MAX; vendor keys also read
  `TYPESAFE_API_KEY`, `EXA_API_KEY`, `TAVILY_API_KEY`, `SERPER_API_KEY`,
  `CONTEXT7_API_KEY`. `JS_<KEY>` wins.
- `JS_BASE_URL` written in the `-u` form (`openai+http://model@host/v1`)
  sets MODEL, PROVIDER, BASE_URL and API_KEY together.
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
`set CONTEXT_SIZE_PER_MODEL {"cpa/qwen3-27b": 524288}`. For models nothing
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
`defaults/fset` whole — else `defaults/fset`. To change one entry put a
single `fset NAME value` line in `~/.js/jsrc` (or `/fset NAME value` then
`/save`); never copy `defaults/fset` into the home, which freezes every
entry. Themes: `<home>/etc/themes/NAME`, else `defaults/themes/NAME`.
Format codes: `$0..$9`, `$N-`, `$*`, `%Cnn`, `%{COLOR_NAME}`, `%{*COLOR_NAME}` (bold), `%C`, `%G`, `%%`, `$$`.

## Stock files and the home's `etc/`

A file at `<home>/etc/<rel>` replaces only `defaults/<rel>` (e.g.
`etc/themes/paper`, `etc/help/set.txt`, `etc/scaffold/…`,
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
with; changed files on disk give the model a prompt-changed notice.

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
`mcp_server_error`. A leading `^` is stored and shown but does nothing.

`exec` as a handler:
- runs `[HOOK_SHELL_PROGRAM or $SHELL or /bin/sh, "-c", CMD]` in its own
  process group, cwd = the run's working directory (DIR under `-C`), **on the host** (not in the
  `-C` jail), with js's environment plus `JS_EVENT=<event>`;
- stdin: one JSON object, the event payload plus `"event"` (e.g. `tool_call`
  gives `id`, `name`, `arguments` as JSON text);
- killed after `EXEC_TIMEOUT` (30 s; 0 = none); output capped at
  `EXEC_OUTPUT_MAX` per stream;
- exit 0: non-blank stdout reaches the model as a `<js-reminder>` on the
  next user message;
- under `tool_call`: exit 2 refuses the call (the model reads the first
  stderr line, else stdout, as `ERROR: …`); exit 3 rewrites the arguments
  (stdout must be a JSON object); a timeout refuses;
- any other non-zero exit, including 127 for a missing script: one
  `exec: CMD exited N` line, nothing queued, the tool call still runs.

Outside the REPL (`-p`, pipe, `--commit`, swarm agents) only `on` lines
whose command stands alone are registered: `exec`, `cost`, `name`, `flush`,
`refresh-model-catalog`; output goes to stderr and queued reminders are
dropped. Subagents answer only `tool_call` handlers.

The other hook: `COMPACTION_HINT_COMMAND` — its stdout guides the summarizer
before each compaction (`COMPACTION_HINT_SHELL_PROGRAM`,
`COMPACTION_HINT_TIMEOUT`; no stdin, no `JS_EVENT`).
