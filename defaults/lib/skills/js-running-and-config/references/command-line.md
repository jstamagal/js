# The js command line, complete

Generated from `js/command_line.py` (the parser) and the pre-parse steps in
`js/cli.py`, `js/home_cli.py` and `js/commands.py`. `js --help` is the short
guide; `js --help-full` prints this list with the parser's own wording.

## How a command line is read

1. `--home DIR` / `--home=DIR` is removed first, wherever it stands before
   `--` (`home_cli.configure_home`). A missing value, or one starting with
   `-`, exits 2 with `--home requires a directory`.
2. `--acp` anywhere before `--` (and the first word is not a command) serves
   ACP and refuses most other options (see headless-and-acp.md).
3. A first word in the commands table (`generate`, `init`, `rotate`,
   `cleanup`, `schedule`) runs that command with the rest of the line. Only
   `--home` may come before it: `js -q rotate` is not `rotate`.
4. A first word `login`/`--login`, `logout`/`--logout`, `models-edit`/
   `--models-edit` (no `--json`) goes to the login code before argparse.
5. Everything else goes through argparse with `allow_abbrev=False`.

### Rules that bite

- **Exact spelling, exact case.** Nothing lowercases option words: `-c`,
  `-P`, `--HELP` and `--list-Agents` all exit 2. No abbreviations:
  `--help-f` and `--verif` are refused. No two js options differ only by
  case (there is a `-C` and no `-c`); keep it that way when adding flags.
  Setting *keys* are case-insensitive (`--extra model=x` = `--extra MODEL=x`).
- **Short options never take a glued value.** `-sNAME`, `-C/dir`,
  `-p"text"`, `-mgpt` exit 2 (`refuse_glued_short_options`, which exists so
  `-spf FILE` cannot silently mean `--session pf`). Write `-s NAME`,
  `--session=NAME`, `-C DIR`. Clusters of value-less switches are fine:
  `-qn`, `-qnd`, `-di`. `-lp` is one real option (`--last -p`).
- **A value that starts with `-` needs `=`**: `--prompt=-x` or `-p=-x`.
  `-p -x` is read as an unknown option `-x`. Safest from a script: pass the
  prompt on stdin with `-p -`.
- **No positionals.** An unquoted `js -p fix the bug` exits 2 with
  `unrecognized arguments: the bug`. Quote prompts.
- `--` ends options; every later word is positional.
- Mutually exclusive pairs (exit 2): `-s`/`--session-key`, `--json`/
  `--json-stream`, `--tools`/`--no-tools`, `--pi`/`--pi-strict`,
  `--isolate`/`--no-isolate`, `--system-prompt-file`/`--system-prompt`/
  `--you-are`. Also refused together: `--debug` + `--debug-file`, `--last` +
  `-s`, `-lp` + `-p`, `--bare` + `--agent`, `-f` + `--compact`.

### Which flag beats which

Sampling and run flags (`-r`, `--max-out`,
`--template-kwargs`, `--temperature` …) are turned into `--extra` entries
appended **after** yours, so a flag beats an `--extra` of the same key.
`-u SPEC` becomes MODEL/PROVIDER/BASE_URL entries, and API_KEY when there is a key, **prepended**, so
an explicit `--extra` beats `-u`. Both beat env and every jsrc.

## Options by purpose

Short forms that exist: `-h -p -lp -f -a -m -u -C -d -s -n -q -r -i`.

### RUNNING
| Option | Meaning |
|---|---|
| `-h`, `--help` | Short usage guide. |
| `--help-full` | Every option, grouped as here. |
| `-a`, `--agent AGENT` | Agent by name; `/` separates nested directories (`-a meta/workflow-creator`). Default: the agent of the saved chat it opens, else setting `DEFAULT_AGENT` (stock `defaultagent`). |
| `-m`, `--model MODEL` | Model for this run, `provider/model` or a bare id. |
| `-u`, `--url SPEC` | Endpoint with no saved login: `[wire+]scheme://model[:key]@host/path`. Wire `openai+`, `responses+` or `anthropic+`; none means a path ending `/v1` is OpenAI chat-completions, anything else Anthropic. The text after the last `:` is the key only when it looks like a secret, so `qwen3:27b` and `x:free` stay model ids. No key: `JS_API_KEY`, else a dummy. No `@`: the model is `JS_MODEL`. E.g. `-u http://qwen3:27b@box:11434/v1`. |
| `-C DIR` | Work in DIR with every tool jailed there (bubblewrap). Every mode. See jail-and-home.md. |
| `--max-out N` | Output token cap per call. |
| `--cap TIME\|TOKENS` | Hard budget for the run, REPL or `-p`: time `90s`/`60m`/`2h`, tokens `100k`/`1.5M`/bare number; repeat to give both, the first to run out wins. Tokens: the run's model calls, subagents included, uncached input + cache writes + output (cache reads not counted). Meter: REPL status bar; `-p` one stderr line per model call; the agent reads `[left: …]` (`cap-left.md`) at the end of each step's last tool result, and once `cap-low.md` when it is nearly spent. At zero: stops as ^C does (turn and subagents cancelled, chat saved), one line names the cap, exit 124. Refused with `--loop`, `--bench`, `--commit`, `--compact`, `--verify`, `--acp`. `js/run_cap.py`. |
| `--leg TOKENS` | Largest prompt of any request of the run, subagents, compactions and titles included: `100k` or a bare number. The chat is compacted at nine tenths of it, and one step's results get half of it, the rest a file; a prompt that can still be over it is not sent (`js/prompt_limit.py`). |
| `--list-agents [FILTER]` | The agent catalog: each agent's kind, description and problems, grouped by namespace; FILTER takes kinds and health words (`subagent,healthy`). `--json` gives `{"agents": [...]}`. |

