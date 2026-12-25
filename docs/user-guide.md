# User Guide

`js` is a terminal agent. You give it a prompt, it sends a turn through the
Vercel AI Python SDK (`ai-python`), the model can call local tools, and the
runtime loops until the model returns a final answer or hits a stop condition.
## Install

On a bare box, or from the checkout:

```bash
curl -fsSL https://raw.githubusercontent.com/jstamagal/js/main/install.sh | sh
just install          # the same script, in a checkout
```

Flags: `--full` (the tools agents reach for too), `--update` (everything to its
latest release), `--no-sudo` (never the package manager), `--yes` (ask
nothing; keys from the environment are saved). After a piped install, pass
them as `sh -s -- --full`.

It gets git and a C compiler when they are missing, puts js's CLI tools in
`~/js/tools/bin` (the latest releases through eget, listed in
`defaults/etc/tools/`), puts `js` and `jswarm` on PATH in `~/.local/bin`,
downloads the Chromium build
`browser_probe` drives, and then asks for what is missing: each key js uses that is set neither in the
environment nor in `~/.js/etc/auth/.env` (`TYPESAFE_API_KEY`, `SERPER_API_KEY`, `CONTEXT7_API_KEY`; an answer is saved to
`~/.js/etc/auth/.env` at mode 600, Enter skips), and a login when no default
model is set or it has no provider to run on: the login screen adds one and offers
to set the default model. Without a terminal
it asks nothing and names what is missing.

Use `~/js` for development. The live `js` runs from a frozen release in
`~/.local/share/js/releases/<short-hash>/`. Commit your change and run
`just install` in the main checkout to make it live. New launches follow
`current`; running sessions keep their original release. Reinstalling the same
commit just switches back to it. `just uninstall` removes the launcher, the
`jswarm` symlink and the Tab completion.

The install includes the kernel, vision and browser packages. An agent has
kernel/toolbox when its agent.yaml lists them. Playwright does not publish
musllinux wheels, so a musl system goes without the `browser` extra, and a
Termux install carries the base packages only; all other js tools remain
available.
`python -m js` also runs the CLI.

### Tab completion

Tab completes `js` in bash, zsh and fish: the commands, every option, and what
an option takes.

| After | Tab offers |
|---|---|
| `-a`, `--verify` | agents: stock, the home's, the project's |
| `-m` | `provider/model`, from the logins' cached model lists |
| `-s`, `--compact` | this project's chats |
| `--login`, `js auth login` | saved logins and every provider js knows |
| `--logout`, `--models-edit`, `js auth logout`, `js auth models` | saved logins |
| `--preset`, `--extra`, `-r` | presets, `KEY=` of every setting, effort words |
| `-f` and any option that takes a file, `-C` and any that takes a directory | files, directories |

A `--home DIR` or `-C DIR` earlier on the line is followed. Text such as `-p`
completes nothing.

`just install` writes the scripts from js's own parsers each time, so a new
option completes after the next install:

- bash: `~/.local/share/bash-completion/completions/js` (needs the
  `bash-completion` package)
- zsh: `~/.local/share/zsh/site-functions/_js`, which `~/js/tools/env.sh` puts
  on `fpath`; your `~/.zshrc` has to run `compinit` (oh-my-zsh does)
- fish: `~/.config/fish/completions/js.fish`

`js completions bash|zsh|fish` prints one. Open a new shell to use it.