### PROMPT
| Option | Meaning |
|---|---|
| `-p`, `--prompt [TEXT]` | One headless run. No value or `-` reads stdin. With TEXT and a pipe, stdin is appended as `TEXT\n\nSTDIN`. |
| `-lp [TEXT]` | `--last -p TEXT`: one prompt in the chat you typed in last. |
| `-f`, `--file PATH` | Attach a file or image (repeatable). Without `-p` the files are the prompt. `-f -` attaches stdin bytes and needs `-p TEXT`. |

### WHAT THE MODEL GETS
| Option | Meaning |
|---|---|
| `--system-prompt-file PATH` | That file is the whole system prompt (directives expanded) with defaultagent's tools. No agent dir, `*-env.md`, instruction files. |
| `--system-prompt TEXT` | TEXT replaces the agent's `*-prompt.md`; the rest of the agent loads. |
| `--you-are [TEXT]` | Prompt is only `You are <model> running inside the js agent` + TEXT. **Zero tools**, no envctx, instruction files, skills, MCP; `--tools` adds tools. |
| `--append-system-prompt TEXT` | Appended to whatever prompt was chosen (repeatable). |
| `--no-env` | Skip `*-env.md` and envctx. |
| `--chat` | No tools, env, instruction files, skills, MCP. With `--agent`, its `*-prompt.md` is the persona. |
| `--tools LIST` | Replaces the agent's tools with LIST, in agent.yaml's grammar: `NAME` (eager), `NAME:lazy`, `NAME:ban`, globs, `tag:NAME`, separated by commas or spaces. Every MCP server's tools stay loadable through `tool_discovery` unless LIST bans them: `--tools jev` is jev plus MCP, `--tools "jev, mcp:ban"` and `--tools "*:ban, jev"` are jev alone, `ptyd:ban` drops one server. |
| `--no-tools` | Zero tools. |
| `--pi` / `--pi-strict` | Pi's read/bash/edit/write beside js tools / only those. |
| `--no-agents-md` | Skip `JS.md`/`AGENTS.md` instruction files. |
| `--no-skills`, `--no-mcp` | Skills off / MCP servers off (the run and its subagents). |
| `--bare` | Agent `slim` without envctx, skills, MCP. |
| `--im-a-pussy` | Inline code directives (`!{sh …}`, ```` ```!lang ```` fences) stay literal this run. Permanent: `set INLINE_CODE off`. |
| `-i`, `--no-shell-history` | envctx skips its recent shell commands block. |

### SAMPLING
`-r`, `--reasoning WORD` (sent as typed: `off|minimal|low|medium|high|xhigh|max`
or any word), `--template-kwargs K=V[,…]` (`chat_template_kwargs`, values read
as JSON), and one flag per sampling setting: `--temperature --top-p --top-k
--min-p --top-n-sigma --xtc-probability --xtc-threshold --dry-multiplier
--dry-base --dry-allowed-length --dry-penalty-last-n --dry-sequence-breakers
--repetition-penalty --presence-penalty` (each sets the setting of the same
name for this run).

### SESSIONS
| Option | Meaning |
|---|---|
| `-s`, `--session NAME` | Resume NAME (this project's sessions first, then all); not found → start a new chat named NAME. A name shaped like a generated one (`prompt-2026-11-29-11-42`) that matches nothing is an error instead. |
| `-s` (bare) | Session picker. Needs a terminal; a script gets exit 2. |
| `--session-key KEY` | Stable chat `derived-<sha256(agent, cwd, KEY)>`. |
| `-n`, `--no-save` | No chat is saved, so it cannot be resumed. stderr says `-n: not saved, so this run cannot be resumed.` |
| `--last` | The chat you typed in last; with `--agent NAME`, the last that is NAME's. A script's `-p` runs do not count. |
| `--list-sessions` | Requires `--json`. |

### CONFIG
| Option | Meaning |
|---|---|
| `--home DIR` | The whole js profile; beats `JS_HOME`, then `~/.js`. |
| `--extra KEY=VALUE` | One setting for this run (repeatable). Beats env and every config file. Unknown key → exit 2 (checked only when settings load). |
| `--preset NAME[,NAME…]` | Layer `settings.NAME.json` and `jsrc.NAME` files (home, then each chain `.js/`) above the config files, below env. Missing → warning. |
| `--no-local-config` | Ignore each project `.js/` layer's `settings.json`, `jsrc` and their `.local` files. |
| `--no-global-config` | Ignore the home's `settings.json`, `jsrc` and presets. |
| `--isolate` / `--no-isolate` | Border at the nearest project `.js/` / ignore every `.isolate`. |

### OUTPUT & DEBUG
| Option | Meaning |
|---|---|
| `--debug` | Every view whole: tool calls, requests and reasoning at 3. Prompt mode also streams the concise trace **and the answer** live to stdout. |
| `-d` | Ignored. |
| `--debug-file PATH` | Append the full byte-honest request trace to PATH: system prompt, tool schemas, messages, `FLIGHT` telemetry lines, the concise trace and the answer. stdout stays answer-only. js writes no request trace without it. |
| `-q`, `--quiet` | Drop the `Continue:` line only. |
| `--stats-json PATH`, `--stats-csv PATH` | Per-turn stats (ttft, tok/s, tokens). |
| `--json` | One final JSON object on stdout. |
| `--json-stream` | JSON Lines while it runs. |

### MODELS & LOGINS
`--login [PROVIDER]` (no provider: interactive menu, needs a TTY),
`--logout PROVIDER`, `--list-providers` (requires `--json`), `--list-logins`
(requires `--json`), `--list-models [TERM...]` (text or `--json`
`{"models": [...]}`; words keep lines containing all of them, `^` anchors,
`*` `?` glob), `--refresh-model-catalog`.

### MODES
| Option | Meaning |
|---|---|
| `--verify [AGENT]` | Read-only check of tools.yaml, every jsrc and preset, agents, skills. Exit 1 on errors; `--json` → `{ok, errors}`. |
| `--bench SELECTOR` | Run the `NN-benchmark.md` turns SELECTOR names (comma-separated `AGENT[:NN]` or `AGENT[:NN..MM]`, AGENT an id or a glob like `benchmarks/*`; repeatable, run in order), each on a clean slate and saved as its own chat in the run's `bench-…` directory. With `--session RUN`, finish that run: finished benchmarks are skipped, an interrupted one is continued. |
| `--loop [N\|NM\|NH]` | Repeat fresh invocations: count, minutes `45M`, hours `3H`, bare = until ^C. |
| `--lock` | Refuse to start while another `--lock` run of the same agent runs. |
| `--acp` | Agent Client Protocol over stdio. |
| `--commit [TARGET]` | Commit agent on TARGET (cwd by default); `git init` when missing. |
| `--compact SESSION` | Offline, append-only compaction; `-p` is the focus, `-m` the model. |

**Auto-bench trap:** a plain run (even with `-p`) of an agent that has
`NN-benchmark.md` files runs its benchmarks, unless `--system-prompt*`,
`--you-are` or `--chat` replaces its prompt.

## The `js <command>` table (`js/commands.py`)

Each has its own parser and `--help`. Modules are imported only when run.

| Command | Purpose | Shape |
|---|---|---|
| `js generate` | Images, video, speech, STT, music, SFX on a saved login, `-u` endpoint or HF Space. No agent loop. | `js generate --t2i -p "a pelican" -o pelican.png`; op flags `--t2i --i2i --t2v --i2v --r2v --v2v --tts --stt --music --sfx --extend-video`; model from `-m` or `IMAGE_MODEL`/`VIDEO_MODEL`/`TTS_MODEL`/`STT_MODEL`/`MUSIC_MODEL`/`SFX_MODEL`; `--enhance` rewrites the prompt with a writer under `media/` first (the `generate` tool does the same for the model); `--dry-run` previews. |
| `js auth` | Logins: `login [NAME]` (flags: no screen; none: the login screen, needs a TTY), `logout NAME`, `list`, `models NAME`. | `js auth login deepseek --api-key-env VAR --test`; `js auth list --json`. |
| `js agents` | The agent catalog: each agent's kind, layer, description and problems, grouped by namespace; FILTER takes kinds and health words, `NS/` and globs. `show NAME` prints one: files, model, tools, problems, notes. `new NAME` makes `<home>/etc/agents/NAME/` with an empty `01-prompt.md`; `-t "*:ban, tool glob*, tool:lazy"` (agent.yaml's entries, commas or spaces, bare = `:eager`), `-m`, `-r`, `--max-tokens`, `--secondary-model`, `--kind`, `--description` set agent.yaml keys, `-p` the prompt, `-j JSON` all of it as one object. | `js agents subagent,healthy`; `js agents --json` gives `{"agents": [...]}`; `js agents show defaultagent [--json]`. |
| `js session` | The saved chats. Without words the ones the picker shows, and a last line that counts the kinds left out; `WORD...` searches every chat (the picker's query language: words, `today`, `'>10'`, `agent:NAME`, `dir:PATH`, `mode:MODE`), `show NAME`, `rename NAME TITLE`, `search [WORD...]` the picker (needs a TTY). | `js session week compaction`; `js session --json` is every chat. |
| `js web` | js in the browser (`js/web.py`, `js/web_page/`): every chat of every folder. Alone for this user on this machine; `--lan` for the home network, with no login. Runs until ^C on `WEB_PORT` (7457). | `js web [--lan]`. No run options: the settings, or `JS_*`, choose model and agent. |
| `js init` | In a project: `git init` if needed, then `.js/` skeleton (`settings.json`, `jsrc`, `etc/agents`, `etc/commands`, `lib/skills`, `bin`, links); `--full` adds README, MIT LICENSE, .gitignore. In the home: missing dirs, a `settings.json` and an empty `jsrc`; `-b` moves the home aside, `-a [DIR]` also tars and verifies it. | `js init agent NAME [-t -m -r -p …]` makes an agent in the home, the same as `js agents new NAME`. Never overwrites. `js --home X init` always means the home; for a project with a test home use `JS_HOME=X js init`. Refused in `$HOME` itself. |
| `js rotate` | Move sessions and logs older than AGE (`ROTATE_AGE`, stock `30d`) to `<home>/var/archive`, compressed; they stay listable and resume restores them. | `js rotate [--dry-run] [--restore [SESSION]] [AGE]`. Refuses an old-layout home. |
| `js cleanup` | Archive old work in the agent workspaces (`<home>/home/<agent>`, or `CLEANUP_DIRS`, or DIR args) on a clock; a jailed `util/cleanup` agent describes what moved. | `js cleanup [--dry-run] [--no-model] [-m M] [-r R] [DIR…]`. |
| `js schedule` | Run `rotate` or `cleanup` daily, or `bump-deps` on the 1st of every month, via systemd user timers, else crontab. Nothing is scheduled unless asked. | `js schedule [--at HH:MM] [--remove] [--allow-unattended-cleanup] [rotate\|cleanup\|bump-deps]`; no JOB lists. |
| `js bump-deps` | Bump js's own dependencies in a fresh worktree of the checkout's main (`js/bump_deps.py`): `uv lock --upgrade`, floors follow the lock, patch version up, `just lint` + `just test-all`; green lands on main, pushes and runs `just install`; a failure lands nothing and appends a line to `BUMP_DEPS_THREADS_FILE`. Runs no model. | `js bump-deps [--repo DIR] [--dry-run] [--extra K=V]`. One run at a time per checkout. |
| `js expand` | Print a prompt file, or an agent's whole prompt, expanded as a run would send it (`js/expand_cli.py`); runs no model. | `js expand [FILE…] [-a AGENT] [-m M] [-C DIR] [-s SESSION] [-p TEXT] [--mode repl\|prompt] [--messages] [--trace] [--json]`. |
| `js demo` | Print one of everything js draws, through the code a chat draws with, in the theme and settings in force (`js/demo.py`); `/demo` is the same in a REPL window. | `js demo [GROUP…] [-o FILE] [--width N] [--theme NAME] [--extra K=V]`; groups `conversation tools notices chrome colors`. |
| `js board` | The board log's latest entries, then what agents post. | `js board [WHICH] [-n N] [--no-follow]`. |
| `js say` | Send a message to a running js's main agent, or to the subagent TARGET names. | `js say [--room ROOM] [TARGET] TEXT`. In the REPL `/say TEXT` is the user's own message. |
| `js completions` | Print the script that completes `js` at Tab, made from js's own parsers (`js/shell_completion.py`); `just install` writes all three. | `js completions bash\|zsh\|fish`. |

A command is a word, never a flag: `js init`, not `js --init`.