## Basic Configuration
Once you have a login, a short name is enough: `js -m opus`, `js -m sol`,
`js -m "glm flash"`. It runs the newest model of that name your logins have;
`js --list-models names` shows what each means now
([Short Names](models-and-providers.md#short-names)).

js ships no model. Set the role `default` on `js --login`'s Roles tab, with as
many fallbacks as you like; `JS_MODEL`, `MODEL` in `~/.js/settings.json` or
`--model` for one run name another role, a short name or a plain `provider/model`
([Model Roles](models-and-providers.md#model-roles)).

Settings live in `~/.js/settings.json`, one JSON object in tabs and sections,
the way a settings screen groups them: `model`, `agent`, `subagents`, `look`,
`repl`, `tools`, `shell`, `jail`, `mcp`, `compaction`, `requests`, `sessions`,
`system`. Values are real JSON; a key starting with `_` is a comment.
`defaults/settings.json` in js holds every setting at its stock value, with
what it does, in the same layout: copy what you want to change.

```json
{
  "_comment": "my settings",
  "model": {
    "model": {
      "MODEL": "cpa/claude-opus-5-6",
      "EFFORT": "high"
    }
  },
  "subagents": {
    "limits": {
      "_comment": "a big box",
      "SUBAGENT_WORKERS_MAX": 16
    }
  }
}
```

A project's `.js/settings.json` (and `.js/settings.local.json`, for you
alone) layers over it. The REPL picks up an edit of a settings file as you
save it, as if you had `/set` what changed; a file js cannot read is named in
one line and the settings stay as they were. `~/.js/jsrc` is for the commands
js runs as it starts: `on` handlers, `alias`, `exec`.

Picking a model for every run in a shell:

```bash
export JS_MODEL="cpa/claude-opus-5-6"
js -p "summarize this repo"
```

Local Ollama shortcut:

```bash
js auth login --provider ollama --base-url http://127.0.0.1:11434/v1 --all-models
export JS_MODEL="gemma4:e4b"
js -p "describe this image"
```

Generic OpenAI-compatible endpoint (proxy/custom server):

```bash
export JS_PROVIDER="openai"
export JS_BASE_URL="http://127.0.0.1:11434/v1"
export JS_API_KEY="ollama"
js -p "describe this image"
```

`-m` / `--model` overrides the effective configured/env model only for that
run.
Use another model for one run without editing config.

Use another prompt-directory agent:

```bash
js --agent slim -p "inspect the runtime and report risks"
```

## In the browser

```bash
js web
```

It prints an address, `http://localhost:7457/`, and runs until ^C. The page
has every chat of every folder, newest first, with a search box over them, and
`new` starts a chat in a folder you pick or type. The windows of a chat's
subagents, the files it changed, its questions, model, effort, cost and the
stop button are around the talk. A message sent while js works steers it. "Allow
everything" at a question ends the questions in that chat, until it is opened
anew. A chat that is open in a terminal says so: you can read along, and write
when that js is closed. Every tab and phone sees the same chats.

Alone, `js web` answers this machine and your user only. For the other
computers and phones of your home:

```bash
js web --lan
```

prints the address by name and by number. There is no login: anybody on that
network can run commands on this machine as you while it runs, so use it at
home and not on a network of others. Only private IPv4 addresses are answered
(`10.*`, `172.16.*` to `172.31.*`, `192.168.*`, `169.254.*`), and no other web
page can reach it. The traffic is not encrypted.

The port is `WEB_PORT`, 7457. When the machine sleeps, or the server starts
again, the page finds its chat by itself.

The page has four themes, `exit`, `dusk`, `fog` and `3am`, and js's terminal
themes. One of your own is a file `~/.js/etc/web/NAME` with the `fset` lines
you want to differ from `exit`: `COLOR_BACKGROUND #101418` and the other names
in `defaults/etc/web/exit`. It is there when the page is loaded again.

## Agent Client Protocol

`js --acp` speaks ACP v1 over stdin and stdout. T3 Code launches it on the
machine hosting the selected environment. In **Settings → Providers → Add
provider → Show more → Local ACP command**, enter the path from
`command -v js` as the executable, `--acp` as an argument, and `js` as the
display name. Open a thread in the project and select the js provider. The
model picker has the model a new chat would run on, marked `(default)`, and
every `provider/model` of the profile's saved model list; beside it are the
effort and the agent. Each shows what the next prompt runs with: what you
chose there, else what the chat ran on last, in a terminal too. Choices
survive a reconnect. An agent chosen after the first message takes over the
chat with its own prompt and tools; the chat keeps its model and effort unless
you choose others there.

Each argument gets its own row. For example, to use the stock `slim` agent,
enter `--acp`, `--agent` and `slim` in three rows. Add `--model` and your
`provider/model` as two more rows to pin the model for that provider instance.
Use an absolute path for a custom `--home`. Provider logins, API keys and project settings come from the
same sources as a terminal run.

T3 supplies the working directory and any session MCP servers. Each ACP
session has its own saved js conversation, so T3 can resume it after a
reconnect. A client can also list and open the project's saved chats, the ones
of the REPL too: in T3, **Settings → Providers → js → Native sessions**.
Deleting one there takes it off the client's list and keeps it in js. A prompt
to a chat that is open in a terminal is answered in a read-only copy: a line
says so, and nothing of it is saved to the chat.

The `/` menu has `/compact`, `/rewind`, `/stats`, `/name` and your command
files, the `$` menu your skills. `$NAME` anywhere in what you type loads that skill. Any other
REPL command answers that it works in the REPL.

Text, reasoning and tool activity stream into the thread: the diff of an edit,
the output of a command while it runs and the code it ended with, what each
subagent does, how full the context is and what it cost, a compaction and a
retried request.
When js requests permission for a tool, T3 applies the thread's permission
mode. A message sent while a turn runs steers it: T3 sends a cancel and then
the prompt. After a cancel js starts no model call and no tool, a subagent
neither. A tool that is running goes on, a subagent waits at its next step,
and the prompt joins the turn when the tool is done and lets the subagents go
on. A shell command or a kernel cell is not waited for: the prompt joins at once
and it runs on, until the turn ends; the model is told so and can wait for it
again. A command such as `/stats` leaves the wait alone and is answered after it.
With no prompt within `ACP_STEER_TIMEOUT` seconds (2) all of it is stopped.
When nothing is running the cancel ends the turn, what the model had said so
far stays in the conversation, and the prompt starts the next one.
Each turn runs in a fresh
worker in the session directory. Conversation history and workspace files
carry across prompts. In-memory shell, terminal and kernel handles last for
the turn that opened them. A process a command started with `&` goes on after
the turn, a stop and the end of js; stop it yourself. The ACP input supports
text, images and text resources.

In Zed, add js to `settings.json` and pick it in the agent panel's `+` menu:

```json
{
  "agent_servers": {
    "js": {"type": "custom", "command": "js", "args": ["--acp"], "env": {}}
  }
}
```

A message sent while js works waits in Zed's queue; **Send Now** steers. Skills
are in the `/` menu as `$NAME`. The row of a `task` call leads to the thread of
each subagent.

## Interactive REPL

```bash
js
```

The REPL loads the selected agent prompt from layered agent directories,
loads the selected session JSONL, and keeps an in-process message list for the
current terminal session.

Provider login:

```bash
js --login                 # providers, keys, model roles and settings on one screen
js --login deepseek        # the DeepSeek form; offers DEEPSEEK_API_KEY if set
js --login openrouter      # offers OPENROUTER_API_KEY if set
js --login ollama          # local Ollama defaults
js --login llama.cpp       # local llama.cpp defaults
js --login mimo            # Xiaomi MiMo API
js --login mimo-token-plan # Xiaomi MiMo Token Plan
js auth login deepseek --api-key-env DEEPSEEK_API_KEY --test   # no screen
js auth login --provider ollama --base-url http://127.0.0.1:11434/v1 --all-models
js auth login mybox --api openai-completions \
  --base-url http://box:8080/v1 --api-key-env BOX_KEY --non-interactive
js auth list               # saved logins
js --logout deepseek       # remove saved login and cached models
```

`js auth login` with flags logs in with no screen, the way an agent does;
`js auth login --help` lists every flag. `js --login`, `js --logout` and
`js --models-edit` are `js auth login`, `logout` and `models` under short names.

In `js --login`, open a saved provider and press `p` to set inference
parameters for the server. For one model, press `m` to open Models, select
that model and press `p`. Empty values use the server's parameters.

REPL commands:

```text
/help
/model                         open the model picker for the focused chat
/model <model>                 switch the focused chat's model
/model list [N]                list the provider's models (the first 50, or N)
/model refresh                 refresh the models.dev catalog now
/debug [on|off]                show everything, or the calm look again
/set [NAME [value] | -NAME]   list settings, show one, change one, or put one back
/fset [NAME [value]]          list how js looks: formats, palette, colours, theme
/demo [group]...              a window drawing one of everything js shows, in the theme in force
/save [server]                write your changes into ~/.js/settings.json (server: the saved login)
/load <file>                  run each line of a file as a command
/on [[^]event command]        list or register event hooks; /help on says what ^ keeps back
/alias [name [command]]       list, show or define a command alias
/exec <command>               run a shell command; its stdout goes with the next message
/set EFFORT high
/set COMPACTION_AUTO off
/on turn_start set COMPACTION_AUTO off
/agent prompt                  print the system prompt
/tools                         the model's tools now; /tools rules: each tool's state and the rule behind it
/tools session *:ban, shell    this chat's tools: agent.yaml entries applied in order, a later one winning
/session [query]               open the session picker
/skill                         open the skill picker: switch each skill on or off (SKILLS_DISABLED)
/stats                         this run's summary box, the chat's tokens and cost by model, the messages in context
/compact auto on|off           turn auto-compaction on or off
/cd [dir]                      print or change the session's working directory
/jail add <path>[:ro|:rw]      under -C, show a path in the jail (read-only, or :rw)
/jail drop <path>              under -C, stop showing a path added with /jail add
/new                           leave this chat as it is and continue in a new one
exit
quit
:q
```

The `/model` picker lists your saved logins, not every possible SDK provider.
`js --logout <provider>` removes that provider and its cached models from the
picker.

Every command is a row in one table, `COMMANDS` in `js/repl_commands.py`; `/help`
and Tab completion read it, so a new row there is a new command everywhere. The
leading `/` is required at the input line and optional in files of commands.

`/load <file>` runs each line of the file through that table, in order, so a
file may hold any command (`model`, `alias`, `on`, `set`, ...).
Paths resolve relative to the current project directory; nested `load
other.irc` lines resolve relative to the script that contains them. The first
error stops the file and names the file and line.

`on` stores typed event hooks. The events: `input`, `prompt`, `stream`,
`tool_call`, `tool_result`, `response`, `turn_start`, `turn_end`, `error`,
`cancel`, the `mcp_*` events, and:

- `session_start`: the REPL is up, after the jsrc replay and before the first
  prompt. The REPL fires it on every start, a resume included; `-p` fires it
  before its turns.
- `session_end`: the REPL is closing, after the last turn; `-p` fires it
  before the Continue line.
- `pre_compact`: a main-chat compaction is about to summarize the history
  (`/compact`, between turns, or mid-turn). Worker compaction does not run
  the main chat's hooks. A skip before summarization fires neither this nor
  `post_compact`.
- `post_compact`: the summary replaced the history.

Handler text runs through the same table when the event fires. Handler errors
are captured as event results and debug telemetry instead of aborting the
turn. Nested event dispatch is skipped while a handler is already running.

A quoted pattern before the command holds it back to the events whose text fits
it, and a `{ }` block runs several commands, in a jsrc over several lines:

```text
on turn_end "error*" xecho -b that did not work
on tool_result "shell*no space left*" {
    # one command a line; a `;` is only needed between two on one line
    xecho -b the disk is full
    say Stop here. I will make room first.
}
```

In a pattern `*` is any text and `?` one character, in any case. It is held
against the line you sent (`input`), the text (`stream`, `response`), the tool's
name and its arguments or result (`tool_call`, `tool_result`), the reason a turn
ended and its error (`turn_end`), the error (`error`), the model (`turn_start`,
`prompt`), the agent, model and directory (`session_start`, `session_end`), the
server and what it sent (`mcp_*`). When several patterns fit, only the handler
whose pattern has the most characters that are no wildcard runs, and of equals the
first in the alphabet, as in EPIC. A handler without a pattern runs every time.
The same pattern again replaces the handler it had.

In a block `\;`, `\{` and `\}` are the plain characters, a line that starts with
`#` is a comment, and a block may hold an `on` with a block of its own. A command
that fails is reported and the next one runs. One that changes the chat itself
(`rewind`, `compact`, `new`) waits until the turn the event came from has ended, and what
is said after it waits for that.

A handler that used `/say` does not run again until a turn has ended without an
error and nothing a handler said still waits, so one that says something about an
error cannot go round for ever: the second time the error shows.

`/echo TEXT` prints a line the model never sees. `/xecho` is `/echo` with ircII's
flags: `-b` puts js's banner before the text, `-w WINDOW` prints in that window
(number or name), `-v` in the one on screen, `-a` in all of them, `-e SECONDS`
takes the line away after that time, `--` ends the flags. Any other flag is text
(`xecho -> hi`). `/say TEXT` sends TEXT as your message: typed, from a handler, or
in a jsrc, which sends it once js is up.

`on ^EVENT command` runs the command and keeps back what js prints for that
event itself, as `^` does in ircII. `/on` lists the handler with its `^`, and
`/help on` prints this table:

| Handler | js no longer prints |
|---|---|
| `^input` | the echo of your line, and `Steered` when it joins a running turn |
| `^prompt` | the run line and connection lines `--debug` shows, the wait's count |
| `^stream`, `^response` | the reply |
| `^tool_call` | the row of the call, or the kernel's panel, its result with it |
| `^tool_result` | the result; the row of the call stays |
| `^turn_end` | the rule under the turn |
| `^error` | the lines that say what failed |
| `^cancel` | the line that says the turn was interrupted |
| `^session_start` | the opening lines of the REPL; notices and errors stay |
| `^session_end` | the summary box, the Resume line and the Continue line |
| `^pre_compact` | the lines that say a compaction starts |
| `^post_compact` | the lines that say what it did |

When a `^` handler fails (an unknown command, an `exec` that exits non-zero), its
error is printed, `*** on ^response exec false failed: …`, and what js prints for
that event shows as if the handler were not there. A reply kept back for
`^response` then comes whole, once it is complete.

`error` comes when a request fails for good, for any other failure that ends a
turn, and when the provider stops a reply itself, as a content filter does: `body`
then has all the provider sent. This one says something of your own and goes on:

```text
on ^error "*content*filter*" {
    xecho -b the provider refused that
    rewind 1
    say Stop here and tell me what you were about to do.
}
```

An error while js waits to try again is no `error` event yet, and its line shows.

`^` changes nothing for `turn_start` and the `mcp_*` events. A refused or
failed tool call always shows, and so does the reason a compaction
was skipped. `^` is about what is printed, not what is done: the line is still
sent, the tool still runs (exit 2 below refuses it), the history is still
compacted, and the answer of a `-p` run is still its output. The `--json` and
`--json-stream` records are the same with and without it. In a subagent's
window only `^tool_call` counts, as only `tool_call` handlers run there.

`exec CMD` runs `CMD` under `$SHELL -c` in the session's working directory and
queues its stdout, if any, as one `<js-reminder>` on the next user message.
Typed at the prompt it also shows the output, and is killed when js quits, its
terminal closes or the window it was typed in is killed. As a handler, `on EVENT exec
CMD`, the command reads the event on stdin as one JSON object (`{"event":
"tool_call", "id": ..., "name": ..., "arguments": ...}`), and `JS_EVENT`
names it:

```text
on session_start exec git status --short --branch
on post_compact exec cat .js/after-compact.md
on tool_call exec ~/bin/js-guard
```

A `tool_call` handler whose command exits 2 refuses the call: the call never
runs, and the model reads the first line of the command's stderr (else of its
stdout) as the call's result, `ERROR: ...`. Exit 0 lets it run. Exit 3
rewrites it: the command's stdout is the JSON object of arguments the call
runs with instead. The rewrite meets the same schema and argument bans as the
model's own arguments, and one that fails them, or is not a JSON object,
refuses the call. The model's history keeps the arguments it sent; only the
tool sees the rewrite. A later handler reads the call as the one before it
left it. Subagents'
tool calls and a kernel cell's `tools.<name>(...)` calls go through the same
`tool_call` handlers; a subagent's turn fires no other event. Any other status, or running past `EXEC_TIMEOUT`
seconds (30, 0 for no limit; it is killed with all it runs), prints one `exec:`
line and queues nothing. A handler's command holds up the event that ran it
until the shell exits, and typing goes on meanwhile. Ctrl-C ends the command with
the turn; for one that runs because the turn was stopped, press it again. A
handler of `session_start` or `error` loses its command alone: your waiting line
goes out, and js's own error line shows. What it starts in the background (`cmd &`) keeps
running, and its output is read for a moment after the shell exits and then
dropped. `EXEC_OUTPUT_MAX` caps what is kept of each stream. What a
handler queues during a turn reaches the model with the next user message.
`exec` commands are the operator's, not the model's: under `-C` they run on
the host, outside the jail, with js's own environment.

`-p`, a pipe and `--commit` run the `on` lines of the jsrc files (and the
files they `load`) too, on the same events in the same order: `session_start`,
`input`, the turn's events, `pre_compact`/`post_compact`, `session_end`. They
replay nothing else of the jsrc, so only a handler whose command stands alone
runs there: `echo`, `xecho`, `exec`, `name` and `stats`
(`stands_alone` on the command's row in `COMMANDS`). A handler whose command
needs the REPL (`set`, `model`, `fset`, `alias`, `cd`, an alias name, ...) is
reported once on stderr when it registers and never runs. A handler's output
and its errors go to stderr, so stdout keeps only the answer, or the
`--json`/`--json-stream` records. What `exec` would queue for the next user
message is dropped: the run has no next message. A swarm agent's turns run
these handlers too, as a `-p` run's do.

`/alias name command` defines `/name`. `$*` in the command is replaced by the
alias's arguments; a command without `$*` gets them appended. `/alias -name`
removes one. An alias cannot take the name of a built-in command.

A markdown file `~/.js/etc/commands/NAME.md` is the command `/NAME`, and a
project's `.js/etc/commands/NAME.md` shadows the global one. `/NAME args` sends
the file's text as the user message, with its placeholders filled from the
arguments (split like a shell line; quotes group words): `$1`, `$2` ... one
argument, empty when missing; `$@` or `$ARGUMENTS` all of them; `${N:-text}`
argument N or `text`; `${@:-text}` all of them or `text`; `${@:N}` and
`${@:N:L}` the arguments from the Nth on, or L of them. Text an argument
brings in is not substituted again. YAML frontmatter may give a
`description`, which `/help` shows; without one the first line is shown. Tab
completes the names. In the REPL a built-in command or an alias of the same
name wins. `js -p "/NAME args"` and `js -p "/skill NAME request"` send the same
message the REPL sends for that line; a prompt whose first word names neither
goes as it is.

```text
$ cat ~/.js/etc/commands/review.md
Review $1. Focus on ${2:-correctness}; list findings worst first.
> /review js/cli.py "error paths"
```

`/save` writes what you changed this session into `~/.js/settings.json`, in
place: each setting and `/fset` entry you changed gets your value where it
sits, or goes into its stock tab and section with its help above it, and one
you set back to stock leaves the file; `on` handlers and aliases you added are
appended to `~/.js/jsrc`. Nothing from the environment, a login or the
defaults goes in, and every other key and comment stays as it is. A jsrc that
still holds `set` lines has them moved into the settings file first, so none
sets your saved value back.

In a jsrc, or a file you `/load`, a value a line cannot hold as it is
(nothing, a line break, space at either end, a leading `"`) is written as a
JSON string literal, `"first\nsecond"`, and a setting or format given a JSON
string literal takes the string it spells, before any other reading of the
value. On the next start the REPL lays each settings file over the stock
values and runs each jsrc file a line at a time, in order, as
`/load` runs a file, its `set` lines (and a setting's short name, e.g. `model X`
is `set model X`) and its commands together, under env and `--extra`. A loaded
file stops at its first error, and so does every loaded file containing it; the
jsrc itself goes on past an error.

`/cd DIR` moves the session: js's working directory and the tools' move to
`DIR`, and the next user message carries one `<js-reminder>` saying the working
directory is now `DIR`. Under `-C`, `/cd` goes only to `DIR` or a bound path;
anywhere else is refused with a pointer to `/jail add`. `/jail add PATH` (under `-C`
only) shows `PATH` in the jail from the next tool call on, read-only, or
read-write as `PATH:rw`; the file tools accept it at once. A kernel or terminal
session already running sees it after a restart. `/jail drop PATH` takes back a path
added with `/jail add`; the `-C` root cannot be dropped, and neither can the path
the working directory is in. Each of the three tells the model once, and
writes a `workspace:` mark to the session: resuming the session puts the
working directory back, and under the same `-C` it puts the `/jail add` paths back.
`/cd` and `/jail drop` wait for a running turn to end.

`/new` leaves the chat as it is, whole, and continues in a new chat in the
same project; the old one resumes like any chat. A session that is not saved
(`js -n`) is only cleared.

`/rewind` takes the chat back to before your last message, `/rewind 3` to before
the third-last one, also where a compaction has summarized it since. The message
goes back in the input line, with its pastes and pictures, to edit and send
again. A line you sent into a running turn counts as a message; what js or a
subagent wrote does not. `/rewind tool` drops only the last turn's last tool call
(all of them when it made several at once) and what came after it. Files stay
as they are, a subagent that runs goes on without reporting to the rewound
chat, and in a subagent's window it is that chat that goes back. It is refused
while a turn runs. As a handler, `on error rewind 1`, it waits for the turn to
end and leaves the input line alone.

The agent's reasoning is hidden. **Ctrl-O** on the row of the tool calls or the
answer it led to shows it (see [Folds](#folds)), and `/debug` streams it as it
comes. Hiding it never removes it from session history or provider replay. What the
agent says before a tool call is never reasoning: Claude sends a longer remark as
a summary in a thinking block, and js shows it as the agent's words.

The line above the input is the status bar: `[HH:MM] provider/model context`
on the left, `agent/session cache N% cost` on the right, and while a turn runs a
spinner in the middle with the output-token count, the running tool and its
elapsed seconds, or `compacting`. The cost is the session's spend so far
(`/stats` breaks it down); with no priced call it is a token count. On a narrow
terminal it drops the cache figure first, then shortens the model name, then
drops the provider, the token count, the cost and the agent id; the clock,
spinner and session stay. A session started with `--session NAME` shows its
whole name, cut short with `…` when nothing else is left to drop. Its
colours are `/fset COLOR_STATUS_BACKGROUND #rrggbb` and `/fset COLOR_STATUS_TEXT #rrggbb`, drawn
in truecolor on every terminal, including the Linux console. With more than
one window open the bar shows the window on screen after the clock, `[2]`,
and `[Act: 3,5]` names the windows with output you have not seen.

`/fset STATUS_FORMAT` writes the bar yourself, in js's own %-codes, one per
piece of what the bar knows; what comes before `%=` sits at the left, what
follows `%=` in the middle and what follows `%|` at the right edge. The
default, `%c %n %r %x%=%b %d %o%|%v %a %w %u %h %$ %t`, is the bar described
above; `/fset -STATUS_FORMAT` goes back to it. A code with nothing to show
takes the spaces before it with it, `%Cnn`, `%C`, `%{NAME}` and `%{*NAME}`
colour what follows as in any format, and a code js does not know shows as
written. For example `/fset STATUS_FORMAT "%c %m %e%|%w %$"` gives
`[14:05] claude-opus-5-6 effort high      defaultagent/b61643c8 $1.20`.

| Code | Shows | Format it is drawn through |
|---|---|---|
| `%c` | the clock, `[HH:MM]`, in `COLOR_STATUS_ACCENT` | `STATUS_CLOCK` |
| `%n` | the window on screen, `[2]`, while more than one is open | `STATUS_WINDOW` |
| `%r` | the route, `provider/model` | `STATUS_ROUTE` |
| `%p` | the provider | none |
| `%m` | the model | none |
| `%x` | the context, `ctx 48,213` | `STATUS_CONTEXT` |
| `%b` | the spinner, while a turn runs | `STATUS_SPINNER` |
| `%d` | what the turn is doing: a tool and its seconds, `compacting`, a retry's wait | `STATUS_PHASE` |
| `%o` | the output count, `out 1,200`, while a turn runs | `STATUS_REPLY` |
| `%v` | the new-output-below mark | `STATUS_BELOW` |
| `%a` | windows with output not seen, `[Act: 3,5]` | `STATUS_ACTIVITY` |
| `%w` | `agent/session` | `STATUS_WHO` |
| `%g` | the agent | none |
| `%s` | the session | none |
| `%u` | the cache keepalive's next refresh, `warm 14:05` | `STATUS_KEEPALIVE` |
| `%h` | the prompt cache hit, `cache 87%` | `STATUS_CACHE` |
| `%$` | the session's cost | `STATUS_COST` |
| `%t` | what is left of `--cap` | `STATUS_CAP` |
| `%e` | the reasoning effort the next turn asks for, `effort high` | `STATUS_EFFORT` |
| `%k` | the editing mode, `emacs` or `vi` | `STATUS_EDITING` |
| `%=` | the centred group starts here | |
| `%\|` | the right-aligned group starts here | |
| `%%` | a `%` | |

The board panel, pinned at the top of the screen, has a row for each of the
main agent's subagents: its handle and the first line of its newest note, cut
to the width. A note is a post (`post`), a question (`ask`), an observer flag
(`observer`), or the line js posts when the subagent ends (`result: finished
after 4m12s: …`). The row goes once the subagent has ended and the main agent
has its result. The panel shows the `BOARD_LINES_MAX` subagents heard from last
(default 4, at most a quarter of the screen); `/set BOARD_LINES_MAX 0` hides
it. It reads the board's log, so the agent still gets every message. A question
of a subagent you started with a line of your own shows there too: answer it in
its window, or let the main agent send to it. Its colours are `/fset COLOR_BOARD_TEXT` (white) and `/fset COLOR_BOARD_BACKGROUND`
(teal); `/fset BOARD_PANEL_LINE` is the row's format.

Each turn ends with a line across the scrollback, drawn when the turn is done,
cancelled or failed, so turns read apart: `/fset TURN_RULE tight` (the
default) is a thin `─` line, `dotted` draws it with `┄`, `spaced` puts one
blank row above it and `none` draws nothing. It is as wide as the terminal was
when it was drawn, in `COLOR_TURN_RULE`, which is the host colour
(`HOST_COLOR`), else `COLOR_SEPARATOR`. `js -p`, `--json` and a pipe never
draw it.

### Windows

The original conversation starts in window 1. Each subagent a turn
launches from the REPL opens the next free window, hidden, nested subagents
included. Its launch line goes to the window of the agent that started it
and names the slot it opened (for example, `window 2`).
`WINDOW_MAX` windows may be open at once, including the original
conversation. The default is 100. With that many open, the window whose agent ended longest ago gives its
place to the new one, unless it is on screen or named; when every window
holds a running agent, the new subagent runs without one, as under `-p`: only
its launch and end lines show, and the first subagent of a task call to find
no window free says so. A subagent's window shows everything it streams: its
launch and end lines, its answer, reasoning, tool exchanges and kernel cells,
each at the same display levels as the original conversation. A launch or end line that arrives while a
reply streams in its window waits until the reply has ended. Output in a hidden window marks it on the
bar's `[Act: ...]` list until you show it; runs of numbers show as one,
`[Act: 2-9,12]`, and a long list is cut to its first runs and a count on a
narrow bar.

A window you never have to close: once its agent has finished, failed or
been cancelled, the window closes by itself as `WINDOW_CLOSE` says. `ended`,
the default, closes it at once when it is off screen, and when you leave it
if you were watching it. `seen` waits until its output has been on screen
as well. `never` leaves it until you clear it. A named window stays in every
mode. A closed window is still there to read: `/window closed` lists the
closed windows, newest first, with each agent's session file, and
`/window reopen N` opens one again with its output; a line typed there goes
on with its agent. `/agents` lists that run with a handle of its own, and it waits
for a slot like any other (`SUBAGENT_WORKERS_MAX`). Stop it before it started
(`/agents stop`, Ctrl-C) and the lines come back to your input, from another
window once you are back in that one. `/set EFFORT`
typed in the window holds for its conversation too, from the next turn on. As
many closed windows are kept as `WINDOW_MAX`.
`/window kill_finished` clears every ended window now, on screen or not.

`/window` is ircII's: a chain of ops run in order on the current window,
`/window new agent reviewer name rv`, `/window 3 kill`. An op is its
whole word, in any case. A bare number or name makes that window current. With no ops it shows the windows as the
tree of who started whom, with the original conversation at the root
and each agent under the conversation that started it. Each row has its window number, `*` the current one and
`+` one with unseen output, the agent by its run's path
(`defaultagent-02/do-01`), its state and how long it has run, what it
does now (its tool, or the tokens it has written) and its label, the same
path and label its launch and end lines give; a window drawn away from the
agent that started it, because that agent's window has closed, names that
agent. `/window help` lists every op, and `/window help OP`
shows that op with its argument and an example.
`/window keys`, `/help window` and Ctrl-W `?` list every window key as the
keymap binds it and every op.

Use `/agent NAME` or `/window agent NAME` to change the agent of the window
you are in. The chat goes on: from the next line it has NAME's system prompt,
tools, settings and subagents, with everything said so far. It keeps the model
and effort it has, until you name others. A chat with nothing in it yet, just
opened or after `/new`, takes NAME's own. The chat is NAME's from then on, also when you reopen it, and
`js --agent NAME --session CHAT` does the same to a saved chat. If NAME is gone
when you reopen it, the chat opens on your default agent and a line says so. In
an empty window the next line starts a conversation with NAME. An agent with
benchmark files runs its suite in a window of its own. While a turn runs, the change is
refused; background tasks go on, and their results still reach the chat.
`/agent` alone shows the window's agent.

Use `/window model MODEL` (or `/model MODEL`) to choose the model for the
focused chat, before its first prompt or between turns. `/window 2 model MODEL`
selects window 2 and changes that chat. Omit `MODEL` from the window op to see
that chat's current selection. Bare `/model` opens the picker for the focused chat.
The confirmation identifies the window and model, and switching a worker does
not change main or any sibling. `/set MODEL` still changes the main chat and
the default for new chats that inherit it; it does not retarget existing workers.

Selecting an agent with benchmark files starts its suite immediately.
Progress and results appear in that window while other windows stay
usable. The suite uses the REPL's agent search roots, explicit model and
output cap, and its current working directory and jail binds. Esc or Ctrl-C in
the benchmark window cancels the suite. Select the benchmark agent again
to rerun it.

| Op | What it does |
|---|---|
| `list` | Show the windows as the tree of who started whom |
| `new` | Open a window under the current one, split; the first line typed there launches the current agent in it as a subagent |
| `agent NAME` | Go on with agent NAME, as `/agent NAME` |
| `model [MODEL]` | Show the selected chat's model or choose it for the next turn |
| `kill` | Stop what runs in the window and close it; the original conversation stays |
| `kill_others` | Kill every window but this one and the original conversation |
| `kill_finished` | Close every window whose agent has ended |
| `closed` | List the closed windows kept, newest first |
| `reopen N` | Open closed window N from `/window closed` again |
| `up` | Make the window of the agent that started this one current |
| `keys` | List every window key and op |
| `help [OP]` | List every op; with OP, that op, its argument and an example |
| `hide` | Take the window off a split screen; it keeps running |
| `hide_others` | Leave only this window on screen |
| `show N` | Put window N on screen under this one |
| `swap N` | Window N takes this one's place on screen |
| `refnum N`, `N` | Make window N current; a hidden one takes this one's place |
| `goto N` | Make the Nth window on screen, from the top, current |
| `next`, `previous`, `back` | The next or previous window by number, or the one current before |
| `name NAME` | Name the window; `name -` clears it |
| `number N` | Renumber the window, trading numbers with the window that has N |
| `move N` | Move the window N places down the screen, up when negative |
| `grow N`, `shrink N`, `size N` | Ask for N more, fewer, or exactly N rows |
| `balance` | Share the rows evenly again |

**Ctrl-W** then `w` (or **Ctrl-W Ctrl-W**) focuses the next visible pane
in a split, from top to bottom and wrapping to the top. Hidden windows stay
hidden. Ctrl-W then a digit makes that window current, as `/window N` does.
Ctrl-W `n` and `p` cycle by window number, including hidden windows;
Ctrl-W `b` goes back to the last focused window. Ctrl-W `+` goes to the
next window with unseen output, Ctrl-W `u` up to the window of the agent that
started this one, and Ctrl-W `g` starts `/window ` on the input line to reach
any window by number or name. Ctrl-W `l` shows the windows, Ctrl-W `?` the
window keys, Ctrl-W `h` hides the current window and Ctrl-W `k` kills it.
Ctrl-W `a` brings up the agents pane ("The agents view").
Ctrl-W followed by any other key still deletes the word before the cursor.
Every window keeps running while it is hidden. On a split screen a line
under each window names its agent by its run's path, the window that started
it, its state, what it does now and its label.

What you type in a subagent's window goes to that subagent; commands still
run as commands, their output in that window. While the subagent runs, the
line is queued and reaches it as a user message at its next tool boundary,
before its next model call, a running command, cell or subagent of its own
going on meanwhile; a line still queued when its task ends runs as
the next turn. Once it has finished, a line runs a new turn on the
subagent's own session with its own agent, model, effort and tools, as
resuming it would. That conversation stays in the subagent's session: the
result its task returned to the parent stands, and the parent is not told.
Esc in a subagent's window stops what runs there and stays, and with nothing
running goes back to the original conversation; Ctrl-C does both at once. The
original conversation's own turn goes on. The bar in a subagent's window shows
that subagent's model, agent, session and turn.

A failed model request prints one line: the model, the status and the server's
own words, and what js does now.

```text
*** cpa/gpt-6.1-terra: 529 Overloaded; trying again in 8.0s (1 of 3)
*** cpa/gpt-6.1-terra: 529 Overloaded; stopped after 3 retries
*** cpa/claude-opus-5-6: 400 Your credit balance is too low; going on with cpa/gpt-6.1-terra
*** cpa/claude-opus-5-6: 429 This request would exceed your account's rate limit; not sent again: Claude limits this login
```

js reads the words before the status. It tries again when the server is
overloaded or limits the rate, on a 502, 503, 504 or 529, on a network failure
(refused, no connection in `CONNECT_TIMEOUT`, a connection dropped before or
during the reply) and on a stream quiet for `STREAM_IDLE_TIMEOUT` after its
first byte. Later tries that fail alike print nothing; the wait counts down, on
its own line under `-p`, on the status bar in the screen. Out of money, a limit
that lasts for hours, a bad key, no such model and any other answer go on to the
role's next model at once ([model roles](models-and-providers.md)), or stop when
there is none. A Codex, Antigravity or Claude login that is rate limited is not
asked again until your next message, for no other model or subagent either, nor by
a later run of `--loop`: going on asking gets an account banned.

While a request waits for its first byte (the prefill) the bar, or a stderr row
under `-p`, counts `waiting for first byte 4m12s`; ^C cancels it, and
`FIRST_BYTE_TIMEOUT` (default 0, no limit) fails it once, unretried. What
changes the session prints too: each compaction request
(`*** Compacting: model via url`), a reply sent again with a larger output cap,
replayed reasoning the provider refused and js dropped. In the screen a response
that read more than 5% (and at least 2000 tokens) less from the prompt cache than the one
before it prints one `*** Prompt cache break` line with both counts and the
seconds since that request. `/debug` and `--debug` add every model request,
subagents included: `*** Connecting`, `*** Connected ... Nms`, and a line of its
stream stats (`ms finish tok tok/s cache`).

`/set EDITING_MODE vi` makes the input line a vi buffer (the default is
`emacs`, where Enter sends). In vi mode typing starts in insert mode, Enter is a
newline, and Esc then `:` opens the ex line at the bottom:

```text
:w [file]      write the buffer (default: the notes directory); it stays, unsent
:x             send the buffer
:q [note]      quit
:e [file]      edit the buffer (or file) in the editor; it comes back unsent
:r file        insert a file at the cursor
:n text        append a timestamped note; never sent to the model
:n             open the notes file in the editor
:set k v       any js command, without the /
:nvim          any program on PATH runs on the buffer; it comes back unsent
```

Notes and `:w` saves live in `~/.js/var/lib/notes/`.

`/view [N]` opens the last assistant answer (or the answer N back, like
`/copy [N]`) in the editor. Closing the editor returns to js without sending
anything or saving edits to the conversation. In a subagent's window both take
that window's answers. `/view`, `:e`, and `:n` use
`EDITOR_PROGRAM` (`JS_EDITOR_PROGRAM`), then `$VISUAL`, then `$EDITOR`, or
look for `nvim`, `vim`, `vi`, and `nano` on PATH in that order.

Lines are handled in the order you send them. A line sent while a command
still runs (`/compact`, say) waits for it and shows once its turn comes, so a
line right after `/window 2` goes to window 2. `exit` does not wait: the
screen closes at once and the lines still waiting are not handled, though a
command that is running finishes before js returns to the shell. `/quit` drops
those lines too, but the running command finishes before the screen closes.

A line typed while a turn runs is handled by `STEER_MODE`:

- `now` (default): the line joins the running turn. It reaches the model as a
  user message at the next tool boundary, after the tool results and before
  the next model call, and `*** Steered.` marks the spot. A running `shell`
  command or kernel cell does not hold it up: the call returns with the command
  still running, and the model can wait for it again. Several lines typed
  before the boundary go in together, in order. If the turn makes no further
  tool call, the lines go in as one message right after it ends.
- `batch`: the lines wait for the turn to end and then go in as ONE message.
- `one`: each line is its own turn, in order.

js has two looks. The calm one is what you get: what the agent says, and one dim
row that counts the tool calls between two things it says: `read 3 files, edited 2
files +12 −3, ran 4 commands · 1 failed`. A call that failed has its command or
path under that row, with the last lines of its error. A command that has run for
a second shows the last lines of its output there while it runs, and a picture
`generate` made is drawn there. Each subagent has a row under the run that started
it, which changes when it ends. Ctrl-O opens the marked row to every call in it,
whole, with the reasoning between them.

`/debug` switches to the other look and back, and `js --debug` starts in it:
everything as it happens. Every call is drawn whole, the reasoning streams, and
each model request shows with its speed. `/set DEBUG` is the same switch, and
`/save` keeps it.

A call drawn whole sits behind a bar down its left
edge, amber while the call runs, green when it finished, amber when it worked
and answered no, red when it failed, with a mark (`…`, `✓`, `−`, `✗`). An
answer of no is a shell exit `SHELL_ANSWER_EXITS` lists, as rg's 1 when
nothing matched; it says what it means (`no match`, `files differ`,
`test false`) where a failure shows its exit. The tool name is in `COLOR_TOOL` on
`COLOR_PANEL`, then the call's key argument (a path, a search pattern, a command, a
URL). Exchanges stack with no blank row between.

`js -p` has the same two looks. The answer goes to stdout; what the agent says before
its tool calls and one row for the calls of each reply go to stderr, where nothing can be
unfolded. `session.jsonl` keeps every call and the result the model got; on the
screen a row that is unfolded reads them from there.

### Folds

On the screen the row of a run of tool calls, and an answer that came after
reasoning, can be opened. One block in
the window is marked, and says `▸ Ctrl-O to expand` (`▸ Ctrl-O shows the
reasoning` on an answer, `▸ Ctrl-O to fold` once open) on its first row. **Ctrl-O** (`fold_toggle`) unfolds or folds the marked block and only
that one.

- The mark sits on the block that folds whose first row is lowest among the
  blocks with a row on screen. At the tail that is the last of them; after PageUp it is the lowest one on the page you scrolled to.
- **Alt-Up** and **Alt-Down** (`fold_previous`, `fold_next`) move the mark to
  the block above or below it on screen, stopping at the first and last;
  nothing scrolls.
- A block Ctrl-O toggled, or the mark was moved to, keeps the mark while a
  row of it is on screen, so Ctrl-O again folds the block it just opened.
  PageUp or PageDown, or sending a line, gives the mark back to the rule above.
- An opened block's first row stays on the screen row its fold row was on;
  the rest of it runs on below. At the tail the window goes back to following
  with the next output.
- At the tail the window follows everything that arrives. After PageUp it
  stays until PageDown reaches the end or you send a line; the bar says
  `▼ new output below` meanwhile.
- **Alt-PageUp** and **Alt-PageDown** scroll half a page, **Ctrl-Up** and
  **Ctrl-Down** one line, and **Alt-Home** (`scroll_reply`) puts the top of the
  last reply at the top of the window. While the reply is still coming in the
  view stays there too; one shorter than the window stays where it is.
- **Alt-O** (`fold_all`) unfolds every block in the window, or folds them all
  back when none is folded; `/fold open` unfolds them all, `/fold close` folds
  them all, and bare `/fold` is Alt-O. If you scrolled to a page with no
  fold on screen, bulk folding keeps the page anchored to its top line.

In vi insert mode Esc leaves the mode, so Esc-prefixed fold bindings work in
normal mode. Fold actions bound to a key such as F5 also work in insert mode.
`/window keys` lists the fold keys as they are bound now.

The colours are /fset `COLOR_*` entries (`/fset COLOR_TOOL #1fb4ff`); `/fset THEME bitchx` picks a palette, from `~/.js/etc/themes/` first and then the built-ins; none is set by default.

`/demo` opens a window that draws one of everything js shows through the
code a chat draws it with: the conversation, every tool, a call
in each state (ok, an answer of no, an error) in both looks,
every `***` line and every message, the status bar, the split screen, the
window list, keys and help, the agents pane and the pickers, and every
`COLOR_*` entry and palette slot in its own colour. `/demo tools` shows one
group (`conversation`, `tools`, `notices`, `chrome`, `colors`; `colours`
finds `colors`). A `/set` or `/fset`
while it is open draws it again where it stands; PgUp/PgDn page it, Ctrl-O
unfolds its folded rows, a group name typed in it shows that group and `q`
closes it. Demo samples stay in the window and out of the session transcript.
`js demo [group]...` prints the samples as they stand on the screen.
`--output FILE` keeps its colours in FILE (`less -R FILE`). `--theme NAME` and `--width N`
draw it in another theme or width, and `--extra KEY=VALUE` under another
setting. It calls no model.

In a chat's `session.txt` every call is a line of its own, so `grep ' tool:shell '` finds every shell call. Tool output, tool arguments and
model text are stripped of escape sequences and control bytes before the
terminal sees them.

Assistant Markdown is rendered on a terminal: each finished block (paragraph,
list, fenced code) is highlighted once and stays put; only the block still
being written is redrawn. `/set MARKDOWN off` writes the text as it arrives.
Output that is not a terminal, such as `js -p ... | less`, is plain text.

Esc, Ctrl-C and Ctrl-D do what they do in Claude Code. A key that acts on its
second press waits `EXIT_ARM_TIMEOUT` seconds (0.8) for it, whatever is typed
between the two; the row under the input line says so for as long.

| Where | Esc | Ctrl-C |
|---|---|---|
| a turn runs | stops it | stops it |
| text in the input line | twice clears it | clears it; again quits |
| empty input line | twice opens the list of your messages, to go back to one | twice quits |
| completion list, history search | closes it | closes the search; clears the line |
| `/compact`, `/exec` or another slow command runs | stops it | stops it |
| a picker | closes it, or goes back a step | twice closes it |

- **A stopped turn** ends whole: a running command is killed, the calls behind it
  do not run, and the model is told with your next message that you stopped it
  and what may have run in part. What it had written stays, and lines you typed
  meanwhile are sent at once. A turn that had shown nothing yet, or only
  reasoning, is taken back: its message is in the input line again and gone from
  the chat, unless you have typed something since. In a subagent's
  window it stays, and the lines that waited there go with your next one.
- **Cleared text** is in the history: Up brings it back.
- **Going back**: Esc twice on an empty line lists your messages. Enter on one
  takes the chat back to before it and puts its text in the input line; Esc
  leaves everything as it is.
- **Subagents and commands in the background** go on when a turn is stopped.
  Ctrl-C with no turn running stops the subagents, and the model hears of it with
  your next message. In a subagent's window both keys act on that subagent. The
  agents pane and `/cancel ID` stop one of them, and `/cancel NAME` a program in
  the agent's terminals (`/jobs` lists them).
- **Quitting**: Ctrl-C twice, or Ctrl-D twice on an empty line. With a
  subagent running, in any window, or a command or terminal in the background, js
  first asks whether to stop it and exit, or to stay.
  Ctrl-D in a line with text deletes the character under the cursor.
- In vi insert mode Esc leaves the mode and does nothing else.

What had come from background tasks when you stopped a turn waits for your next
line; what comes later, a subagent's question or the next result, starts a turn
as before. `/cancel queued` drops the waiting lines without touching the turn,
typed or run by an alias or an `on` handler (`on error cancel queued` stops the
prompts queued behind a turn that failed). A slow command (`/exec`, a picker,
`/name auto`) runs beside all this: typing goes on, quick commands run at once,
and a prompt sent after it shows at once and waits for it. `exit` during a turn
stops it as Ctrl-C does, and the screen closes once the turn has ended.

Resuming a session in the screen shows its last `RESUME_EXCHANGES` exchanges
(3 by default, 0 for none) as a turn draws them, below the startup lines and
the `*** Resumed` and `*** Model` notices.

A paste of more than `PASTE_COLLAPSE_LINES` lines (10) or
`PASTE_COLLAPSE_CHARS` characters (1000) shows in the input line as one
marker, `[paste #N +X lines]` or `[paste #N X chars]`; the line sends the full
text, and one Backspace deletes the marker whole. The scrollback echoes the line with the marker; the
history file keeps the full text. A limit of 0 is no limit on that count.
The terminal must send bracketed paste, which every common terminal does.

### The agents view

`/agents` (or **Ctrl-W `a`**) brings up a pane above the status bar with
every subagent the main agent's tasks started, at every depth, live:

```
── agents ──────────────────────────────────────────────────────────────────────────────────────────────
Agents  4 running · 1 paused · 1 done   6.0k in 600 out   new work: defaultagent claude-opus-5-6/medium · ~/js
Running · 2
◐ lead the parser dig  on 2 subagents (t2.1, t2.2)               t1.1  cpa/claude-opus-5-6  3.0k in 300 out  2m10s
  ● dig at a  shell just test, 3s                               t2.1  cpa/claude-opus-5-6  1.0k in 100 out  1m02s
  ‖ dig at b  held at its tool boundary; resume lets it carry on t2.2  cpa/claude-opus-5-6  1.0k in 100 out  1m02s
● survey the docs  shell just test, 0s                           t1.3  cpa/claude-opus-5-6  1.0k in 100 out  2m10s
Finished · 1
✓ spawn a watcher  spawned                                       t1.2  cpa/claude-opus-5-6  2.0k in 200 out  2m10s
  ● orphan  shell just test, 0s                                  t3.1  cpa/claude-opus-5-6  1.0k in 100 out  1m58s
```

The top line counts them by state and sums their tokens. The main agent's
own subagents are grouped by state (needs you: paused or failed; running;
finished), and each one's subagents nest beneath it, whatever their state.
A row is its state mark (● running, ◐ waiting on its own subagents, ○
queued for a slot under SUBAGENT_WORKERS_MAX, ‖ paused, ✓ done, ✗ failed,
■ stopped), the label its task was given, what it is doing now or the last
thing it wrote, and on the right its name (its handle and run's path, as
its subagent lines and its window name it: `t2.1 defaultagent-02/do-01`),
model, tokens (its own and everything beneath it) and age. A finished agent with nothing running
beneath it folds to one row.

The pane has a title rule across its top and its own background
(`COLOR_PANE_BG`). It takes the keys while it has the focus, and meanwhile
the status bar is replaced by them, starting `AGENTS:`; the normal bar comes
back when the focus leaves. ↑ ↓ (or k j) move, Enter opens a row and again
folds it: an opened row lists its task, tools, latest text (drawn as
Markdown, a few rows), session and window, one a line, each after its
label; `window: N` shows only while that window is open. `o` shows its
window, or says it is closed and `/window reopen HANDLE` opens it again,
`m` puts `/agents send HANDLE ` on the input line, `p` pauses it and everything beneath it at their next tool call (they give up
their slots while held) and again resumes them, `x` twice stops it and
everything beneath it, `n` puts `/agents new ` on the input line, Esc goes
back to the input line with the pane still up and updating, `q` closes it,
`?` lists the keys. Ctrl-W `a` moves between the pane and the input line.

Every key is a command too, by the handle the pane shows:

| Command | |
|---|---|
| `/agents list` | Print the tree as the main agent's `task` list gives it |
| `/agents stop HANDLE` | Stop a task (`t1`) or a subagent (`t2.1`) and everything beneath it; says what stopped |
| `/agents pause HANDLE`, `/agents resume HANDLE` | Hold it and everything beneath it at the next tool call, or let them go on |
| `/agents send HANDLE TEXT` | A message to it, read at its next tool call; a finished one answers it in a new turn; `t1` reaches every running subagent of the task |
| `/agents open HANDLE` | Show its window |
| `/agents new AGENT TASK` | Start a background task as the main agent's; its result reaches the main agent |

The view, `/jobs`' count and the main agent's `task` list read the same
live jobs, so what you see and what the agent is told agree.

### Prompt history and keys

Every line sent at the REPL prompt is appended to one file
shared by every run: `~/.js/var/sessions/history.jsonl` (`HISTORY_FILE`), one JSON
object per line with `ts`, `cwd`, `session`, `agent` and `text`. Up walks
every prompt, newest first; `HISTORY_ORDER cwd` walks the prompts typed in the
current directory first, newest first, then the rest. **Ctrl-R** opens an
incremental search over all of them: type to narrow, Ctrl-R again for the next
older match, Enter to take it into the input line, Esc or Ctrl-C to give up.
The newest `HISTORY_SIZE` prompts are loaded. A collapsed paste is
written out whole. A command with a secret in it is not kept: `/set` of a key,
`/auth login` with `--api-key` or `--header`, a URL with `name:password@`, or a
word that looks like a key.

The mouse wheel scrolls the window it is over, three rows a notch, also while
a reply streams; over the agents pane it moves the row, and it never touches
the input line. Drag over a window to select, and turn the wheel meanwhile to
select more than a screen; letting go copies the text without the margins,
frames and line breaks js drew around it. Two clicks copy a word, three a whole
line, and the middle button pastes. The copy goes where `/copy` sends it:
`COPY_COMMAND`, else `wl-copy` or `xclip`, else the terminal, over ssh too.
Hold Shift to have the terminal's own selection, menu and links.

`~/.js/etc/keybindings` (`KEYBINDS_FILE`) remaps the REPL screen's keys, in jsrc's grammar:

```
bind c-f history_search     # add a key to an action
bind escape r redraw        # Alt-R, which a terminal sends as Esc and r
unbind c-z                  # take a key off every action
```

A key bound to an action leaves every other action that fires in the same
place. Key names are prompt_toolkit's (`c-r`, `escape`, `enter`, `tab`,
`pageup`, `f5`, `space`, one character). The actions and their default keys:
`submit` Enter, `history_search` Ctrl-R, `ex_open` `:` (vi normal mode),
`ex_run` Enter and `ex_cancel` Esc (in the ex line), `interrupt` Ctrl-C,
`cancel_turn` Esc (in the input line), `eof`
Ctrl-D, `suspend` Ctrl-Z, `fold_toggle` Ctrl-O, `fold_previous` Alt-Up,
`fold_next` Alt-Down, `fold_all` Alt-O (see [Folds](#folds)), `redraw` Ctrl-L,
`scroll_up` PageUp, `scroll_down` PageDown, `scroll_half_up` Alt-PageUp,
`scroll_half_down` Alt-PageDown, `scroll_line_up` Ctrl-Up, `scroll_line_down`
Ctrl-Down, `scroll_reply` Alt-Home, `complete` Tab, `window_1` to
`window_9` Ctrl-W then the digit (`bind escape 2 window_2` adds ircII's
Meta-2), `window_focus_next` Ctrl-W `w` or Ctrl-W Ctrl-W, and the other
window keys, Ctrl-W then: `window_next` n, `window_previous` p, `window_back` b,
`window_active` +, `window_up` u,
`window_goto` g, `window_list` l, `window_keys` ?, `window_hide` h and
`window_kill` k; and `agents` Ctrl-W `a`, the agents pane. `/window keys`
lists the window keys as they are bound now. A bad line is one
`path:line: error` line in the startup banner and is skipped. Already received text
and reasoning are retained as an interrupted assistant record.

## One-Shot Prompt Mode

```bash
js -p "write a short repo summary"
```

One-shot mode names its model and effort on stderr (`*** cpa/claude-opus-5-6 · medium`),
appends the user prompt to a new unique session by default, runs one turn, prints the final assistant message, persists new messages, and prints
a `*** Continue:` command. A driven agent should keep that default across correction
rounds so it can resume instead of paying to re-read the repository and prior
context on every invocation.

Useful flags:

```bash
js -p "prompt" --session parser-fix
js -p "apply the review corrections" --session parser-fix
js -p "throwaway question" --no-save
js -p "prompt" --debug
js -p "prompt" --debug-file /tmp/js-debug.log
js -p "prompt" --reasoning off
js -p "prompt" --max-out 64000
js -p "prompt" --cap 20m --cap 200k
js -p "prompt" --leg 100k
js -p "prompt" --quiet
js -p "prompt" --json
```

`--cap` is a hard budget for one run, `-p` or the REPL: time as `90s`, `60m`
or `2h`, tokens as `100k`, `1.5M` or a bare number. Given both, whichever runs
out first ends the run. Tokens count every model call of the run, its
subagents, compaction and the cache keepalive included: uncached input, cache
writes and output. Cache reads are not counted, or a long cached prompt would
spend a cap in a few calls. A `-p` run prints what is left on stderr after
each model call (`*** cap: 4m12s, 87k tokens left`); the REPL shows it on the
status bar (`cap 4m12s 87k tok`). When a cap runs out the run stops as ^C stops
it: the turn and every running subagent are cancelled, the chat is saved so
it resumes, one line names the cap (`*** --cap 20s ran out after 20s: the run
stopped.`), and js exits 124, the code of `timeout(1)`; the REPL closes. The
agent, and each subagent, reads what is left at the end of the last tool result
of a step (`[left: 4m, 87k tokens]`), and once, when a few more steps would spend
it, that it should come to an end. `--cap` is refused with `--loop`,
`--bench`, `--commit`, `--compact`, `--verify` and `--acp`. A `/session`
switch carries what is left of the cap into the js it starts.

`--leg 100k` is the largest prompt a request may have: those of the turns, their
subagents, compactions and titles. At nine tenths of it the chat is compacted as
it is near the end of a model's context window. js counts each request before it
goes out: what the provider said of the last one, and for what was added the most
tokens such text can take, about twice what prose and code do take. So the chat
can be compacted earlier than the number says, a long one you open above all. The
results of one step get half of `--leg` at most; a longer one goes to a file the
agent can read. A prompt that is still too big is not sent, and one line says so.

`--json` writes one final JSON object with the answer, session, provider, model,
effort and usage. `--json-stream` writes JSON Lines as the run proceeds, with
`start`, `reasoning`, `text`, `tool_call`, `tool_result`, `retry`, `error` and
`end` events. The final event contains the same result as `--json`. Other output
goes to stderr. The flags are mutually exclusive. See [Headless JSON](headless-json.md).

`--list-models` and `--list-agents` print text, or JSON with `--json`.
`js --list-models deepseek flash` keeps the `provider/model` lines that
contain every word, case-insensitive, like `grep -i deepseek | grep -i flash`;
`^cpa` matches the line's start and `*`, `?` glob. A quoted `'<1.00'`,
`'<=0.5'`, `'>5'` or `'>=5'` keeps the models whose blended price, (3 x input +
output) / 4 dollars per million tokens at the lowest tier, is in range; an
unpriced model drops out. A provider that cannot be
listed is skipped, and no match prints one line saying so and exits 1.
`--list-sessions`, `--list-providers` and `--list-logins` require `--json`.
`--verify --json` reports configuration errors as JSON. A command without the
requested JSON form exits 2 and names the command.

`js rotate [AGE]` moves sessions and logs not modified in AGE (default
`ROTATE_AGE`, `30d`; `<7d` for the recent ones) to `~/.js/var/archive/`,
compressed one file per original under the same relative path. Rotated
sessions are still listed, searched and resumed. `js rotate --restore
[SESSION]` puts files back. Both take `--dry-run`. See
[Rotation](configuration-and-sessions.md#rotation).

`js schedule rotate [--at HH:MM]` runs `js rotate` every day on the systemd
user manager, else in the crontab; `js schedule` lists what js has
scheduled and `js schedule --remove rotate` takes it away. Nothing is
scheduled unless asked for. `js schedule cleanup` needs
`--allow-unattended-cleanup`: js cleanup runs with nobody watching, and it
deletes and archives files in the directories it is pointed at. Most people
should run js cleanup by hand and read what it reports instead. See
[Scheduling](configuration-and-sessions.md#scheduling).

`js schedule bump-deps [--at HH:MM]` keeps js's own dependencies up to date
with nobody starting it: on the 1st of every month at 03:00 it runs
`js bump-deps`, which bumps the checkout js runs from the way AGENTS.md says
a bump is done. In a fresh worktree of main under `~/.js/home/` it runs
`uv lock --upgrade`, raises each declared `>=` floor of a package the lock
moved to the locked version, puts js's patch version up by one and relocks,
then runs `just lint` and the offline suite (`just test-all --force`). When all of
it passes it commits, fast-forwards main, pushes it and runs `just install`
(only when the `js` launcher runs that checkout), then removes the worktree and
its branch. When the lock does not move it says so and stops. When anything
fails nothing lands: the worktree and branch go, and one dated line is
appended to `BUMP_DEPS_THREADS_FILE` (`~/threads.md`), such as

```
- 2027-01-01 03:14 monthly dependency bump failed, nothing landed: tests fail with rich 14.2.0 → 15.0.0: tests/test_render.py::test_table. Log: journalctl --user -u js-bump-deps.service
```

A failing test or lint finding is traced to the package whose upgrade alone
brings it back, or said to fail on main without the bump too. Uncommitted
changes to `pyproject.toml` or `uv.lock` in the checkout, or a failed push,
also land nothing (main goes back where it was). If main moves while a run
tests, the run starts over from the new main, at most three times. A second
run while one is going does nothing. No model runs: every step passes or
fails, and a failure waits for you rather than being fixed unreviewed at night.
`js bump-deps` also runs by hand; `--dry-run` stops before main, and
`--repo DIR` bumps another checkout.

Sampling flags set registered settings for this run: `--temperature`, `--top-p`,
`--top-k`, `--min-p`, `--top-n-sigma`, `--repetition-penalty`, `--presence-penalty`,
`--xtc-probability`, `--xtc-threshold`, `--dry-multiplier`, `--dry-base`,
`--dry-allowed-length`, `--dry-penalty-last-n` and `--dry-sequence-breakers`.
A flag wins over `--extra`, which wins over agent `sampling:`, then the config files.
For example: `js -p "hello" --temperature 0.7 --top-k 40`.

The Continue command carries the effective route, effort, samplers, home and
prompt/tool options; endpoint keys are omitted. Resuming a chat session keeps
chat mode without needing to repeat `--chat`.

`--bench` takes a selector: comma-separated `AGENT[:PICK]` items, and the flag
may be repeated. Everything runs one after another, in the order given:

```bash
js --bench codebench3                          # every benchmark of one agent
js --bench codebench:03..06                    # its benchmarks 03 to 06
js --bench "benchmarks/web*"                   # every agent of the bucket whose name starts web
js --bench "benchmarks/*:01"                   # the first benchmark of every agent in the bucket
js --bench "benchmarks/mix1:02..06,benchmarks/mix2:03..07" --bench codebench3
```

A glob skips the agents it matches that have no benchmark files. A pick is
`NN` or `NN..MM` by file number (`03-06` is refused); one that matches no file
names the numbers the agent has.

A benchmark always shows complete reasoning, tool calls and results, and raw
markdown. Each benchmark still starts from a clean context, and each is saved
as a chat of its own inside the run's directory, `bench-YYYY-MM-DD-HH-MM[-N]`
in the start directory's project, named `<agent>-<file stem>` (`/` in the agent
written `__`), with its `session.jsonl` and `session.txt`; an
agent's setup exchange is one more such chat, the `setup` row of the JSON.
`--list-sessions` lists them, and `--session bench-.../NAME` selects one for a
follow-up. A run that stops early (Ctrl-C, a crash, a provider error) prints
`Resume: js --bench ... --session bench-...`; running it skips the benchmarks
that finished, continues the interrupted one from its chat and runs the rest.
A continued benchmark's row says `resumed: true`, and its line says
`(resumed)`. `--no-save` runs setup and cases in memory and still writes
requested stats. Its JSON keeps its existing metrics and adds `tools`, in call
order, with repeats (unknown tool names have a `?` prefix), `agent`,
`resumed`, and `session`, the chat name or null with `--no-save`; the object's
own `session` names the run. Relative stats paths resolve from the run
directory. `--bench SELECTOR --json` prints that object alone; `--json-stream`
streams events and ends with it.

`--debug` shows everything, as `/debug` does in the REPL: every tool call whole,
the reasoning and every model request. Under `-p` the answer also streams to stdout as
it comes, with the calls. `-d` is ignored. `--debug-file` writes
the full request trace (system prompt, tool schemas, messages) to a file and
keeps stdout clean. `--debug` and `--debug-file` are mutually exclusive. `DEBUG` set in a settings
file shows the same on stderr and keeps stdout answer-only.

`-q` / `--quiet` suppresses the `*** Continue: ...` resume hint that one-shot mode
prints after a saved turn. The session is still written; only the hint is
silenced. `-n` / `--no-save` is different: it makes the run disposable, leaves
stdout answer-only, and prints `*** -n: not saved, so this run cannot be resumed.`
to stderr after a headless prompt or pipe run. Agent drivers should treat that
warning as a signal that the next correction round cannot resume and must
re-read context.

## Profiles And Stock Files

`defaults/` is a whole `~/.js/`, laid out the same, and `cp -a defaults/* ~/.js/` in the checkout copies all of it
into yours to tune; a copy wins over the stock file, also after an update of js. It ships settings.json, fset, agents, themes, tool descriptions, skills, help,
snippets, secret-patterns and the `scaffold/` templates `js init` writes from. A file in the
home overrides the stock file at the same path (`~/.js/etc/help/fset.txt` for
`defaults/etc/help/fset.txt`); everything else keeps coming from stock. Empty files shadow too.
Names in listings union across layers. Agents and skills replace whole directories by name.
Only settings.json, jsrc, agents (`etc/agents`), skills (`lib/skills`), commands (`etc/commands`) and tools
(`bin`) use a project `.js/` layer.
`defaults/settings.json`, then the home's `settings.json` and `jsrc`, then each
project's `settings.json`, `jsrc`, `settings.local.json` and `jsrc.local`, env and
`--extra` layer settings; `defaults/etc/fset` loads before the /fset entries they set.

```bash
js --home ~/profiles/review -p "review this patch"
JS_HOME=~/profiles/chat js --chat
```

`--home DIR` wins over `JS_HOME`, then `~/.js`. The selected directory is resolved
to an absolute path once at startup and created when missing. A file in its
place is an error. The whole profile lives there: config, agents, themes,
snippets, credentials, sessions, logs, state, cache and tmp.

Prompt text can use `{{JS_HOME}}` or `%%JS_HOME%%` for the resolved home; inline
commands, envctx and the shell tool receive `$JS_HOME`. A missing named theme or
snippet is an error naming it and its search directories. `js expand FILE`
prints a prompt file with its directives expanded as a run expands them, and
`js expand --agent NAME --trace` the whole system prompt part by part, with
what each directive produced ([prompt expansion](inline-directives.md)).

## Working Directory And Config Scoping

These flags bind where `js` runs and which config files it reads. They apply to
every mode (`-p`, REPL, `--commit`, ...):

```bash
js -C /path/to/repo -p "summarize this repo"
js --no-local-config -p "prompt"
js --no-global-config -p "prompt"
```

`-C <dir>` keeps the agent in `<dir>`. js changes into the directory before
doing anything, so the working directory, project config lookup, and tools all
see `<dir>`, and it puts the tools in a jail:

- Every tool that starts a process (`shell`, `kernel` and the toolbox on it,
  `ptyd`, the MCP stdio servers) runs under
  bubblewrap. `<dir>` is
  bound read-write at its real path. What else `/` shows is `JAIL_ROOT`:
  `full` is the host's `/`, read-only; `system` is only the `JAIL_SYSTEM_DIRS`
  entries of `/` (`/usr`, `/bin`, `/sbin`, `/lib`, `/lib32`, `/lib64`,
  `/libx32`, `/etc`, `/opt`, `/nix`, those that exist, symlinks kept),
  read-only, a fresh `/proc`, bwrap's minimal `/dev`, the private `/tmp`, an
  empty `/home` and `/run/user`, and the resolver file `/etc/resolv.conf`
  points to; no `/srv`, `/mnt`, `/media`, `/var`, `/root`, `/sys`, nor any
  other entry of `/`. The stock `JAIL_ROOT` is `system`, for every model.
  `JAIL_ROOT auto` takes the model's `MODEL_POLICY` `jail_root`, else `full`;
  a subagent follows the model it runs. In both
  views `/home`, your home, `/run/user`, network filesystems (NFS and the
  like), and any other mount that shows your home are empty. A write there would be
  gone with its command, so it fails with `Permission denied`; only the
  directories programs keep caches and state in (`~/.cache`, `~/.config`,
  `~/.local`, `~/.npm`, `~/.cargo` and the like) take one. The `PATH` directories under them or
  under the host `/tmp` are bound back read-only, so the toolchains on `PATH`
  run, and so is the interpreter the kernel starts. `/tmp` and `~/.js/tmp`
  are directories private to this js process, shared by its commands and
  removed when it exits. The network stays on. The command gets all of js's
  environment, provider keys included; with `PARANOID_MODE on` it gets only
  the names in `SHELL_ENV_KEEP`. What a command leaves running, `setsid` or
  not, ends when js exits, however js ends. A command sees and stops the
  processes other commands of this js left in the jail and none outside it,
  and the keys in your kernel keyring are not there. `JAIL_ENV` applies on top with
  `PARANOID_MODE off`; with it on, `JAIL_ENV` adds nothing.
- No jailed command reaches a host daemon that would act for it outside the
  jail. Each runs in a Landlock domain (Landlock ABI 9 or later; without it
  `-C` refuses to start) that refuses connecting to the sockets of docker,
  containerd, podman, libvirt, incus and lxd, to a unix socket inside a
  `JAIL_BIND` or `/jail add` path made outside the jail (a bind that names a
  socket itself keeps it), and to an abstract unix socket made outside the
  jail, such as an X11 display. A socket in `<dir>` or the jail's `/tmp`, and
  one a jailed command makes, stays reachable; so do other system sockets
  (the system bus, nix, tailscale). bwrap's `no_new_privs` stops `sudo`,
  `pkexec` and every setuid program. TCP listeners on the host stay
  reachable, since the network is shared.
- The file tools (`read`, `write`, `edit`, `remove`, `fs_search`,
  `fetch file://` and `save=`, `browse` of a `file://` page and its screenshots)
  refuse a path outside `<dir>` and the bound paths with one `ERROR` line. A
  path under `/tmp` or `~/.js/tmp` names the file the jailed commands see there.
- Subagents run in the same jail. So do the browsers of `browse` and
  `browser_probe`; the latter also gets the GPU (`/dev/dri`, and `/sys`
  read-only), which WebGL draws on.
- An MCP stdio server is started inside the jail, like any other command a
  tool starts: its tools act in `<dir>` and the bound paths, with the
  environment a jailed command gets and the server's own `env` on top. One
  that does not start there (its files are in your home, say) is off for the
  run, and `tool_discovery` says so in one line; `JAIL_BIND` shows it the
  paths it needs. An HTTP server is not a process js starts: it runs where
  you put it, and a jailed agent whose tool list names it reaches it over
  the network the jail shares.
- `exec` commands (typed, or run by an `on` handler) are not tools: they run
  on the host with js's environment. A program is looked for in the `PATH`
  directories inside `<dir>` last.
- A prompt directive (`!{sh …}`, `!{file …}`) in your own agents runs on the
  host as ever. One in a file the jail lets tools write, such as the
  project's `AGENTS.md`, is resolved inside the jail
  ([inline-directives.md](inline-directives.md)).
- `toolbox` saves go to the jail's own toolbox (`~/.js/bin/.jails/`), which
  only runs jailed at the same `<dir>` load: a jailed save never changes a
  tool another session loads.
- What configures the run from inside `<dir>` is not the jailed agent's to
  change. A project `.js/` that is there when js starts (its `settings.json`, `jsrc`, `on`
  handlers, agents, `tools.yaml`) is read as ever and is read-only in the
  jail, for commands and file tools alike; a `JAIL_BIND` or `/jail add` entry
  that names it (`"<dir>/.js:rw"`) opens it. Directories inside `<dir>` are left out of the
  `PATH` js itself starts programs from; jailed commands keep them. `<dir>/.env` fills only the
  environment of the commands the tools start, never js's own: no setting
  (`JS_JAIL_BIND`), and nothing a program js starts on the host reads, comes
  from it. A `.env` above `<dir>` and `~/.js/etc/auth/.env` fill js's
  environment as before.
- The `JAIL_BIND` setting shows more paths: a JSON list of `"path"`
  (read-only) or `"path:rw"` entries. The default binds `~/.gitconfig`,
  `~/.config/git`, `~/.local/share/uv` and `~/.cache/uv:rw`, so git and uv
  work in the jail. Tools installed as symlinks into another tree (Homebrew,
  `uv tool`) need that tree bound: `set JAIL_BIND [..., "/home/linuxbrew"]`.
- The `JAIL_HIDE` setting lists paths that are always empty in the jail,
  whatever DIR and `JAIL_BIND` show, and that the file tools refuse. The
  default is `~/.js`, `~/.ssh`, `~/.gnupg`, `~/.netrc`, `~/.aws`,
  `~/.config/gh` and `~/.cache/huggingface/token`. The `~/.js` entry also hides the selected profile under
  `--home` or `JS_HOME`, so a jail rooted at your home still shows no keys.
  Replacing `JAIL_HIDE` keeps the operator's explicit choice; an empty list
  clears these entries. The selected profile's private `tmp` stays available.
  `<dir>` itself is the agent's to write: under `js -C ~` that is your
  `~/.bashrc` too, which your next login shell runs outside the jail.
- The `JAIL_ENV` setting gives commands in the jail a variable from another
  variable of js's environment: a JSON object, name in the jail to name on
  the host. With `{"HF_TOKEN": "HF_READ_ONLY_TOKEN"}`, a read-only Hub token
  exported as `HF_READ_ONLY_TOKEN` is what jailed commands see as `HF_TOKEN`,
  and your own `HF_TOKEN` stays out of the jail. With `PARANOID_MODE on` it
  gives nothing. The default is empty.

`-C` needs `bwrap` (bubblewrap). Without it, or when a startup self-test of the
jail fails, js prints one line and exits; nothing runs unjailed. A missing or
non-directory target, or `/`, is refused the same way. The jail keeps the
agent's tools, and the model driving them, inside `<dir>`. For a plain
working directory without a jail, `cd <dir> && js`.

Under `-C` the system prompt's `envctx` line says `confined=<dir>` and adds a
rule line telling the model it is confined.

`--no-local-config` ignores the project config files `.js/settings.json`,
`.js/jsrc`, `.js/settings.local.json` and `.js/jsrc.local`.

`--no-global-config` ignores `~/.js/settings.json` and `~/.js/jsrc`. The
defaults in `defaults/settings.json` still apply.



## Pipe Mode

If stdin is not a TTY, `js` reads stdin as prompt input:

```bash
git diff | js -p "review this patch"
cat notes.md | js
```

Pipe runs use the same saved-by-default session behavior as `-p`. When `-p` is
also supplied, the final prompt is:

```text
<the -p instruction>

<piped stdin>
```

`-p -` means "read stdin as the prompt/operator context" in the places that
accept it.

## File Attachments

Attach files to a prompt instead of pasting them:

```bash
js -p "what's in this chart" -f chart.png
js -p "summarize" -f notes.md -f appendix.txt
cat img.png | js -p "describe this" -f -
```

`-f`/`--file` is repeatable; `-f -` reads bytes from stdin. A `-p` prompt is
sent as given: an `@word` in it attaches nothing.

The text goes first, then the files. To put them in another order, number
them: each `-pN TEXT` and `-fN FILE` goes in the message by its number, lowest
first, and the same number keeps the order you typed. `-p` repeats when it is
numbered. `-pN -` puts stdin's text in its place, `-fN -` its bytes as a file;
piped text no piece takes goes last. Number every `-p` and `-f`, or none.

```sh
js -f0 report.md -p1 "Summarize the report above." -f2 notes.md -p3 "Then the notes."
cat log.txt | js -p0 - -p1 "What failed in the log above?"
``` In the REPL, attach with an
`@path` token in your line (quote spaces: `@"my file.png"`); an `@word` that
names no existing file stays in your text.
Tab also completes paths at the start of the line, so you can mention a path
in the prompt without attaching it.

In the REPL, **Ctrl-V** pastes the image on the clipboard: `[image #N]` goes in
the line at the cursor, and the image is sent with the line like an `@path`
image. js reads it with `wl-paste --type image/png` under Wayland and
`xclip -selection clipboard -t image/png -o` under X11, and over ssh inside a
kitty terminal with `kitten clipboard -g -m image/png /dev/stdout`, which asks
the kitty on your desk for its clipboard (kitty may show a permission prompt;
see its `clipboard_control`); `PASTE_IMAGE_COMMAND`
names another command that prints the image, and `PASTE_IMAGE_KEY` moves the
key (`/set PASTE_IMAGE_KEY escape v` for Alt-V); a line about
the same key in the keybindings file wins over it. With no clipboard, such as
on the Linux console, the key prints one line and the input line stays as it
was. Placeholders count up for the whole run, so a line recalled from history
still carries its image.

- In the REPL (an `@path`, a steered line) and an ACP prompt, a text file
  larger than `ATTACHMENT_INLINE_MAX` (65536 bytes by default) is referenced:
  the model gets the path and size and reads the parts it needs. A one-shot
  run's `-f` files and stdin always go in.
- A text file goes whole when it fits in
  what the request has left: the context window less the reply reserve, the
  headroom and the chat. The files of one message share that room; one that
  does not fit is cut there, and a line on stderr says how much was kept and
  why. The same holds for `-f`, stdin (`-f -`), REPL `@path` and steered lines.
  An attachment never sets off a compaction.
- Images attach as vision input when the active model supports vision; otherwise
  you get a note that vision is off and the bytes are not sent.
- Other binaries get a short descriptor (path, type, size); their bytes are
  not sent.

The `fetch` tool covers the network side — methods, headers, raw/JSON body,
`file://`, downloads to disk, binary descriptors, and image-for-vision.

## Generate media

`js generate --help` lists the operations and flags. Put the operation after
`generate`. For example, `-n 3` requests three images in one request. Ordinary
chat keeps its own `-n` flag.

```sh
export JS_IMAGE_MODEL=cpa/gpt-image-1.5
js generate --t2i -p 'A squirrel with big nuts'
js generate --i2i --image out.png -p 'Keep the squirrel. Make it winter.' -o winter.png
js generate --t2i -u http://minimax-h3-image@localhost:8888/v1 \
  -a h3-image --enhance-url http://refiner-27b@localhost:8080/v1 -p 'An owl at dusk'
```

The bare image run writes `out.png` in the current directory, replacing a file
already there. Use `-o -` for a single artifact on stdout, and
`-p -` or `--prompt-file FILE` for input. Multiple images get numbered paths.
`--dry-run` prints the request, writer route and destinations without submitting
a job. Repeat `--param-json KEY=JSON` for additional native fields.

A local diffusion server takes the sampling flags on images and video:
`-W`/`-H` (width and height in pixels), `--steps`, `--cfg` (or `--guidance-scale`), `--negative-prompt`, `-s/--seed`,
`--sampler`, `--scheduler` and repeatable `--lora NAME[=WEIGHT]`. They go out
under diffusers' field names (`num_inference_steps`, `guidance_scale`, ...),
which radiance reads.

```sh
js generate --t2i -u http://noct@localhost:8000/v1 -p 'An owl at dusk' \
  --steps 30 --cfg 4 --negative-prompt 'blurry' -s 42 -W 1024 -H 768
```

When the provider reports what a request cost (xAI's `usage.cost_in_usd_ticks`
on images and on the finished video poll), js prints `cost $0.64` on stderr
after the output path. A refusal that carries a cost, such as xAI's
`imagine:content-moderated`, prints the provider's code and message and the
amount it reported charging, and exits non-zero. js never estimates a cost.

Each image written (png, jpg, webp, gif) is shown on your terminal, and a
video by its first frame when ffmpeg is on PATH; audio is not. `js generate`
draws it under the path when stdout is a terminal. In the REPL it is drawn
under the `generate` tool's exchange, on the screen only: the model gets the
paths, never the picture, and `js -p`, `--json` and the transcript carry none.
`GENERATE_PREVIEW` picks how. `auto` reads the terminal: kitty and ghostty
(`KITTY_WINDOW_ID`, `TERM=xterm-kitty`, `TERM=xterm-ghostty`) get the image
itself through kitty graphics Unicode placeholders, text cells that scroll and
fold with the scrollback; foot (`TERM=foot*`) gets the image itself as sixel,
drawn over blank rows whenever they are on screen whole (partly scrolled off,
it waits); any other terminal gets chafa's coloured character cells. Set
`kitty`, `sixel` or `symbols` to force one, `off` for none. sixel and symbols
need chafa; without it there is no picture and the path still shows. The
picture is as wide as the screen and at most `GENERATE_PREVIEW_ROWS_MAX`
(30) rows tall.

`-m provider/model` selects a saved login and its model. `-u` selects the
media server directly. A bare `-u http://localhost:8888/v1` takes its model
from `-m` or the operation's setting. The six settings are `IMAGE_MODEL`,
`VIDEO_MODEL`, `TTS_MODEL`, `STT_MODEL`, `MUSIC_MODEL` and `SFX_MODEL`.
Each may name a role of `MODEL_ROLES`: a request that fails is tried again or
goes on to the role's next model as a chat's does, but not once the endpoint has
made, charged or started what you asked for.
Set them in `settings.json` (the `model` tab's `generate` section), with `/set`, or with a `JS_` environment variable.

`--enhance` runs a tool-free text call before submission. `-a NAME`,
`--enhance-model` and `--enhance-url` each enable it. A CLI writer route wins,
then the agent's model, then the normal js text model. The stock writer
follows the operation and the target model's family; `WRITERS` in
`js/generate_writer.py` is the table, each writer an agent under
`defaults/etc/agents/media/` (`media/h3-image`):

| Operation | Target | Writer |
| --- | --- | --- |
| image | name containing `h3-image` | `h3-image` |
| image | `gpt-image…` | `gpt-image` |
| image | `grok-…` | `grok-image` |
| image | `gemini-…image…`, `nano-banana…` | `gemini-image` |
| image | `imagen-…` | `imagen-image` |
| video | `grok-…` | `grok-video` |
| video | name containing `hailuo` or `minimax-h3` | `h3-video` |
| speech | `gpt-…tts…` | `gpt-speech` |
| music | any | `elevenlabs-music` |
| sound effects | any | `elevenlabs-sfx` |

Any other target gets the general `media/media-writer`. Use `-a` to
pick another agent by its full name (`-a media/gpt-image`). The model
can generate media the same way with the `generate` tool, whose `writer`
names one of the agents under `media/` and no other. Agent instructions can include trusted
prompt files using normal js inline directives. The writer receives an ordered
list of picture sources, with local image files attached when its model supports
vision. URL references are listed by URL. Video keyframes are listed and
submitted in timestamp order, with flag order preserved for equal timestamps.
For speech, the input script
stays verbatim and the writer supplies delivery instructions to endpoints that
accept them. Native Grok and ElevenLabs speech take delivery cues in the
script and reject `--enhance` and the writer overrides. For music with
`--lyrics`, the writer's text becomes the song's global style.

### Video jobs and Hugging Face Spaces

```sh
export JS_VIDEO_MODEL=hf.space/multimodalart/minimax-h3
js generate --t2v -p 'A squirrel buries an acorn in fresh snow' --duration 4 --submit-only > shot.id
js generate --resume "$(cat shot.id)" -o shot.mp4

js generate --t2i --space MiniMaxAI/minimax-h3-image -p 'A squirrel at dawn' -o dawn.png
js generate --i2v -m cpa/grok-imagine-video-1.5 --first-frame dawn.png -p 'Slow push in' -o dawn.mp4
```

Normally js prints the accepted ID to stderr, waits, downloads the result and
prints its path. `--submit-only` prints the ID alone on stdout. Resume with the
same endpoint and, for a Space, the same function. For a Space image, include
`--t2i` when resuming and repeat `--count N` for a multi-image job. A resume
only retrieves an existing job. Gradio can expire or consume events, so save
the finished artifact while it is available.

Downloads of image and video artifacts are checked before publication.
Image validation and conversion require Pillow. An image that fails validation
or a response of the wrong media kind leaves an existing output in place.
Artifact downloads from public endpoints connect directly to
checked public addresses on every hop. An endpoint reached on the local
network can also return artifacts on the local network.

Spaces use the Gradio named-argument HTTP API. js reads `HF_TOKEN` or the
active Hugging Face token file so calls can use the account's ZeroGPU quota.
The official `MiniMaxAI/MiniMax-H3-Turbo-Lora` video Space uses `/output_video`.
Its named overrides include `--param-json steps=6` and `--param-json seed=42`.
Other Spaces default to `/generate`. Select a function with `--api-name` and pass
its named inputs with `--param-json`. The H3 image Space takes an ordered
gallery and the H3 video Space above takes first and last frames. Each Space
defines its own function names, inputs, outputs and retention.

### Media endpoints

- OpenAI Images and sd.cpp accept generations and multipart edits under
  `/v1/images`. A ComfyUI bridge exposing these endpoints can use the same
  commands. Grok edits encode image references in JSON. Gemini image models
  on the CPA login use Google's `generateContent`. For a native Google
  endpoint, use a base ending in `/v1beta`. Imagen text-to-image uses
  `:predict` on deployments that serve it.
- Grok video supports submission and retrieval by request ID. Frame anchors,
  reference images, keyframes, audio and clip extension depend on the model.
- OpenAI-compatible speech uses `/audio/speech`. Native Grok uses `/tts` and
  `/tts/voices`. Voxtral uses multipart `/audio/transcriptions`; `--diarize`
  and `--timestamps` preserve the provider's segments in JSON.
- ElevenLabs music, sound effects and speech use a saved login or a model such
  as `elevenlabs/music_v1` with `ELEVENLABS_API_KEY`. For `--lyrics`, js builds
  one section of the requested duration (30 seconds by default). Use
  `--composition-plan FILE` for multiple sections with their own timing.

```sh
js generate --music -m elevenlabs/music_v1 -p 'Brushed jazz trio' --duration 12 --instrumental -o bed.mp3
js generate --tts -m cpa/grok-tts --voice eve -p 'Winter came early.' -o line.mp3
js generate --stt -m mistral/voxtral-mini-latest --audio-file line.mp3 --diarize -o line.json
```

## Scaffolding

```bash
js init                  # this directory becomes a js project
js init --full           # the same, plus README.md, LICENSE and .gitignore
js init agent NAME       # a new agent in the home
js init agent -t shell,kernel,edit:lazy -m MODEL -r high -p "prompt" NAME
js init agent -j '{"agent": "NAME", "tools": ["shell", "fetch:lazy"], "prompt": "..."}'
```

In the js home, in the directory that holds it as `.js` (`~` for `~/.js`), or
with `--home DIR` naming it, `js init` sets up the home instead: it makes the
directories of the layout, a `settings.json` holding only its comment and an
empty `jsrc`, each only where nothing is
there, and copies no stock files. The shipped `defaults/` are read where they
are; a file you put in the home replaces the shipped file of the same relative
path. It never runs `git` there.

```bash
js init                  # make what is missing, replace nothing
js init -b               # move the home to ~/.js-YYYY-MM-DD, then a new, empty home
js init -a [DIR]         # -b, then ~/.js-YYYY-MM-DD.tar.gz, beside the home or in DIR
```

`-b` is a rename: sessions, logs, logins and everything else stay
in the moved home, and a second one the same day gets `-2`, `-3`. `-a` then
runs `tar czvf` on the moved home, in DIR when one is named (it must be a
writable directory outside the home, or nothing moves), and prints
`*** created` with the tarball's path. When tar fails nothing is asked, the
moved home stays and `js init` exits 1. Otherwise it asks
`Delete ~/.js-YYYY-MM-DD? [y/N]`; only `y` or `yes` removes the moved home, and
without a terminal it is kept. `--full` is for a project and is refused in the home; `-b` and
`-a` are for the home and are refused in a project. A project `js init` in your
own home directory, when its `.js` is not the js home, is refused.

`js init` works like `git init`. It runs `git init` when the current directory is
not inside a git repository, then makes `.js/` laid out like the home for what
a project has: a `settings.json` holding only its comment, an empty `jsrc`, the `etc/agents/`, `etc/commands/`,
`lib/skills/` and `bin/` directories, and the links `agents -> etc/agents` and
`skills -> lib/skills`. Each new directory holds an empty `.gitkeep` so a
commit keeps it. Nothing js reads treats a
`.gitkeep` as an agent, skill, command or tool. A new project layer sets
nothing: the home's settings still apply.

`js init --full` also makes a `README.md` titled with the directory name, an MIT
`LICENSE` for the current year and `git config user.name` (the OS user when
that is unset), and a `.gitignore` for secrets (`.env`, `.env.*` but not
`.env.example`), `.js/jsrc.local`, `.js/settings.local.json`, editor and OS files, Python and Node caches,
build output and logs.

`js init agent NAME`, or `js agents new NAME`, makes `etc/agents/NAME/` in the home (`--home` and `JS_HOME`
apply) with the scaffold `agent.yaml` and an empty `01-prompt.md`, so `js -a NAME`
right away runs with the scaffold's tools and no prompt. Flags set agent.yaml
keys over the scaffold's: `-t` the tools, replacing the scaffold's list, in
agent.yaml's grammar on one line, entries separated by commas or spaces
(`-t "*:ban, shell, edit:lazy, tag:web"`; a bare name is `:eager`), `-m` the model, `--fallback`
what the agent goes on with when that fails (again for the next one), `-r` the reasoning effort, and `--max-tokens` the output cap. `--kind KIND`
and `--description TEXT` set the kind and description. `-p TEXT` supplies the
prompt. `-j JSON` takes the
whole order as one object instead of the flags: `agent` the name (or give NAME),
`prompt`, and any agent.yaml key as it is: `tools` is a list of entries, as in
agent.yaml. The result is
checked as agent.yaml is when an agent loads; a bad key or entry makes nothing.
A nested name such as
`meta/child` makes `etc/agents/meta/child/`. It refuses an invalid name or an agent
the home already has. It warns, then goes ahead, when NAME shadows a stock
agent.

In a project, none of the three overwrites anything. A path that is already
there, including a symlink, is left alone, and the output names what was made
and what was left alone. Project init skips the scaffold when `.js` is a
symlink. Running one twice is harmless.

The texts come from `defaults/etc/scaffold/`: `agent.yaml`, `README.md`, `LICENSE` and `gitignore`. Like every stock file, a file at the
same path in the home's `etc/` replaces it, so `~/.js/etc/scaffold/agent.yaml` sets the tools
every new agent starts with. In agent.yaml `${kind}` and `${description}` are
filled in, and `$$` is a `$`.

## Commit Mode

The built-in commit workflow is a shortcut for the prompt-directory commit
agent:

```bash
js --commit
js --commit /path/to/repo
js --commit -p "almost all housekeeping tasks"
git diff --stat | js --commit . -p -
```

Semantics:

- `js --commit` targets the current directory.
- `js --commit <dir>` targets that directory.
- `-p "text"` adds operator context.
- `-p -` reads operator context from stdin.
- It always uses the built-in `util/commit` agent; there is no `--agent`.
- `-m`, `--session`, `--no-save`, `--debug-file`, `--reasoning`, and
  `--max-out` still work.
- It runs on the `commit` role.

The commit agent prompt tells the model to inspect the target repo, group
changes into logical commits, avoid junk, write missing README/CHANGELOG only
when needed, and not push.

## Cleanup

`js cleanup` keeps agent workspaces on a clock. The rules are plain code and call
no model; the stock `util/cleanup` agent runs afterwards only when something needs
reading. It is meant for a daily cron line:

```bash
js cleanup                     # every workspace in CLEANUP_DIRS, else each ~/.js/home/<agent>
js cleanup ~/inbox/agents/claude
js cleanup --dry-run           # say what would happen, change nothing, no model
js cleanup --no-model          # the rules only
0 4 * * *  js cleanup          # crontab
```

`set CLEANUP_DIRS ["~/.js/home/*", "~/inbox/agents/*"]` names the workspaces; `DIR/*`
is each directory in DIR, so each harness directory of `~/inbox/agents` is a
workspace of its own. Each directory at the top of a workspace is one piece of
work, and its age is the time since its newest file was modified (or, while it
is live, arrived: a tree copied in with old times counts from the copy):

| age | stage | example |
|-----|-------|---------|
| under `CLEANUP_ARCHIVE_AGE_MAX` (30 days) | live, untouched | `~/.js/home/ape/repl-2026-11-01-09-30/` |
| 30 days | archived: moved out of the workspace, junk removed | `~/.js/var/archive/home/ape/repl-2026-11-01-09-30/` |
| `CLEANUP_GZIP_AGE_MAX` (60 days) | each file gzipped in place, every name gaining `.gz` (`x.gz` becomes `x.gz.gz`) | `…/repl-2026-11-01-09-30/fa_v2.hip.gz` |
| `CLEANUP_TAR_AGE_MAX` (90 days) | one tar, for good | `~/.js/var/archive/home/ape/repl-2026-11-01-09-30.tar` |

The archive area is outside the workspace, so old work stays out of agents'
context: `~/.js/var/archive/home/<agent>/` for an agent's work directory, beside the session
archive, and `~/.js/var/archive/<path with dashes>/` for any other workspace.

What archiving removes and keeps:

- Text is kept, binary is junk. Cleanup treats files with no NUL byte in the
  first 8 KiB as text. It also keeps UTF-16 or UTF-32 text marked with a
  byte-order mark. Binaries go whatever they are (objects, libraries, programs, renders,
  images, dumps, downloads, data arrays), except `perf.data`, which is left and
  listed.
- `node_modules`, `__pycache__`, virtualenvs, `.triton-cache`, `.cache`, `cache`
  and `target/` beside a `Cargo.toml` go whole.
- A build directory (it holds `CMakeCache.txt`, `CMakeFiles/`, `build.ninja`,
  `config.status` or `meson-info/`) first gives up `CMakeCache.txt`, CMake's
  compiler identification, generated build-info files, `compile_commands.json`,
  ctest's `LastTest.log`, text an agent left in it, and its finished programs
  and shared libraries for the host (not GPU code objects), to `build-kept/` in
  the piece. The rest of it goes, text or not. A directory that also holds
  `CMakeLists.txt`, `configure`, `meson.build` or `.git` is a source tree built
  in place, not a build directory.
- A linked git worktree whose repository is elsewhere is compared with that
  repository. What the repository lacks (commits on no other branch,
  uncommitted changes with binary files whole, untracked text) is written to `<name>-worktree.patch` in
  the piece, then the worktree is retired with `git worktree remove`. Branches are
  never deleted. A clone, a worktree with submodules, or one the rules cannot
  compare keeps its piece live, its build and dependency directories still
  removed; the agent is asked about it once, and again only when it changes.
- Files the workspace's own git repository tracks never move or go.
- Loose files at the top of a workspace go to `loose-<date>/` pieces by the day
  they were last modified, binaries removed.

The archive area holds `INDEX.md`, written from what is there, never compressed,
saying for each piece its stage, where it is, what was removed and kept, and its
files one by one, so that an agent finds a result inside a tar without opening
it. The workspace's own `INDEX.md` gets a section, between `<!-- cleanup index -->`
and `<!-- /cleanup index -->`, listing what is live and where older work went;
the rest of that file is left as written. Every deletion and move of every run is
one line of `~/.js/var/archive/cleanup.log`: date, what happened, the path, where it
went, the rule.

A run with nothing due changes nothing and calls no model; a dry run over 8 GB in
four workspaces takes about a second. An interrupted run leaves each piece whole
in one stage or the other, and the next run finishes or undoes the change. One
run at a time works on an archive area: a second one, while the first holds
it, says so and leaves it alone.

The agent runs when an archived piece has no description yet, or a checkout was
left. It runs as `js -C WORKSPACE -a cleanup`, kept in the workspace, with the
archive area and the log shown read-write, the repositories of left checkouts
read-only and their `.git/worktrees` read-write, and nothing else of the home. It
writes `descriptions/<piece>.md` in the archive area, which the index takes in.
When it cannot run, the rules' work stands and the descriptions wait for the next
run. `js -a cleanup` is the same agent as a conversation.

## Prompt-Directory Agents

Use `/` between directory names to select a nested agent. For example,
both of these agents can live under `~/.js/etc/agents/meta/`.

```text
~/.js/etc/agents/meta/
├── 01-prompt.md
├── agent.yaml
└── workflow-creator/
    ├── 01-prompt.md
    └── agent.yaml
```

`js -a meta` loads the parent. `js -a meta/workflow-creator` loads the
child. Each uses the prompt files and `agent.yaml` directly in its own
directory. js recognizes a nested agent by its `agent.yaml` or an agent
file such as `01-prompt.md`. Intermediate directories can group children
at any depth. A top-level directory with no agent file of its own that only
groups agents, such as `benchmarks/` holding `benchmarks/web-art`, is a
namespace and not an agent itself. A symlinked directory is read like a real one: a symlinked
group lists the agents beneath it, and a nested symlink is an agent only
when its target holds agent files. Discovery skips known network mounts at
every depth. Top-level links into those mounts still appear by name.

js looks up each full agent name in stock `defaults/etc/agents/`, home `etc/agents/`,
and project `.js/etc/agents/`. The nearest matching agent supplies all its files.

Where an agent sits decides who may run it. The `task` tool runs only the
agents under a `subagents/` directory (stock `defaults/etc/agents/subagents/`, or
`etc/agents/subagents/` in the home or a project) and refuses any other; its
description lists them. `media/` holds the prompt writers only `js
generate` and the `generate` tool run, and `util/` the agents js commands run
by name (`util/commit`, `util/cleanup`, `util/swarm-watcher`). Every other
agent is yours to run with `-a`, `/agent` or `--bench`; no agent is a tool.

`js --list-agents` is the agent catalog: every agent across those layers, grouped
by namespace, with its kind, its layer, what it is for and whether it works.
Under an agent that does not work, each `!` line is a reason: an empty
directory, no prompt (naming the `.md` files js does not read), a symlink to
nothing, files that do not load, a pinned model that is not logged in or that
its provider does not list (from the cached lists `js --list-models` shows), a
or a `tools:` entry that selects nothing. A `?` line is what could not be checked. A kind
in parentheses comes from the agent's benchmark files, not its agent.yaml.
`--json` gives the same as `{"agents": [...]}`, each with `name`, `namespace`,
`layer`, `path`, `description`, `kind`, `kind_declared`, `model`, `tools`,
`healthy`, `problems` (`code` and `detail`) and `notes`. `js --verify` reports
the same problems as errors.

```bash
js --list-agents subagent,healthy   # what to delegate to
js --list-agents unhealthy          # what is broken, and why
js --list-agents benchmarks/        # one namespace and those below it
js --list-agents 'troop-*' --json
js agents show NAME          # one agent: its files, model, tools and problems
```

The filter is comma-separated terms: a kind (`subagent`, `chat`, `benchmark`,
`stage`, or `none` for an agent with no kind), `healthy` or `unhealthy`, `NS/`
for a namespace, or a glob over names. Terms of one sort are alternatives; an
agent must pass every sort named. A filter nothing matches exits 1.

Within an agent, `*-prompt.md` and `*-env.md` files concatenate in filename
order. `NN-user.md` and `NN-agent.md` seed exchanges; a user file whose last
line is `%%PASS%%`, `%%LOOP%%` or `%%HALT%%` is a control step
(technical-guide, "Control words"). `agent.yaml` says what the agent is
for and selects tools, model, effort and sampling.

```yaml
description: Reviews a diff for bugs and returns findings with file and line.
kind: subagent   # subagent, chat, benchmark or stage
tools:
  - read:eager
  - write:eager
  - fs_search:eager
  - edit:eager
  - task:lazy
```

Each entry is `NAME` or `NAME:modifier`: `eager` publishes the tool from the
first call, `lazy` puts it in the `tool_discovery` catalog, `ban` removes it,
and a bare `NAME` is `NAME:eager`. Names can be globs (`"*:ban"`,
`terminal_*:lazy`) and `tag:NAME` pulls in a tag from `~/.js/tools.yaml`. A tool no
entry matches is not available; no entries means the model gets no tools.
`/tools rules` shows the resolved table. The same entries are what
`js --tools LIST` (replacing the agent's list for one run), `js init agent -t`
and `/tools session` take.

The tools of the `MCP_SERVERS` servers are the other way round: every agent
with a tool list can load all of them through `tool_discovery`, whether or
not its list names MCP, and the list turns them off with a ban. `mcp:ban`
bans every server (and the `mcp_*` resource and prompt controls),
`github:ban` the whole of server `github`, `github__create_issue:ban` one tool of
it, and `github__*:ban` is a glob over them. `"*:ban"` bans them too, so
`js --tools "*:ban, jev"` is `jev` alone, while `js --tools jev` is `jev`
with every server's tools behind `tool_discovery`. Naming a server or tool
`eager` or `lazy` lets it past a broader ban: `[mcp:ban, github:lazy]` is
`github` alone. `--no-mcp` turns the servers off for a whole run, its
subagents included.

Each server's `load` in `MCP_SERVERS` says how its tools reach every agent:
`"lazy"` (the default) behind `tool_discovery`, `"eager"` on the agent's
tools from the first turn (js connects to it as the run starts), `"off"`
nowhere, never started:

```text
set MCP_SERVERS {"notebooklm": {"command": "notebooklm-mcp"}, "cua": {"command": "cua-desktop", "args": ["mcp"], "load": "off"}}
```

An agent's list makes a server or one of its tools eager or lazy for
itself by naming it: `notebooklm:eager` (or a bare `notebooklm`),
`github__create_issue:eager`, `github:lazy`. `/tools` lists the servers the model
has, each `eager` or `lazy`.
Details: [tool-system.md](tool-system.md).

A new chat without `--agent` uses the `DEFAULT_AGENT` setting:
`"DEFAULT_AGENT": "slim"` in `~/.js/settings.json` or a project
`.js/settings.json`, or `JS_DEFAULT_AGENT=slim`. The built-in value is
`defaultagent`.

## Shell Expectations

The `shell` tool runs commands with the `SHELL_PROGRAM` setting:

`bash -lc` by default, a login shell, so PATH holds what the profile puts
there (ROCm, nix, pnpm), with js's managed `tools/bin` still first.
`set SHELL_PROGRAM zsh` runs `zsh -l -o nonomatch -c`; any other program
(such as `sh`) runs with `-c`. A name is looked up on PATH; a path is used as
given. A pipeline exits with its last stage, as in a terminal.

The Python harness does not itself require `fzf` or `bat`. `fs_search` invokes the
`tools/bin/rg` installed by `install.sh`, falling back to `rg` on PATH
when that binary is missing and `TOOL_BINARY_PATH_FALLBACK` is on (the default),
and reports a plain ERROR when neither is present. Agents can still call `rg`, `fzf`, or `bat` through `shell` when those
programs are installed and useful.

Use the `cwd` argument to the `shell` tool instead of embedding `cd` in the
command string.

## Sessions And Memory

Saved sessions are filed by the project js started in:

```text
~/.js/var/sessions/<project>/<session>/session.jsonl   the record
~/.js/var/sessions/<project>/<session>/session.txt     a readable transcript
~/.js/var/sessions/<project>/<session>/agents/         its subagent runs
```

`<project>` is the project root (the nearest `.git`), else the start
directory, as an absolute path with `/` and `_` replaced by `-`. Use
`--session NAME` to continue a saved session from any directory, and `/name
<text>` to title one. `js session` lists your chats and says how many empty,
very short, subagent and script ones it left out; `js session WORD...` looks
at every chat. A bare `js --session`, `js session search`, or `/session` in the REPL, opens
the session picker: every session, the one last written to first, with search. See [configuration-and-sessions.md](configuration-and-sessions.md).

The memory layer is append-only JSONL plus control marks:

- `session_reset`: future loads ignore earlier messages in that file.
- `rollback_to:N`: future loads truncate the loaded message list to `N`; with
  `:K` after it, the list from before the last `K` compactions.
- `compaction:{...}`: future loads rebuild context as the unchanged system
  prompt, one `<compaction-summary>` user message, and a safe recent tail.
- `agent:{...}`: the chat is another agent's from here on; future loads drop the
  signed reasoning before it.

Use `/compact [focus]` in the REPL or `js --compact <session>` offline to append
a compaction mark without rewriting the JSONL file. In the REPL, `/compact`
acts on the focused chat. An idle worker can compact its own saved chat while
the main chat is running. The worker uses its own compaction settings and
model. Prompts typed while it compacts wait, then continue from the summary
if compaction succeeded. A worker without a saved chat has nothing to compact.
`/compact -m <model>` picks a summarizer for that one compaction instead of
`COMPACTION_EXTERNAL_MODEL`.
Automatic cache-aware compaction is controlled by `COMPACTION_AUTO` and the
other `COMPACTION_*` settings (`/set compaction` lists them), in the
`compaction` tab of `~/.js/settings.json` or a project `.js/settings.json`.
