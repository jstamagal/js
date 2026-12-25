# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

- **`just install` downloads js's Rust programs instead of compiling them**, on x86_64 and aarch64 with glibc 2.28 or newer. It compiles them only when there is no download for this `rust/`, installs Rust only then, and no longer stops where there is no Rust.
- **js works where its Rust programs cannot be had.** `read`, `write` and `edit`, the session picker with `js session`, and the terminal tool then run in plain Python.
  - The file tools give the same answers. The picker finds and opens the same chats, without `s`, `v`, `i` and the line a search found.
  - A terminal has no mouse, no recording and no `screenshot`; those say that they need `just install`.
- **The first window after an install or update starts as fast as any other**, and so does the first turn: `just install` does the compiling they had to do. On an emulated Raspberry Pi 3 it is about 2 seconds to the prompt after an update instead of 14. The update itself takes a little longer.
- **`just install` compiles js's Rust programs on a board with 1 GB of memory**, such as a Raspberry Pi 3. That takes about an hour there, once for each version of those programs, and nearly all of the memory: close other programs first.
- **`--leg 100k` is the largest prompt a request may have**, those of subagents, compactions and titles included. Near it the chat is compacted and the work goes on, so a long job can run on a model that is cheap only up to a size.
- **The agent sees its `--cap`.** It reads what is left after each step, and once that it should come to an end when the cap is nearly spent. The rest of `--cap` is as it was.
- **A key for a server you set goes to no other.** With no `PROVIDER` and no `BASE_URL` set, an `API_KEY` or `JS_API_KEY` still goes along with whichever model you name.
  - A project whose settings or `.env` name another provider or address than your home gets that one, with its own key. Before, js could go on to the home's provider, or send one server's key to the other.
  - An address set over the `PROVIDER` of another file, with `-u URL` or with `/set BASE_URL` gets no key of that login, unless it is on the login's own server, nor an `API_KEY` meant for another one. `PROVIDER` and `BASE_URL` set in one place still send the login's key to that address, and a `-u URL` without a key takes `JS_API_KEY`, else an `API_KEY` set with no `PROVIDER` or `BASE_URL`.
  - A redirect to another server takes no key and none of the login's headers along.
  - js generate and js web keep to the same.
- **DeepSeek's own address gets `max_reasoning_tokens` under any model name**, also with no `PROVIDER` set. Before, js then sent it only when the model's name had `deepseek` in it, which still counts.

- **Esc, Ctrl-C and Ctrl-D do what they do in Claude Code.**
  - Esc or Ctrl-C stops the whole turn at once, with the command it runs, and the model is told with your next message. A turn that had shown nothing yet is taken back: its message is in the input line again.
  - Esc twice clears the text in the input line; on an empty line it lists your messages, to go back to one.
  - Ctrl-C clears the text; twice on an empty line it quits, as Ctrl-D twice does. The second press counts for 0.8 seconds (`EXIT_ARM_TIMEOUT`, which was 2), and the row under the input says so for as long.
  - Quitting asks first while a subagent, a command, a terminal or a kernel cell still runs.

- **Under `js -C DIR` a write that would be lost fails.** `echo hi > ~/notes.txt` said it went well, and the file was gone with its command. It now says `Permission denied`, in the shell, a kernel cell and a terminal alike. Programs still write their caches and state (`~/.cache`, `~/.config`, `~/.npm`, `~/.cargo` and the like) for as long as a command runs.
- **Under `js -C DIR` nothing a command started outlives js**, also what moved to a session of its own (`setsid`, a server that went into the background), and also when js itself is killed. Without `-C` such a program stays, as before.
- **`js -C` holds in more places.**
  - With your home on `PATH`, a command could list it. A command could also rename a folder above a hidden path such as `~/.config/gh`, and the next command could read it.
  - A command sees and stops only the processes of its own jail, and cannot read the keys in your kernel keyring.
  - js runs no program of its own from a `PATH` folder inside DIR, where an agent can have put a `git`. Your editor, `/exec`, hooks and `COPY_COMMAND` still find theirs there, after all other folders.
  - `/jail add` of a link inside DIR shows what the link led to at that moment.
  - A tool gets the value of DIR's `.env` over the same name in a `.env` above it.
- **js in the browser: `js web`.** It prints an address and shows every chat of every folder, with search, subagents, diffs, questions, cost and a stop button. A message sent while js works steers it. Alone it answers only you on this machine. `js web --lan` also answers the computers and phones of your home network, without a login: anybody on that network can run commands here while it runs. The port is `WEB_PORT` (7457). Four themes come with it, and your own go in `~/.js/etc/web/`.

- **A closed terminal or a kill loses no message and no answer.** When the terminal closed, or js got SIGTERM, `/quit` or `^D` before the model had begun its answer, your message, or a finished subagent's result, was taken out of the chat; it stays now. What the model had said so far is saved before the `on turn_end` commands run: with one that took over 10 seconds, a killed `js -p` lost it.

- **The numbers js shows are the ones the provider counted.** Tokens per second are the output over the time it came in, no longer over reading the prompt and waiting too, and are left out for a reply too short or too sudden to tell. A reply you stop, or one that breaks off, is a call in the chat's cost (`$0.0110+`: the `+` says more was spent than has a price); so are the pictures, sounds and videos the `generate` tool makes. Cache writes kept for an hour or longer cost what they cost, xAI's and OpenAI's tokens are counted whole, and what nobody counted shows as `—`, not 0.

- **To change in your scripts:** in `--json`, `--stats-json` and `--stats-csv` a number nobody said is `null` (empty in CSV): `cost` without a price, `tok_per_s` of a short reply, tokens a provider did not report.

- **`/on` reacts to certain words and runs several commands.** A quoted pattern after the event picks it by its text (`*` any text, `?` one character), and a `{ }` block in the jsrc holds one command a line, with no semicolons:

  ```text
  on ^error "*content*filter*" {
      xecho -b the provider refused that
      rewind 1
      say Stop here and tell me what you were about to do.
  }
  ```

  When several patterns fit, only the closest runs. `error` now comes for whatever ends a turn, also when a content filter stops the reply, and `^error` keeps back js's own line. A handler that said something waits until a turn has ended well before it runs again, so it cannot go round for ever. A handler's command no longer holds up typing, and Ctrl-C ends it.

- **`/say TEXT` sends your message, `/echo TEXT` prints a line the model does not see**, `/xecho` the same with ircII's flags (`-b` banner, `-w` window, `-e` seconds): typed, in the jsrc and in `/on`.

- **The Python kernel is written new, and the model sees the pictures a cell shows**: a matplotlib figure, a PIL image, `display(...)`, the bytes of an image file. A model that takes no pictures is told so and gets the file's name. Tools, settings and saved functions keep their names. The kernel ends with js, also when js is killed with `kill -9`; what a cell started with `nohup` or `setsid` stays. The `kernel` extra needs IPython alone; ipykernel, pyzmq, tornado and eleven more packages are gone.
- **In an editor, a prompt sent while a command or a cell runs is answered at once**, and `/stats` and js's other commands leave the command alone.
- **`js -p "/skill NAME ..."` and `js -p "/COMMAND ..."` send the skill's or the command file's text**, as the REPL does; js sent the line itself. They work in a subagent's window too.
- **The prompt history keeps no key**: a command with a key, a login's header or a password in a URL is left out, whatever the command. Long model names, folders and digests stay.
- `/exec` shows a command's output without its escape sequences, `/jail drop` reads `PATH:rw` as `/jail add` does, `-u` takes a key of 32 hex digits, and `SUBAGENT_DEPTH_MAX` refuses 0, which meant 2. `logins.toml` may be a link.
- **`read`, `write` and `edit` are Pi 1.11.0's, in Rust**, and replace js's `read`, `write` and `patch`, and `pi_read`, `pi_write` and `pi_edit`. In your agent.yaml files `patch` and `pi_edit` become `edit`, `pi_read` becomes `read`, `pi_write` becomes `write`.
  - A long file comes in pages, and the line at a page's end names the `offset` that goes on exactly there, for one read and for many at once. No page is cut a second time.
  - A file the model never read may be written. One that changed since it was read is still refused once, with what changed; an edit whose own text is long and there exactly goes through.
  - A file keeps its line endings and its BOM. A text file named `.png` or `.db` reads as text.
  - Gone: `FILE_REQUIRE_READ`, `READ_BYTES_MAX`, `READ_DEDUPLICATE`, `WRITE_REQUIRE_OVERWRITE`, `HELD_WRITE_MIN` and `HELD_TTL`, with byte ranges, `append`, `replace_all`, `expected_hash` and held content.
- **`fallback:` in an agent.yaml is what the agent goes on with when its model fails**: one model or a list, by the rules and with the line of a role's `fallback`. It takes the place of `secondary_model:`, which did nothing, and `js init agent --fallback` that of `--secondary-model`. Rename the key in your agent.yaml files.
- **A line about Ctrl-V in `~/.js/etc/keybindings` counts.** `PASTE_IMAGE_KEY` held the key over any `bind` or `unbind` there.
- **`--pi`, `--pi-strict` and the tool `pi_bash` are gone.** `shell` is the tool for commands.
- **js's Rust parts are in `tools/bin` with its other tools**, each under the name of its source, so installs beside each other run their own. When one is missing, js says what to run. A wheel carries them.
- **`grok_search` works through any login that lists `GROK_SEARCH_MODEL`**, not only one named `cpa`; when none does, js says so once as it starts, for a model that you set. The model is `grok-4.7`, so with a login that lists it there is nothing to set. xAI's own paid API is asked only for a model you write as `xai/MODEL`. When that is the only login you have for it, the line at the start says so: `xAI's own API is asked only for a model written xai/MODEL`. Its errors name what broke: the proxy, the Grok login or the model.
- **`docs_search` is now `context7`**: change it in your agent.yaml files. It finds a library by its whole id too, like `vercel/next.js`.
- **`terminal_session` and `terminal_snapshot` are now one tool, `ptyd`**: change them in your agent.yaml files.
  - With an MCP server called `ptyd`, `ptyd` in a tool list now means js's own tool; the server is `ptyd__*` there.
  - Its screenshots are beside the session's recording, so two agents' sessions of one name no longer share files.
  - `/jobs` lists the programs in the agent's terminals, and `/cancel NAME` stops one.
  - What is wrong in an agent's tool list is said in the window too; its screen covered that before.
- With no model set, js says so as it starts, and how to pick one.
- The login screen keeps a finished model list that came while another tab was open.
- **What you type in a subagent's window stays with that subagent.** When the main agent killed it, your unsent lines landed in what you were typing to the main agent; they come back in the subagent's window. A line typed while the main agent's own message to it waited started a second run that failed without a word. `/model` and `/set EFFORT` typed there reach its next request, also after the window was closed and opened again, and a typed line that fails says why. A subagent's lines no longer land in the middle of the main agent's sentence under `js -p --debug`.
- **A swarm agent hears its own subagents**: their questions and their results, and those still running when it ends are stopped.
- **A restarted subagent that has ended is not listed as interrupted again** at every resume.

- **`js --compact` on a chat that is open in another js is refused at once**, with exit 2 and the process that holds it. `js -p` on such a chat answers on a copy that is not saved, as before.

- **Nothing a chat's file loses goes unsaid.** When the file is deleted or cut while js has the chat open, js writes the messages back and says so. A line that cannot be read is named when the chat opens. A failed cache refresh that you have to put right is said too.

- **A window that stays open for days holds less memory.** What you can unfold is read from the chat's file when you unfold it, and a finished subagent keeps only what its next line needs. `/rewind` in a subagent's window goes on from the shorter chat.

- **Fixed in chats:** a compaction whose summary was only blank headings no longer replaces the chat. On btrfs two js could open one chat and lose turns. A fork no longer brings back messages that were rolled back or reset. A tool call without arguments is no longer lost on some servers, and chats with servers that number tool calls from 0 in each reply no longer stop. `/new` keeps `--lock`. `--session PROJECT/CHAT` no longer opens another project's chat. A cleared tool result keeps its command in the chat's text, and an MCP result cut twice names the right file.

- **Fixed for models and logins:** Claude 4.7 and later are no longer sent sampling settings they refuse, and with effort `off` Haiku 5.5 does not think. An Anthropic login lists all its models. A saved login uses the context window its server states. Calls through a cliproxyapi login show their cost. `--models-edit` counts while it fetches, and `--list-models --json` lists the other logins when one is down.

- **Fixed in `js --commit`:** a later hunk of a file is staged at the right place, and the repository's hooks see the files they would see in a commit by hand.

- **Also fixed:** a `tool_call` hook whose shell could not start no longer lets the call through. `/jail drop` stops terminals and MCP servers that still see the path. Tokens in an MCP server's arguments and URL are masked in its results. The board shows files that were moved in with an old date. `/agents open tN` finds the window of a single subagent. A stop or cancel to a swarm agent goes out at once. Open windows survive a deleted theme file. `/save` after `/set MODEL` and `/model` writes the model the chat is on. With `COPY_COMMAND` set, a mouse selection reaches the middle button too.

- **An install that stops half way says which js runs now and how to go on.** ^C stops it at every step, a dead network after 15 seconds. An `etc/auth/.env` js may not read, or settings that do not load, are one line and no longer end it.

- **`/rewind` takes the chat back to before your last message**, `/rewind 3` to before the third-last, also past a compaction. The message returns to the input line with its pastes and pictures, to edit and send again. `/rewind tool` drops only the last tool call. The session file keeps everything, files stay as they are, and what stays in the chat is sent as it was, so the provider's cache still holds. It works in a subagent's window, in an editor, and after a failed turn as `/on error rewind 1`.

- **js reads what the server says when a model request fails**, and tries again, goes on to the role's next model, or stops. An empty credit balance on a 400 or a used-up daily limit takes the next model at once; an overloaded server is tried again. One line says it, once: the model, the server's own words and what js does. `js generate` and `js commit` do the same with a role's models. The phrase lists are from Hermes Agent by Nous Research (MIT).

- **A Claude, Codex or Antigravity login that is rate limited is not asked again until your next message**: no retry, no other model on that login, no title, subagent or later run of `--loop`. js sent it up to three more requests, which can cost the account.

- **A reply cut off by its output cap is kept when the larger request fails.** It was gone.

- **Text pasted or typed over a slow line arrives whole.** A paste that came in pieces was read as keys: a ^C in it acted, and colours in it covered the screen with an error. When the terminal was slow to say its background colour, that answer stood in the input line, so `/agent foo` went to the model as a message. js no longer waits for it at the start.

- **A picker or an editor that is open ends with js.** With one open SIGTERM took 10 seconds and js was then killed, and so did a closed terminal with the session picker open; under `nohup` js and the picker stayed behind for good.

- **A terminal of 3 columns no longer shows an error in place of the completion menu.**

- **`jswarm` ends as on ^C when its terminal closes or it gets SIGTERM**: every chat saved, exit 130. The commands its agents were running went on after a closed terminal. `nohup jswarm` runs on.

- **An MCP server that will not stop ends with `js -p`** also when ^C comes twice; it was left running.

- **js runs with stdin, stdout or stderr closed.** `js -p hi <&-` ended in a traceback.

- **A stuck js that is killed gives the terminal back whole.** The shell after it showed nothing of what you typed.

- **A command in the jail cannot reach out of it through the next one.** Under `js -C`, a command could change the folder js keeps for the jail so that the command after it could read and write anywhere you can. Update js wherever you use `-C`.

- **A very long chat opens and answers with a third to half of the work.** A chat of 17 MB opened by name took 6.7 billion CPU instructions to its answer and takes 2.0, or 3.9 instead of 12.9 when it has to be compacted first; its first message in the REPL takes a sixth, and each one after it a third to a half. Its file no longer grows by the tool results a compaction is about to drop, and a tool call that was cleared keeps its command and size in `session.txt`.

- **js takes far less of the processor.** Measured in instructions, the REPL costs 70% less, building a prompt 60% less, subagents 52%, tools 47% and shell commands 39%. A js at rest takes a third of what it did, and in a very long chat the first message goes out after 0.2 seconds instead of 2.

- **The window stays alive while an `on` handler's command runs.** A hook of two seconds froze typing for two seconds; keys show at once now, and Esc stops the command.

- **A big paste and Tab in a big folder no longer hang the input line.** 10 MB took 23 seconds to paste, now under one; Tab in a folder of 300 files on a slow disk took 12, now a blink.

- **A usage error exits 2 under `--json` too.** With `-u`, a wrong `--extra` gave 1 there, and 2 without `--json`.

- **`js auth login` opens although a role names a provider that cannot be.** An entry such as `bad!/x` in `MODEL_ROLES` or `MODEL` ended it in a traceback; the screen now says which role is wrong and why.

- **A `kill` (SIGTERM) stops what js started.** The REPL died at once and left the commands of `/exec` and of tools running; it now ends as `/quit` does, with status 143. `js --loop` left its run behind, also when its terminal closed; it ends it now, with 130 as `js -p`. A js that is stuck is killed after 10 seconds.

- **`js auth login` saves no model whose provider name cannot be.** One such as `bad!/x`, typed in the model picker, was written to the settings file, and neither the screen nor a run started after that.

- **`js auth login`: the Roles tab survives a reset of all roles.** With the fallbacks of one open, `^R` on the setting left its list open over nothing, and going back there blanked the screen.

- **A query in a base URL stays at the end of what js asks the server.** The model list and the context window and vision probes put their path after it, so a server behind `?key=...` told js nothing.

- **A failure over ACP and in `--json-stream` is told whole.** Of an error with several lines, such as a broken `agent.yaml`, only the last one arrived, which was a lone `^`.

- **`/agent prompt` prints the prompt of the window it is typed in.** In a subagent's window it printed the main agent's; in a window with no chat yet it says so.

- **Alt with a scroll key scrolls while the agents pane has the focus.** It acted as Esc and left the pane.

- **The kernel namespace stays current when an annotation names nothing.** From Python 3.14 on, one `def f(x: Foo)` with no `Foo` kept every later definition out of what the model is told.

- **A run that ends no longer announces retries that never come.** Workers still waiting on their model were told "Retry 1/3 ... Connection error" on the way out, though nothing had failed.

- **A SIGINT sent to `jswarm` alone ends the run.** It stopped only on a ^C typed in its terminal, which reaches its runner too; after `kill -INT` the agents worked on.

- **`js -p` stops what it started when its terminal closes.** Its commands ran on and its room on the board stayed; it ends as on ^C now, chat saved. `nohup js -p` runs on.

- **What `/exec` started ends with js.** It went on after the terminal had closed or its window was killed, and `/quit` waited for it, up to `EXEC_TIMEOUT`. A terminal that closes now ends the REPL as `/quit` does, so a running tool's command stops too. At its timeout a command is killed with what moved to a process group of its own (`timeout`).

- **Tab after `/agent ` and `/model ` offers names.** The agents of this directory, and provider/model from the model lists your logins have; `js -a` and `js -m` completed them in the shell already.

- **The input line stays when many windows share the screen.** With the board panel or the agents pane showing, enough `/window new` left no room for the input line and the status bar, and both disappeared.

- **No key is lost while `/demo` draws.** One typed then could land in one of the demo's sample screens instead of the input line.

- **JS Mark has a baseline for each CPU, and `just jsmark` runs on the freer of your machines.** 100 is js at 0d9fbf24 on the CPU the run is on. A run says how much of the machine other programs took and is marked noisy over 10%; a run of every mark adds its line to `bench/jsmark/scores.md`. The other machines go in `~/.config/jsmark/machines.toml`. `--counts FILE` writes the instructions each case took, which other programs hardly change, and `bench/jsmark/counts.py A B` compares two such files.

- **`/agent NAME` changes the agent in the middle of a chat.** The conversation goes on in its window with NAME's system prompt and tools, in window 1 and in a subagent's window. It used to start a new one and move the old one to another slot; for a new chat, type `/new` first. The chat keeps the model and effort it has, until you name others. A chat with nothing in it yet takes NAME's own. `js --agent NAME --session CHAT` and the agent picker of an editor do the same. An agent with benchmark files still gets a window of its own.

- **A saved chat knows its agent.** `js --session NAME` opens it with the agent it had last, not with the default one. `js --agent OTHER --session NAME` hands it to OTHER for good, with OTHER's system prompt, on the model and effort the chat has; it sent the old agent's prompt with the new one's tools. `js --agent NAME --last` opens the last chat that is NAME's now. A chat whose agent is gone opens on the default agent, and a line names the missing one.

- **`/save` writes an `OUTPUT_TOKENS_MAX` you set to the agent's own `max_tokens`.** It took your number for the agent's and left it out.

- **`just install` compiles js's Rust programs once per source and downloads only what is missing.** After a pull that changed only Python it takes about two seconds, without network or compiler, and it says in plain English what happened and what to type.

- **js never goes to a maker's own paid API by itself**, not for a short name like `sonnet` in a role, `MODEL`, an agent.yaml or the task tool, and not when your other logins cannot be reached: only for a name that says so (`anthropic/…`), one you type for this run (`-m`, `/model`), a chat that is on it already, or when it is your only login.

- **A model name goes out as typed to a server you named** with `-u`, `BASE_URL` or `PROVIDER`: with `"BASE_URL": "http://box:8080/v1"`, `js -m qwen` asks for `qwen`.

- **`js -C DIR` starts when `AGENTS.md`, an agent or `.env` is a link out of DIR.** One line says what was left out and that `JAIL_BIND` lets it in.

- **`js -C DIR`: a large download that is saved uses several connections again** and goes on where it stopped.

- **`js -p` begins with the model it runs on and its effort.** The `js_session` line shows only to programs. Every Continue and Resume line names the model or its role, except for a benchmark run over several agents.

- **`js agents` lists the agents, `js agents show NAME` shows one, `js agents new NAME` makes one, as `js init agent NAME` does. `js session` lists the saved chats, with `search`, `show` and `rename`.**

- **A benchmark suite in a window ends with the REPL**, also when the window is closed or js is killed. A key, URL or provider set while `/model NAME` still reads a model list no longer drops the name.

- **A short name is enough for a model: `js -m opus`, `-m sol`, `-m "glm flash"`.** It runs the newest model of that name your logins have, wherever a model's name goes: `/model opus`, `JS_MODEL`, `MODEL`, an agent.yaml, the task tool, inside `MODEL_ROLES`. `js --list-models names` shows what each means now and what comes next; `"MODEL_ROLES": {"opus": "cpa/claude-opus-5-5"}` pins one. A chat stays on the model it found until you ask for the name again. With no such model js says so and stops, never on your default model instead.

- **js ships no model: you name yours, by role.** A role is a main model, fallbacks in order, as many as you like, and an effort: `"tiny": {"model": "cpa/gpt-6-luna", "fallback": ["claude-haiku >= 5.5"], "effort": "low"}` in `MODEL_ROLES`, or `"tiny": "cpa/gpt-6-luna"`. Its name works wherever a model's does: `js -m tiny -p "say hi"`, `/model tiny`, `JS_MODEL`, `model:` in an agent.yaml, the task tool. `MODEL` is now the role `default`; a plain model there still works, without fallbacks. With nothing set a prompt says `model: none is set; run js --login`, and chats get no title. `js --login` shows each role's main model and fallbacks: Enter sets the first, `f` opens the rest, and the first login you save offers to fill `default`.

- **When a model fails for good, js goes on with the next one of its role**: at once when it has no credit, no valid key or does not exist, else after the retries, in the main chat and in subagents too. One line says what failed, why, and what runs now, and the role stays there for the rest of the run.

- **To change in your settings:** a list as a role's value (`"tiny": [a, b]`) is refused; write `{"model": a, "fallback": [b]}`. An empty `GROK_SEARCH_MODEL` turns `grok_search` off. `js --commit` runs on the role `commit`, else `smol`, else `default`. `js auth login --non-interactive` sets a default model only with `--default-model`.

- **What Claude says before a tool call is shown.** Newer models send a longer remark as a thinking block that sums it up, and js took it for reasoning: with reasoning hidden, minutes went by without a word. It is the agent's own words now, in place, on the screen, in subagent windows, in `js -p` (on stderr) and `--json-stream`, in `session.txt`, for `/copy` and in a resumed chat, and still goes back to the provider as it came.

- **js has one look, and `/debug` shows everything.** The display levels are gone. What you see is what the agent says and one dim row that counts its tool calls between two things it says: `read 3 files, edited 2 files +12 −3, ran 4 commands · 1 failed`. A call that failed has its command and the end of its error under it, a command that runs for more than a second its last lines, a subagent one row that changes when it ends. Reasoning is hidden. Ctrl-O opens the row, or an answer, whole, reasoning included, also in a resumed chat. `--debug` at the start, or `/debug` while js runs, shows it all as it happens: every call whole, the reasoning, every request with its speed. `js -p` has the same two looks, on stderr; its answer alone is on stdout, unless `--debug` streams everything there. `-d` is ignored. The start is one line, code has no rules around it and inline code no padding, and links and code are drawn in colours that read on a dark and on a light terminal, the bar's too in the light themes. A resumed chat leaves out the reminders js wrote itself, and `/new` no longer calls its new chat an empty session.

- **These settings are gone:** `TOOLS_DISPLAY`, `TOOLS_QUIET`, `TOOLS_PREVIEW_LINES`, `REASONING_DISPLAY`, `NET_DISPLAY`, `SHELL_QUIET`, `ARGUMENT_CHARACTERS_MAX`, `TRACE`, `KERNEL_VERBOSITY` and `KERNEL_LINES_MAX`, and the `verbosity` parameter of the `kernel` and `toolbox` tools. `DEBUG` (off) is what `/debug` sets.

- **A failed request is said once.** The REPL printed it twice, with and without `***`.

- **A name js does not know in a `settings.json` costs only itself.** js left the whole file out; now it says which name it ignored, and uses the rest.

- **The board panel has one row a subagent**, its newest note, in white on teal, and the row goes once the subagent has ended and the main agent has its result. `COLOR_BOARD_BACKGROUND` and `COLOR_BOARD_TEXT` change it.

- **Tokens per second count the time the model wrote**, from its first token to its last, reasoning and tool calls included. The wait for the first token was in it, so a slow start read as a slow model. A reply that comes in one piece counts for none.

- **A turn does not wait for the disk.** The chat is written at once and synced in the background; a sync that failed is reported at the next save.

- **A prompt over 100k tokens is charged at its long-prompt price** where the model has one. The price list has them under a new key, which js did not read.

- **The mouse wheel scrolls the REPL**, whichever window or pane it is over, and no longer walks your prompt history. Drag to select: letting go copies the text without js's margins, frames and line breaks; two clicks copy a word, three a line. Shift keeps the terminal's own selection. With no clipboard program `/copy` and the mouse copy through the terminal (OSC 52). Tabs in code show as space, not `^I`.

- **A chat with tool calls works on an OpenAI Responses login whose server stores nothing**, such as a ChatGPT login behind a proxy. js named its earlier calls by id and the second request died with `Item with id 'fc_…' not found`, reported as a missing model. It now sends them whole, with their encrypted reasoning.

- **A `js/` folder in the directory js works in is never taken for js itself.** `jswarm`, `--loop`, a chat opened from the REPL's picker and `js cleanup` started js there with `python -m js`, which imports from the working directory first: a package a swarm left in it ran outside the jail. The helper command `js --commit` gives its agent names js's own Python, so it also works where `python` has no js.

- **git that js runs itself stays in a jail.** A repository's own files can name commands for git to run (a hook, `core.fsmonitor`, a filter), and an agent under `js -C` or in a swarm can write them. js ran git on the host in such a directory: the swarm watcher's look, the check for a tracked `.isolate`, also on Tab, `js --commit`'s snapshot and survey, `js cleanup`, `js init` and the git lines of an agent's environment. `git commit` itself in `js --commit` still runs your hooks and your signing key.

- **Four subagents in place of fifteen: `look`, `do`, `check` and `custom`.** `look` finds something out and cannot change anything: `read_only: true` in an agent.yaml keeps only what its tools do without writing, and its shell runs in a read-only sandbox with no network. `do` builds and changes, `check` judges what exists, `custom` is its brief alone. Their models are the roles of those names in `MODEL_ROLES` (`js --login`, Roles), as for any subagent of yours, and one with nothing set runs on the main agent's model. They share lines of prompt as `snippets:`, a list in agent.yaml of files in `etc/snippets/`. The old names, `base.md` and the roles `task-fast`, `task-medium` and `task-high`, which nothing used, are gone, and the `task` tool's text is about half as long.

- **Sending to a finished subagent on another model or effort says what it costs**: it reads its whole chat again without the prompt cache.

- **`browser_probe` draws a bare `.svg`**, which it refused with a canvas error, and under `js -C` the agent can read the frames it takes.

- **A chat's title can follow the chat.** `AUTO_TITLE_CHECK` is how many of your messages pass between looks at the title: the `smol` model reads it with your last 20 messages and the agent's answers, and renames the chat when another subject has taken over, not for a side trip. 0, the stock value, titles a chat once. A title you set with `/name TEXT` is never replaced; `/name auto` hands it back. Titles are written for the top bar now, up to about 70 characters with the most telling words first, not for a narrow sidebar.

- **Every chat gets its title, from the models your logins have.** A role in `MODEL_ROLES` can be a list of choices, and a choice can be a family from a version up: stock `smol` is now `["claude-sonnet >= 5.6", "gpt-terra >= 6.1", "gpt-luna >= 6", "claude-haiku >= 5.5"]`, where `anthropic/claude-haiku-5-5` needed a direct Anthropic login. When a model fails the next one is asked, and when none answers the top bar says so where the title would be, until one arrives; `/name auto` prints the reason. In `js --login`, Enter on a role shows its choices in order and which one runs now, and adds, moves and removes them. `js --verify` names a role nothing here can run, and `js --list-models` keeps a list it had to fetch.

- **A line you type reaches the model while a command runs.** It waited for the command to end, up to `SHELL_WAIT`. Now the `shell` call returns with the command still running, the model reads the line, and it can wait for the command again. The same holds for the kernel's waits and a terminal session's, in a subagent's window and for `/agents send`. ^C still stops a command cut short this way.

- **Stopping a turn gives back what you typed.** ^C dropped the lines waiting behind a turn or steering it. They go back to the input line, ahead of the text in it, as do lines the model had not answered yet and a prompt it had not begun to answer; a large paste comes back as its label. ^C on an idle line keeps the text for Up. A turn you stop also stays stopped: a background task that had finished by then no longer starts the next one by itself.

- **Esc acts at once.** It took 1.5 s to stop a turn, waiting for the rest of a key sequence. Alt keys and `bind escape KEY` lines work as before, typed as Alt and the key; Esc, a pause and then the key is Esc and the key. With the completion menu open Esc closes it, where it did nothing.

- **A chat's title can follow the chat.** `AUTO_TITLE_CHECK` is how many of your messages pass between looks at the title: the `smol` model reads it with your last 20 messages and the agent's answers, and renames the chat when another subject has taken over, not for a side trip. 0, the stock value, titles a chat once. A title you set with `/name TEXT` is never replaced; `/name auto` hands it back. Titles are written for the top bar now, up to about 70 characters with the most telling words first, not for a narrow sidebar.

- **Every chat gets its title, from the models your logins have.** A role in `MODEL_ROLES` can be a list of choices, and a choice can be a family from a version up: stock `smol` is now `["claude-sonnet >= 5.6", "gpt-terra >= 6.1", "gpt-luna >= 6", "claude-haiku >= 5.5"]`, where `anthropic/claude-haiku-5-5` needed a direct Anthropic login. When a model fails the next one is asked, and when none answers the top bar says so where the title would be, until one arrives; `/name auto` prints the reason. In `js --login`, Enter on a role shows its choices in order and which one runs now, and adds, moves and removes them. `js --verify` names a role nothing here can run, and `js --list-models` keeps a list it had to fetch.


- **The stock agents that write media prompts are under `media/`, and the swarm's watcher is one of `util/`.** The media ones are named like the other groups (`subagents/`, `util/`): `js generate -a media/gpt-image`, and your own copy goes in `~/.js/etc/agents/media/`. The folder was `media-agents/`; that name no longer works. The watcher of `jswarm -W` is the agent `util/swarm-watcher`: your own is a copy in `~/.js/etc/agents/util/swarm-watcher/`, no longer `~/.js/etc/swarm/watcher.md`, and its `agent.yaml` can set `reasoning:` and `max_tokens:`. It is loaded when jswarm starts; a `--watcher-prompt FILE` is still read at every look.

- **At the bottom the screen follows everything again**, answers in turns js starts itself included, and a fold no longer ends that. Scrolled up it stays put until you reach the end or send a line, which now goes to the bottom. What js does by itself no longer prints in the chat: a finished background task (the board panel says it), a changed settings file, the idle compaction, cache refreshes, and retries for a chat title or the observer.

- **`on ^EVENT command` does what it does in ircII.** The command runs, and what js prints for that event is kept back: `on ^tool_call exec my-log` takes the tool rows off the screen. The `^` used to be stored and never read. An error, a refusal or a failed call always shows, and a `^` handler that fails prints its error and gives js's output back. `/help on` lists what each event prints.

- **`fetch` says why it failed, in one line**: the HTTP status and what it means, the time limit that ran out, no such host, a refused connection, an untrusted certificate. It names `browse`, `headers=` or `save=` where that helps, and says so when a Cloudflare check refuses `browse` too. A page a web firewall refuses for js's User-Agent is asked for once more in a browser's form, a URL with a space in it works, and an answer cut short is an error instead of a short page.

- **Web tools and kernel cells wait less.** `fetch` and the searches read the system's certificates once, not on every call (3 ms each, even for a `file://` URL); a kernel cell no longer waits until the one before it is written to IPython's history database, and an agent's cells stay out of your own IPython history; `read` and an edit whose text is not in the file take less work.

- **Typing goes on whatever js is doing.** A line sent while a slow command runs (`/exec`, `/name auto`, a picker) shows at once, ^C drops it, and quick commands and `/exit` do not wait for the slow one. Reading a large `@image` no longer holds the input line, and ^C stops it. `/copy`, `/view` and `/stats` typed in a subagent's window are about that window's chat. `/cancel t1` stops a background task by its handle, `/set API_KEY …` stays out of the prompt history, a resumed chat's tail leaves out js's own request to go on, and `/session` says so instead of ending js when the chat is jailed in a directory that is gone.

- **`js -p` starts faster on Python 3.15.** It loads the modules a run uses, a third fewer than before: nothing that draws a screen or renders Markdown when the answer goes to a pipe.

- **`--cap` stops a run started in the background by a script.** `js -p … &` in a shell script ignores ^C, and the cap stopped a run with one: it ran on, past any cap.

- **js has one HTTP library.** `js generate`, the local-server probes and the price list use `httpx2`, as model calls and MCP servers already did, and `httpx`, `httpcore` and `certifi` are no longer dependencies. They now trust the certificates your system trusts (or `SSL_CERT_FILE` / `SSL_CERT_DIR`), not a bundled list.

- **A short `js -p` reply costs a quarter fewer CPU instructions**, about 1.4 billion: on Python 3.15 the provider SDKs load the modules a run uses, not all of them, and YAML is read by the C parser.

- **A chat started under `js -C` stays in its jail.** `--last`, `--session-key` and `JS_SESSION` resumed one with no jail at all, and `%%LOOP%%` and `--loop` ran the repeats of a resumed one outside it. Resuming it from another directory now works in the jail's directory, as `--session NAME` did. A repeat under a relative `-C DIR` no longer fails.

- **js looks at what a user file sends to tell whether it carried the `-p` text**, not at how its command is written: a here-document or a shell variable no longer sends the text twice. Text the file does not hold is sent as a turn of its own, as before.

- **`js --commit` keeps its snapshot of your uncommitted work in the repository**, as a commit under `refs/js/snapshots/`: `git restore -s REF -- FILE` takes a file back. The last ten are kept. It used to be a patch and file copies in `~/.js/var/lib/commit-backups/`; the ones there stay.

- **`-u` reads `JS_MODEL` and `JS_API_KEY` from `.env`.** They were read after it.

- **Piped text that is not UTF-8 reaches the model**, its bad bytes as U+FFFD. The whole text was dropped without a word.

- **`--last` passes over a chat that was opened and left empty**, and refuses `--session-key` beside it.

- **`--verify` reports a `--tools` entry the run would refuse**, an empty `-f -` with no prompt is an empty prompt, and a failure inside `--loop` is no longer shown as wrong usage.

- **Nothing is drawn in the middle of an answer any more.** While a reply streams, a command's output, the line you send, "Queued. 1 ahead." and a subagent's lines are drawn above it, not between its paragraphs. A view that is scrolled up stands still when lines above it change or are dropped.

- **An idle REPL computes no frames, and a window keeps a quarter of the memory.** The screen is redrawn when a line on it reads otherwise, not on every tick of the clock; a frame for a typed key takes a quarter of the work it did; and only the rows on screen are kept laid out (`docs/performance.md`).

- **An agent is on a swarm's bus while it runs, and no longer.** `who`, `js.swarm members`, `quiet` and `*` leave out an agent that ended or was killed, and a name that was only written to; such an agent showed as working, or as `no answer at rollcall`, and kept `quiet` from ever coming true. A recruit no longer starts with its recruiter's seat file, which told it that it was its recruiter, and an alarm that comes due while messages are held is part of their wake. `js.swarm send`, `members`, `quiet`, `cells` and `post` start without loading all of js.

- **A paste or an image in the input line is one thing, not text that looks like one.** One Backspace deletes `[paste #1 +40 lines]` or `[image #1]` whole. Text you type or paste that reads like such a label is sent as it stands: it no longer turns into an earlier paste, or attaches an earlier image. `:e` shows a paste's text and keeps the line's images where their labels stand.

- **A chat has one log, its `session.jsonl`.** js no longer writes `screen.log`, `debug.log`, `events.jsonl` or `compactions/` in a chat, or their counterparts under `var/log/` for a run that saves none; files already there are left alone. `session.jsonl` now also notes failed and retried calls and each compaction attempt, as `event:` marks that a resume skips, with credentials in URLs masked; `session.txt` is still its readable form. For the full request trace, run with `--debug-file FILE`; `-d` shows the concise trace and the answer on the terminal and writes no file. The settings `TRANSCRIPT_*`, `REQUEST_LOG`, `REQUEST_LOG_DIR`, `DEBUG_LOG` and `COMPACTION_LOG_DIR` are gone, and with them the `logs` tab of `settings.json`.

- **A chat's turn count is the turns you took.** The `turns:` line of `session.txt`, the picker and `user_turns` of `js --list-sessions --json` no longer count a line typed into a running turn, the nudge after a reply hit its output cap, or a reminder js wrote on its own. An old chat's count is corrected when it is next written to.

- **`undo`, the wiki tools, `tavily_search` and `exa_search` are gone**, with the `wiki` command, `UNDO_SNAPSHOT_BYTES_MAX`, `TAVILY_API_KEY` and `EXA_API_KEY`. js no longer copies a file before it changes or removes it, so what `remove` deletes is gone. An agent that still lists one of these tools runs without it and says so in one line.

- **`read` shows a PDF when `TOOL_RESULT_MAX` is 0 (no cap).** It said the PDF had no text.

- **Typing stays quick while many subagents run.** With 16 of them reading large source files, a keystroke took 0.6 s to show and at worst 15 s; now it takes 4 ms, and at worst under 0.1 s. A long tool result is drawn whole when you unfold it, not each time a tool returns; an agent no longer waits for another's drawing or disk sync; and subagents start one after another instead of all in one go. Unfolding everything opens the newest results first and lets you type meanwhile.

- **js starts faster and spends less on each tool round.** A short `js -p` reply takes 0.61 s of js's own time instead of 0.96 s, the REPL is at its prompt in 0.67 s instead of 0.82 s, and a turn of 40 tool rounds takes 1.7 s instead of 3.1 s (`docs/performance.md`). A crash of the machine can now lose the usage records written since the last message; messages are synced as before.

- **A cancel stops a file search that was about to start.** It used to run to its end first.

- **The Continue line of a `-p` run that failed early names the model you asked for**, not the configured one.

- **`--extra MAP.key=value` is checked like the map's other values**, a quoted value is stored without its quotes, and the expand hint follows `EXCHANGE_RAIL`. The login screen's model list shows $0.075 as $0.075, not $0.07, and a login check sends one `/models` request instead of two.

- **Everything that migrated an old setup is gone.** `js --migrate-config`, `just migrate-agents`, the table of setting names from before UPPER_SNAKE, and the startup notes about `set` lines in a jsrc and session files of the old layout are removed. A `set` or `fset` line in a jsrc still works. `/save` writes only `settings.json` and leaves the jsrc's settings lines alone: a setting one of them sets back at the next start is named, as before for a `load`ed file. An agent with a `00-tools.yaml` still fails to load with a line naming `agent.yaml`.

- **`just test` runs the tests a change touches; `just test-all` runs the whole suite.** A few test files run in one process instead of one per CPU thread, a bigger run takes a quarter of the threads, and parallel runs on one machine take turns. A worktree with unchanged `rust/` uses the main checkout's binaries instead of compiling them again.

- **A line sent right after a command no longer overtakes it.** A prompt sent a moment after `/window 2` could go to the window before the switch, and lines that arrived together (a script, `tmux send-keys`) could be joined into one. Each line is now taken as its Enter is read, and lines are handled one at a time, in order: a prompt sent during `/compact` waits for it. `exit` and `/quit` do not wait behind other lines, and the lines still waiting are dropped.

- **Tab completes `js` in bash, zsh and fish.** `just install` writes the scripts from js's own parsers: commands, options, choices, agents, models, logins, sessions, presets, setting keys, files and directories. `js completions bash|zsh|fish` prints one.

- **The REPL has 28 slash commands instead of 45, and an old name is an unknown command.** `/persona` is `/agent prompt`; `/pick-model` is bare `/model`, in every window; `/models [N]` is `/model list [N]`; `/refresh-model-catalog` is `/model refresh`; `/skills` is bare `/skill`; `/compact-auto on|off` is `/compact auto on|off`; `/turns` and `/cost` are in `/stats`; `/wipe` and `/reset` are `/new`; `/add` and `/drop` are `/jail add` and `/jail drop`; `/source` is `/load`; `/show` is `/set`. `/apikey`, `/baseurl`, `/provider`, `/login` and `/logout` are gone: use `js auth` or `js --login`. `/window` ops are whole words (`k` is no longer kill).

- **Saved logins can link to API keys.** Enter `file:PATH:VAR` or `file:PATH` in `js --login` or with `--api-key` to read the key from the file each time js loads logins.

- **`js --list-logins --json` shows a login's key link**, as `js auth list --json` does.

- **`js auth login` takes the login name in place of `--name`.** Use `--provider ID` for a known provider, `--api SHAPE` for your own server and `--offline` instead of `--no-fetch`. `--strict` is gone: a failed model listing or `--test` still saves the login and exits 1.

- **`js --login` renames Defaults to Parameters.** Press `p` to edit inference parameters for a server or a model. The model list and filter have shorter key bars.

- **The login screen says it short.** A setting shows only what its name does not say, such as the unit or what empty means, and an example; `?` shows the long version. The Providers, Keys and Roles tabs are one line a row too.

- **`js auth --help` is short.** Each command says what it does, its flags take a line each, and the examples are three generic ones.

- **The login screen no longer freezes when a model list opens.** The description under the list looked its model up in the catalog on the screen's own loop, which loads the whole catalog the first time: about half a second in which keys piled up. It is looked up in a thread and drawn when known. Escape from a settings search that found nothing goes back to the row it was opened from.

- **The top bar reads a long chat's title faster.** The title was found by parsing every record each time the chat's file grew; now only lines that can hold one are parsed (28 MB chat: 71 ms to 19 ms). `on EVENT name auto` outside the REPL says it needs the REPL instead of titling the chat "auto".

- **`/cancel queued` works wherever a command runs, and `/flush` is gone.** `/cancel queued` drops the prompts queued behind the running turn and the lines typed to steer it, and leaves the turn running. It did that only when typed at the prompt: from an alias, a `/load` file or an `on` handler it printed `No queued prompts.` and dropped nothing. It is now one command everywhere, so `on error cancel queued` stops the prompts queued behind a turn that failed, and `on cancel cancel queued` makes `/cancel` take them with it. With nothing queued it says `No queued prompts.` `/flush` was the same command under a second name and is removed, with `ReplAssembly.flush_lines`; a jsrc line or alias that names `flush` is now an unknown command.

- **`remove` deletes.** It no longer moves paths to the trash: a file is unlinked, a directory is deleted with everything in it, a symlink is deleted as a symlink. The `permanent` parameter, the `trash`/`trash-put` lookup and the `REMOVE_TRASH` and `TRASH_BYTES_MAX` settings are gone. `undo` still restores a removed path: remove snapshots it first when it is at most `UNDO_SNAPSHOT_BYTES_MAX` (default 512 MiB). A larger path is deleted with no snapshot, and the result says so: `removed X (over UNDO_SNAPSHOT_BYTES_MAX, so undo cannot restore it)`. `just install` and `scripts/prune-releases.py` delete old release directories instead of trashing them.

- **A run whose `$HOME` is moved no longer takes the operator's `~/.js` for a project layer.** Outside a repository js looks for project `.js/` directories up to `$HOME`; with `$HOME` pointed elsewhere (JS Mark's children, a test) the search climbed into the account's real home and read its `~/.js` as a project layer, settings and MCP servers included. The account's own `~/.js` (from the password database) is now always the profile, never a project layer. JS Mark also makes each run's work directory its children's `$HOME`, so the js it measures, of any commit, finds no setup above the run.

- **With an MCP server configured, the REPL no longer lags after each reply.** Every lookup of a surface's tools rebuilt the MCP controls and searched every setup layer for each control's description again (a stat of each layer and an isolation check per file): 9.4 ms a lookup, 36 s of one Agent Mark case. The controls' descriptions are now read once per MCP host and again only after `/tools edit` reloads the descriptions, and where each tool description is found is kept for the process. A lookup takes 14 µs.

- **The status bar is yours to write: `/fset STATUS_FORMAT`.** js's own %-codes, one per piece of what the bar knows: `%c` clock, `%n` window, `%r` route, `%p` provider, `%m` model, `%x` context, `%b` spinner, `%d` what the turn is doing, `%o` output count, `%v` new output below, `%a` activity, `%w` agent/session, `%g` agent, `%s` session, `%u` keepalive, `%h` cache, `%$` cost, `%t` remaining budget, and two the bar did not show, `%e` the reasoning effort and `%k` the editing mode; `%=` starts the centred group, `%|` the right one, `%%` is a `%`. The default, `%c %n %r %x%=%b %d %o%|%v %a %w %u %h %$ %t`, draws the bar exactly as before, giving way in the same order on a narrow terminal. A code with nothing to show takes its space with it, colour codes work as in any format, and an unknown code shows as written. `/help fset STATUS_FORMAT` lists them.

- **What comes for the main agent on the board is on the screen, pinned at the top.** The REPL's board panel shows what the main agent's seat received: its subagents' posts, questions and observer flags, what `js say` sends, and a new `result` line js posts when a worker's run ends (`t1.2 result: finished after 4m12s: All green.`). One row a message, newest at the bottom, the sender's handle, the kind and the first line, cut to the width; the latest `BOARD_LINES_MAX` (default 4, a quarter of the screen at most, 0 hides it), hidden until the first one comes. It reads the board's log, so the agent still gets every message. Its colours are `/fset COLOR_BOARD_TEXT` and `COLOR_BOARD_BACKGROUND`; empty, the background is a hair lighter than the screen's, and on the terminal's own background js now asks the terminal for its colour (OSC 11) once at startup, which the agents pane's empty `COLOR_PANE_BG` uses too. `/fset BOARD_PANEL_LINE` is the row's format. A board log line logged for the board alone now says `"delivered": false`.

- **Loading a tool no longer breaks the prompt cache, and neither does resuming a subagent.** A `tool_discovery` load put the tool's schema in the request's tool list. The list comes before the system prompt and every message, so the whole cached prefix stopped matching: `*** Prompt cache break: cache read 104365 -> 0 tokens, down 100%` on cpa/claude-opus-5-5, and `91969 -> 0` on opencode-go/gpt-6-luna. Now the tool list a chat sends never changes. Its first model call publishes the list, a `tool_list:` mark keeps it across launches, and every later request sends the same bytes. A tool that becomes callable later (loaded, added with `/tools session`, brought by a skill, an MCP tool that arrived) reaches the model as a `<tool_definition>` block in an appended message, and so does a listed tool whose definition changed. The model calls it by name, or through `tool_discovery {"call": NAME, "arguments": {...}}`, which runs it as that tool's own call: its schema, bans, hooks and approval apply, and the screen shows that tool. OpenAI-wire models call only the names their tool list declares, so they use `call`. A resumed subagent used to rebuild its system prompt, whose place note and ENV block change at every launch, so every resumed subagent read only its tool list from the cache (8k to 13k tokens of a 150k to 640k chat). It now records the prompt at its first launch and sends that prompt on every resume, as the REPL and `-p` already did. An edit to its prompt files is announced in the one `prompt-changed` note.

- **Settings are JSON: one `settings.json` per layer, in tabs and sections.** `~/.js/settings.json`, each project's `.js/settings.json` and `.js/settings.local.json` (and `settings.NAME.json` for `--preset NAME`) hold the settings, laid out as a settings screen groups them: each top-level key a tab (`model`, `agent`, `subagents`, `look`, `repl`, `tools`, `shell`, `jail`, `mcp`, `compaction`, `requests`, `sessions`, `logs`, `system`), each key in a tab a section, `"_comment"` and `"_NAME"` keys the help. Values are real JSON, so `MCP_SERVERS`, `JAIL_BIND` and `JAIL_ENV` are written across lines; `null` is nothing set. `defaults/settings.json` replaces `defaults/jsrc`, `defaults/help/set.txt` and `js/jsrc.template`: every setting at its stock value, with its help and its place, which `/set` (now in that order; `/set jail` a tab, `/set jail.paths` a section) and `/help set NAME` read. The `/fset` entries (`THEME`, `COLOR_*`, palette slots, formats) go in the `look` tab. A file js cannot use is left out whole with one line naming file, line and why. Layering is as before: stock < home < each project layer (its settings.json under its jsrc) < presets < env < `--extra`.
  - **The REPL takes an edit of a settings file live.** Within a second of the save, each setting the edit changed is applied as a `/set` of it (`*** ~/.js/settings.json changed: 1 setting.`), and nothing else moves; a broken edit says why in one line and the settings stay as they were until it is fixed.
  - **`jsrc` is for the commands js runs as it starts** (`on`, `alias`, `exec`, `load`, ...). A `set` or `fset` line there still works, over the settings file beside it; the REPL names a jsrc that holds them, and `js --migrate-config` moves them into the settings file beside it (a commented-out `#set` kept as `_NAME_commented_out`, the comment above a moved line as `_NAME_note`), a copy of both files kept in `~/.js/var/lib/migrate/<time>/` and the layer checked to load the same, else both put back.
  - **`/save` writes `~/.js/settings.json`** in place, each setting in its stock section with its help above it, every other key and comment left as it was; `on` and `alias` lines still go into the jsrc. A jsrc still holding settings lines has them moved first. `js init` makes a `settings.json` beside the empty jsrc.

- **Every coder a task starts is audited when it finishes.** When a worker of an agent `OBSERVER_AGENTS` names (default `["coder"]`) ends with an answer, at any depth, js continues its own last request once more in the background: the same system prompt, tool list and chat, with the owner's side-check prompt (the stock snippet `observer`; `etc/snippets/observer.md` in the home replaces it) appended as one user message. It runs on the worker's own model and effort unless `OBSERVER_MODEL` / `OBSERVER_EFFORT` say otherwise, so the chat is read from the prompt cache. It runs on a read-only copy, so the worker's chat stays byte for byte as it was, and every tool call but jev is refused. The report is saved beside the chat as `observer-<model>.txt`, and its `flag:` line goes on the worker's board to the agent that started it, naming the report: `flag: none` only on the board log, any other flag (or a turn that fails) delivered, waking it. A `-p` run and a subagent wait for the observers of their workers before they end. `OBSERVER off` runs none. Swarm agents are not audited (they report to no one); their subagents are.

- **The REPL screen stays where you put it.** Output you did not ask for no longer moves what you are reading or typing under. A board wake, a background task's result, idle compaction and a subagent's line while you are idle used to push the chat up under you at the tail, four or five times in two minutes; now the view holds on the line you were reading, and the status bar says `▼ new output below · PgDn` until you page down to it or send a line. After PageUp nothing pulls you down, not a wake, not tool output, not your own turn finishing; PageDown to the end follows the tail again, as before.
  - `*** Something came for the agent on the board; handing it over.` is gone from the chat: the board is the agents pane's and `js board`'s. Only the agent's answer to it lands in the chat.
  - `*** Steered.` shows only for a line someone typed into a running turn, not when js hands the agent a task result or a board message at a tool boundary.
  - The two-row `*** run host=… model=…` line shows when the run starts and again only when something in it changes (model, effort, endpoint, tool count…), not before every turn.
  - `Alt-Up/Alt-Down to choose` shows once per chat, on the first block that folds, not under every reasoning row. The marked block still names `▸ Ctrl-O to expand`.

- **A worker's board wakes its parent only for what needs it.** Delivered, and waking an idle parent: the worker's `post` and `ask`, a push, a change to a file outside its own places, and its result. Telemetry, on the board log, in `js board` and the agents pane but never in the parent's context: its brief, model and effort, tools it picked up, commits and other git lines, and changes in its own places. Five workers making a branch, a worktree and a commit each now cost the parent no wake turn. A worker's own places now take in the git repository or worktree its working directory is in, every worktree or clone it adds (git's post-checkout hook), every js workspace under `~/.js/home`, the trash and uv's tools; what it made or added is kept in its chat (`own-folders`), so a resumed worker no longer reports its own worktree, egg-info and results as changes outside its folder. A directory it makes in js's configuration stays the owner's. Its result ends with a digest of its board (`t1.1's board: ran on …`, git lines, changes outside its folder, tools picked up), and `git worktree add` no longer reports a reset that moved nothing.

- **js keeps its own dependencies up to date, once a month, with no agent starting it.** `js schedule bump-deps` installs a systemd user timer (else a crontab line) that runs the new `js bump-deps` on the 1st of every month at 03:00 (`--at` moves it). In a fresh worktree of the checkout's main it runs `uv lock --upgrade`, raises each declared `>=` floor the lock moved, puts js's patch version up one, relocks, and runs `just lint` and the offline suite. All green: it commits, fast-forwards main, pushes, runs `just install` and removes the worktree. Anything failing lands nothing and appends one dated line to `BUMP_DEPS_THREADS_FILE` (default `~/threads.md`) naming what failed and the package it fails with (`tests fail with rich 14.2.0 → 15.0.0: tests/test_render.py::test_table`), found by upgrading one package at a time; a failure on main without the bump is said so. A second run while one is going does nothing, a moved main starts the run over, and a failed push puts main back. It runs no model: each step passes or fails, and a failure waits for the owner. Output goes to the journal (`journalctl --user -u js-bump-deps`) or, under cron, `~/.js/var/log/schedule/bump-deps.log`. The schedule templates gain `${DAY}` and `${EVERY}`, and `tests/test_dependency_contract.py` takes a declared floor at or above the version js needs, so a bump that raises it passes.

- **Fixes from the observer audit of coders 01-20.**
  - A command that printed output and exited with an answer (`echo ---; diff a b`, `diff *.txt b`, `cat a | diff - b`) got a red error row; it is now `no`. Only the line of the failure itself makes it an error: the shell's no-match line for a glob, or a diagnostic from a command before the last (`cat: missing: No such file`).
  - A command whose output starts with `ERROR` is read by its exit: exit 0 is `ok` on the row, in `--json`, in the repeated-error count and in what the provider is told. The shell tool's own refusals still say ERROR and are errors.
  - `/tools edit` no longer crashes on an edit js cannot read (`ValueError: missing parameter description 'timeout'`), which also broke every later turn: the edit is saved as `NAME.md.rejected`, the description from before it stays, and one line says so. A live-registry rebuild that fails on a description keeps the surface as it was.
  - `/cd` keeps the chat's `/tools session` change and its loaded tools: the session file's tool surface is kept per agent, no longer per agent and directory.
  - An MCP tool added with `/tools session` comes back on resume: its server is journaled with the change and connected before it is restored.
  - `/help` lists the commands under plain headings (Settings, aliases and scripts; Model and provider; This chat; Agent, tools and skills; Subagents, jobs and windows; Directories and shell; then your aliases, command files and what the prompt takes), each group in alphabetical order. `/source` has its own row.
  - `/tools session` names a tool as the agent's tool policy does, through the same matcher: by its name, its aliases or the name the model sees.
  - The agents pane's status bar fits the terminal: `q close` and `? keys` are always named, and the other keys as many as fit, in order (at 80 columns `↑↓ move · enter fold · o window · m message · p pause · q close · ? keys`). It was cut at the right edge, losing q and ?.
  - An opened row in the agents pane no longer says "o shows its window" under a cut latest text: it said so whether or not the window was open, and twice when it was. The window line says what o does, once.
  - With `MODEL_CATALOG_AUTO_REFRESH off`, opencode-go's price list could never be fetched. A missing list is now fetched once in the background when opencode-go is in use, whatever the setting, and `js --refresh-model-catalog` (`/refresh-model-catalog`) also refreshes it when you have an opencode-go login.
  - `docs/models-and-providers.md` describes `--list-models` as it is: TERM words, `^`, globs and price filters. A word like `^opencode-go/` also brings that provider into the listing. Short `js --help` shows the blended-price filter.
  - A read-only chat (one another live js holds) clones the held chat's images, spilled results and undo copies into its scratch copy (copy-on-write where the filesystem can, else a full copy) instead of hard-linking them, so nothing the run does there can change the holder's files. `js -p -d` on a held chat is tested to print the answer on stdout, and `--json` / `--json-stream` on a held chat to answer with no session.
  - `generate` under `js -C DIR` no longer fails with `DIR holds a read-only path in the jail` when DIR has a project `.js/`. The cause: the tool asked for write access to its whole working directory, and a directory holding a read-only path (the guarded `.js/`) may not be changed as a whole. It now checks each file it writes; a file inside `.js/` is still refused.
  - **Outside a git repository js reads project `.js/` directories.** Every `.js/` from the working directory up to, not including, `$HOME` is a layer over the home, the nearest winning (reel's per-project `.js/jsrc` is now read); the instruction files of the directories from the farthest of them down are read too. Inside a repository nothing changed, and `.isolate` markers still border. Such a directory is not a project root: sessions are still filed by the working directory. Under `-C` these `.js/` are read-only in the jail as a repository's are.
  - A jailed command no longer tries to preload a library the jail hides. A js started from a board worker's shell inherits the worker's `LD_PRELOAD` of the board shim in `~/.js`; under `-C` every program such a command started printed `ERROR: ld.so: object … cannot be preloaded`. `jail.wrap` and the jailed kernel's environment drop those entries and keep any the jail shows.
  - JS Mark runs clean on main again: the cases that named the deleted `worker` agent, the read-guard cases, the search stand-ins, the task calls that named no agent, and several REPL Mark timing faults are fixed (see the JS Mark commit).
  - Quitting (^C twice, ^D, `exit`) while a cancelled turn still waits on a tool that nothing can interrupt (a `fetch` to a server that never answers) quits: the turn stops waiting, `*** Quitting without waiting for fetch to return.` says so, and the process exit ends the call. The turn is kept as interrupted.

- **Limits that cut work short are gone; what remains says what it did.** js held turns, replies, attachments and results to caps DeepSeek's harness, opencode and pi do not have, and they got in the way.
  - **An attached file gets what fits in the request.** `ATTACHMENT_CONTEXT_MAX` is gone: the files of one message shared half of the room left before compaction starts, so on a long chat that room was 0 and a file arrived empty (`*** Attachment observer.txt cut to 0 of 12759 bytes` on a 262k-window chat with 41k tokens free). A message's room is now what the request has left: the context window less the reply reserve, the headroom, the system prompt, the tool specs and the chat, counted as the turn's own budget check counts them. A file that fits goes whole; one that does not is cut there, and the line says so with the numbers (`Attachment F cut to K of N bytes: the whole file needs about T tokens, and L are left for it in a request whose chat already takes U of M.`). Filling that room never makes the turn compact before the model sees it. The rule holds for `-f`, `-f -`, REPL `@path`, steered lines and an ACP steer: the REPL cuts a file past the room as `-p` does instead of sending its path. The files re-attached after a compaction are held to the room the compacted history leaves. `ATTACHMENT_INLINE_MAX` stays.
  - **A turn ends when the model stops.** `TURN_ROUNDS_MAX` (500 model calls) and its `--max-turns` flag are gone, with the `max_turn_requests` stop reason. In their place, a call made the same (tool and arguments) 3, 5 and 8 times in a row gets a reminder after its result saying so; it always runs.
  - **Every call of a reply runs.** `REPLY_TOOL_CALLS_MAX` (50) is gone. An exact duplicate in one reply still runs once.
  - **A repeated tool error never ends the turn.** At `TOOL_ERRORS_MAX` the model is still told once to change approach; the next repeat no longer ends the turn on `ERROR: tool retry limit reached`, which in `js -p` ended the whole run. The `<retry>attempts_left=…</retry>` note on each error is gone with the limit it counted down to.
  - **`SUBAGENT_CHILDREN_MAX` is gone.** A subagent may start as many as its tree has left under `SUBAGENT_TREE_MAX` (12); `SUBAGENT_DEPTH_MAX` (2) is unchanged.
  - **Nothing a result cap clips is lost.** An MCP result past `TOOL_RESULT_MAX` was cut and its tail lost; its text is now spilled whole to the chat's `tool-results/`, the model getting its head and the path, its images kept. `PARALLEL_RESULTS_MAX` still shares 200000 bytes across a reply's results, and a result it clips is spilled the same way (`over its share of PARALLEL_RESULTS_MAX`).
  - A jsrc that still sets `TURN_ROUNDS_MAX`, `REPLY_TOOL_CALLS_MAX`, `SUBAGENT_CHILDREN_MAX` or `ATTACHMENT_CONTEXT_MAX` warns at start as for any unknown setting, and the run goes on. `js --migrate-config` writes an old `limits.max_tool_iterations` or `limits.max_tool_calls_per_message` as a commented `# deleted:` line.

- **Each MCP server is eager, lazy or off.** An `MCP_SERVERS` entry takes `"load"`: `"lazy"` (the default, as before) leaves its tools behind `tool_discovery`; `"eager"` connects the server as the run starts (the REPL as it opens, `js -p` and each subagent as its turn starts) and puts its tools on every agent's tools from the first model call, callable with no load; `"off"` never starts it, and its tools are in no catalog. `set MCP_SERVERS {"notebooklm": {"command": "notebooklm-mcp"}, "cua": {"command": "cua-desktop", "args": ["mcp"], "load": "off"}}`.
  - An agent's tool list still bans (`cua:ban`), and now also sets the load for its own agent when the tool's own entry, its server's or a glob over that server's tools names it: `notebooklm:eager` (or a bare `notebooklm`), `ptyd__term_start:eager`, `ptyd:lazy`. `mcp` and broader globs (`mcp:lazy`, `*:eager`) leave each server's load as it is.
  - `load` replaces `enabled`: an entry with `enabled` is refused with `mcp server 'x' has the old on/off field, which "load" replaced: write "load": "off" to turn it off, "lazy" or "eager" to keep it on`.
  - An eager server that does not start is named in one line at the turn's start and is not retried by later turns of the same REPL; `tool_discovery` retries it and lists its error. Under `js -C` an eager stdio server starts in the jail like a lazy one.
  - `/tools` lists the servers the model has, each `eager` or `lazy`.
  - An entry is plain JSON, so it reads the same wherever the settings are held.
- **A `js -n` REPL keeps its `/tools session` change and its loads.** An unsaved session's tool surface was kept only in the session file it does not have, so `/tools session shell:ban` was undone by the next `/tools` or turn. It is now held for the life of the process, and `/reset` drops it.
- **`MCP_AGENT_POLICY` is gone.** It gave per-agent server and tool allow/deny globs from jsrc; an agent's tool list does all of it in the one tool grammar (`cua:ban`, `ptyd__*:ban`, `mcp:ban, files:lazy` for an allow list, `*__delete*:ban`). No config set it. A jsrc that still sets it warns at start as any removed setting does, and `js --migrate-config` writes an old `mcp.agents` as a commented `# deleted:` line.
- **Terminal sessions run on ptyd's engine, built into js.** `terminal_session` and `terminal_snapshot` keep their names; behind them each session is a `js-term` process (`rust/term`, built by `just install`): ptyd's engine without its MCP server, so a js install needs no separate ptyd. The program leads its own session on a real PTY (^C, ^Z, job control, `/dev/tty`), Ghostty's VT core draws the screen and answers the program's terminal queries, and keys are encoded for the program's keyboard mode. The Python PTY reader, the pyte screen and the Pillow renderer are gone; `terminal_snapshot` no longer needs Pillow and draws colours, bold, underline, wide characters and the cursor from Ghostty's cells.
  - A call waits until the program settles (blocked reading input, output quiet) instead of a fixed 700 ms; `wait_for` still waits for a regex, and `until` adds `gone`, `exit`, `quiet:MS` and `fg:NAME`. `wait_ms` is now the most a wait takes (default 10000, at most 120000); `look` without one answers at once.
  - `actions` adds paste, mouse clicks and wheel, signals to the foreground program and pauses; `view=scrollback` with `search` reads what scrolled off.
  - The answer is text, not JSON: a status line (foreground program and pid, size, cursor, modes, why the wait ended), numbered rows (a `send` shows the rows that changed), `highlights` and `styles`.
  - `keys` takes chords only (`enter`, `ctrl-c`, `alt-x`, one character, `comma`); a word in `keys` is an error and nothing is sent: type words with `text`. `ctrl-i`, `ctrl-m` and `ctrl-[` go out as Ghostty sends them (CSI u), not as Tab, Enter and Escape.
  - Each session records an asciicast in the chat's `probes/terminal/`.
  - Under `js -C`, ^C and ^\ in a terminal session are the program's: they used to kill the jail around it too, taking down a program that handles them (a Python REPL, vim) with `killed by SIGINT`. A program that catches ^C now goes on, or exits with its own status.
  - Building it needs Zig 0.15.2, which `just rust-build` finds or fetches once (`scripts/ghostty-zig.sh`). pexpect and pyte are no longer js dependencies (the dev group keeps them for the REPL tests and JS Mark).

- **The `lsp`, `plan` and `notebook_edit` tools are gone.** Across 4,073 chats `lsp` was called twice, both times failing for want of a language server, `plan` seven times and `notebook_edit` never. Their modules, descriptions, tests, docs and skill text are deleted, and so are the stock agents' `lsp:lazy` entries and the settings only they read: `LSP_SERVERS`, `LSP_TIMEOUT`, `LSP_ENVIRONMENT_INHERIT`, `LSP_ALLOW_HOME_ROOT`, `NOTEBOOK_REQUIRE_READ` and `NOTEBOOK_CLEAR_OUTPUTS`.
  - `read` still shows an `.ipynb` as its cells, and `NOTEBOOK_OUTPUT_LINES_MAX` still bounds each output; edit a notebook with `patch` on its raw JSON after a ranged `read`.
  - A jsrc that still sets one of those settings warns at start, naming the file, line and setting (`Unknown setting: LSP_TIMEOUT. /set lists them.`), and the run goes on, as with any other removed setting. An agent.yaml entry naming one of the tools is ignored with a notice (`Tool entry 'lsp:lazy' … names no tool; ignored.`), `js --list-agents` lists it as the agent's problem, and `scripts/migrate_agents.py --apply` drops it. `js --tools lsp` is refused: `'lsp' matches no tool`.
  - `js --migrate-config` writes an old `lsp.servers` or `lsp.timeout_s` as a commented `# deleted:` line, as it does for the other deleted settings.

- **Every agent has the MCP servers; a tool list turns them off with a ban, and a jailed run's MCP servers run in its jail.** Under `js -C` a stdio server was started outside the jail, where `ptyd__term_start` was a shell on the host.
  - Every agent with a tool list (agent.yaml `tools:`, `--tools`, `js init agent -t`, `/tools session`) can load every configured server's tools through `tool_discovery`, whether or not its list names MCP. The list turns them off in the one tool grammar: `mcp:ban` (every server and the `mcp_*` controls), `ptyd:ban` (a server, by its normalized name), `ptyd__term_start:ban` (one tool) or `ptyd__*:ban` (a glob); `"*:ban"` bans them too, so `js --tools "*:ban, jev"` is jev alone. The most specific name decides, then the first matching glob, so naming a server or tool `eager` or `lazy` lets it past a broader ban: `[mcp:ban, ptyd:lazy]` is `ptyd` alone. js connects only to the servers the list does not ban, and a control works only on those. `tool_discovery {"load":"mcp:ptyd__term_start"}` before any discovery connects `ptyd` and loads it, where it answered `no allowed catalog entry`. `--chat`/`--no-tools` with `--tools` follow the list; `--no-mcp` holds for a run's subagents too; `--tools` refuses an entry for a server `MCP_SERVERS` lacks.
  - Under `js -C DIR` a stdio server starts through the jail like the shell, kernel and terminal processes; one started under other jail settings is started again first. A server that does not start there is off for the run, and `tool_discovery` says so in one line (`off in this jailed run (js -C DIR): …`). An HTTP server is not js's to start and stays reachable over the shared network.
- **More of a `js -C` run stays in its jail.**
  - A `toolbox` save or restore wrote `~/.js/bin` from outside the jail, where every later session execs it on load. A jailed save now goes to the jail's own toolbox (`~/.js/bin/.jails/<DIR hash>/`), which only runs jailed at the same DIR load; `scope=global` and a restore of a tool outside the jail are refused.
  - A prompt directive in a file the jail's tools can write (the project's `AGENTS.md`, an agent directory or user file in DIR) is resolved inside the jail: code under bubblewrap, `!{file}` only where the file tools may read. A jailed agent could append `!{sh …}` to `AGENTS.md`, start a subagent, and have the command run on the host. Directives in your own agents run on the host as before.
  - DIR's own `.env` fills only the environment of the commands the jailed tools start, never js's: `JS_JAIL_BIND` in it shaped the next jailed run's jail. A project `.js/` that is there when the jail is entered is read-only in it (a `JAIL_BIND` or `/add` entry naming it opens it), so a jailed agent cannot add a `jsrc.local` or an `on` handler to the config js reads for the run.
- **One grammar for every list of tools.** agent.yaml `tools:`, tools.yaml tags, `models:`, `js --tools`, `js init agent -t`, `/tools session` and `python -m js.tooldiag --surface` all read the tool policy's entries, parsed in one place: `NAME`, `NAME:eager`, `NAME:lazy`, `NAME:ban`, globs and `tag:NAME`, a bare `NAME` meaning `NAME:eager` everywhere (agent.yaml included, where a bare name used to fail the load). On one line the entries are separated by commas, spaces or both. `--tools` replaces the agent's list and now takes `:ban`: `js --tools "*:ban, jev"` is jev alone. `/tools session` takes the same entries in place of `+NAME -NAME` (removed), applied in order on top of the chat's tools now, a later one winning: `/tools session *:ban, shell`, `/tools session fetch:lazy` (moves fetch into the tool_discovery catalog), `/tools session tag:web`; it prints what was removed, added and made lazy. `js init agent -j` takes `tools` as a list of entries, as agent.yaml does; the `{"shell": "eager"}` object form is gone.
- **`%%JAIL_DIR%%` names the jail.** In a prompt it is DIR under `-C` and empty without a jail, so a prompt can tell whether it runs jailed and point at the jail root even when a bench fresh directory moves `%%CURRENT_DIR%%`.
- **The session picker is a Rust binary, fast and in order.** `js --session` and `/session` run `js-sessions` (`rust/sessions`, the first Rust in js; `just install` builds it, and a checkout without it says how). On a home of 4,000 sessions it opens in 15 ms, moves the cursor in under 1 ms and lists a typed or deleted filter character in 1–4 ms, the first letter included; the Python picker took 2.6 s to open and 0.8–2.8 s per letter. The list is newest first by when each chat was last written to, and the time column now shows that time (it showed when the chat started, so a resumed chat looked out of place). `s` cycles the order (last written to, newest start, name, most turns) and the title names it; `SESSION_SORT` picks the one it opens in. A branch is listed in time order with `⎇ #NNNN` in its name column, no longer under its parent. The info screen no longer estimates a token count. `js --list-sessions --json` comes from the same binary: 0.7 s, was 17.7 s. The session index gains prefix indexes, message rows and the preview, so the first listing after updating rebuilds it once (about 30 s on a large home, said on stderr).
- **A subagent's `agent.yaml` `reasoning:` beats the operator's EFFORT.** A subagent whose `agent.yaml` (or matching `models:` profile) names its effort runs at it, over `EFFORT` from env, a flag (`-r`) or `/set`; only the task call's `reasoning` beats it. A subagent that names none runs at the operator's EFFORT if one is set, else its parent's. The top-level agent is unchanged: the operator's EFFORT still beats its `agent.yaml`.
- **`/demo` and `js demo` draw one of everything js shows.** `/demo` opens a window that draws, through the code a chat draws with, the conversation (a user line, an answer in every Markdown element with `MARKDOWN` on and off, reasoning at each `REASONING_DISPLAY` level, steering), every stock tool at each `TOOLS_DISPLAY` level and each state a call reaches (running, ok, an answer of no, an error, tries left, cancelled, refused, timed out, a handle, malformed, an image, a subagent), quiet folds, long results folded, the kernel at each verbosity, every `***` line (subagent lines as they read now, compaction, retries, usage) and every message under its `messages.py` section, the status bar in its states, a split screen of five windows, `/window` list, closed, keys and help, the agents pane with and without its keys, the spinner, the pickers, and every `COLOR_*` entry and palette slot in its own colour. A group name (`conversation`, `tools`, `notices`, `chrome`, `colors`; `colours` finds `colors`) shows one group; a changed `/set` or `/fset` draws it again where it stands; `q` or Ctrl-W k closes it. `js demo [GROUP...]` prints the same, `--output FILE` keeping its colours, `--theme NAME` and `--width N` drawing it in another. The tests fail when a message, stock tool, colour, display setting, console event, tool outcome, window state or agents-pane section is left out. The status bar's text after the clock is now in `COLOR_STATUS_TEXT`.
- **An old-layout directory back in a migrated home no longer stops js.** Other programs still write to `~/.js/work` and `~/.js/logs`, and one `mkdir` there made every start print "Not starting". A home whose `var/` holds records has the current layout: an old-layout directory in it that holds no file is removed at start (by `rmdir` alone, so no file is ever deleted), and the ones that hold files are named in one warning and js starts. Only a home wholly in the layout before still stops js. `.env`, `js rotate`, `js cleanup` and `js init` treat such a stray the same way.
- **`/agent NAME` in window 1 and `/wipe` keep the run's options.** The js they start again in the new chat gets the `-m`, `-u`, `-r`, sampling, prompt and tool options, `--extra`, `--preset` and config switches the REPL was started with; `--bare` comes across as what it stands for besides its agent. A `/session` resume still goes back to the session's stamped model.
- **Eight stock skills document js for agents.** `js-agents-and-prompts`, `js-tools`, `js-sessions-and-history`, `js-models-and-providers`, `js-running-and-config`, `js-repo-orientation`, `js-runtime-loop` and `js-repl-screen`: what agents kept opening js source to learn, checked against the code.
- **The harness benchmark is gone.** Its suite and its `just` recipe are deleted. What it found about js's own costs stays in `docs/performance.md`, which was `docs/harness-performance.md`.
- **Ctrl-O opens or folds one block, not every block in the window.** One block that folds (reasoning, a folded tool row, a cut result, a long kernel cell) is marked: the one whose first row is lowest among the blocks with a row on screen, so at the tail it is the last result or reasoning and after PageUp the lowest one on that page. The marked row's hint reads `▸ Ctrl-O to expand` (`▸ Ctrl-O to fold` once open) in `COLOR_ACCENT`; every other fold row reads `Alt-Up/Alt-Down to choose`, the keys that move the mark among the blocks on screen without scrolling. A block Ctrl-O toggled or the mark was moved to keeps the mark while it is on screen, so a second Ctrl-O folds the block the first opened; PageUp, PageDown or a sent line gives the mark back to the screen. An opened block's first row stays on the screen row its fold row was on; at the tail the window then holds still until you send a line or page down to the end. Every block at once is now Alt-O (`fold_all`) and `/fold` (`/fold open`, `/fold close`). The action `reasoning_toggle` is now `fold_toggle`; the new actions `fold_previous`, `fold_next` and `fold_all` can be rebound in the keys file, and `/window keys` lists all four. A key bound as Esc then one key is named `Alt-` with it (`Alt-Up`, `Alt-2`). The fold hints of one block take the same rows whichever it shows, so moving the mark moves no text.
- **PageUp and PageDown move the view a page from its edge.** The first PageUp at the tail moved the cursor up a page but left it on screen, so nothing scrolled, and PageDown after PageUp did the same; each now moves the view by a page from its top or bottom line.
- **`js --list-agents` says what each agent is for and whether it works.** agent.yaml takes `description:` (one line on what the agent is for) and `kind:` (`subagent`, delegated to by another agent; `chat`, a persona for your own chat; `benchmark`, run with `--bench`; `stage`, one step of a pipeline), and every stock agent declares both. The listing is grouped by namespace, with each agent's kind, layer, health and description; under an agent that does not work, each reason is a line: an empty directory, no prompt (naming the `.md` files js does not read, such as `persona.md` or `01-prompts.md`), a symlink to nothing, files that do not load, a pinned model that has no login or that its provider's cached list lacks, a tool entry that selects nothing, or one that runs an agent declared as another kind than subagent. `--list-agents FILTER` keeps a kind, `healthy` or `unhealthy`, a namespace `NS:` or a name glob, comma-separated. `--json` gives `{"agents": [...]}` objects instead of bare names. `--verify` reports the same problems. A named-agent tool's description now leads with its agent's description and kind, so a model choosing an agent reads them.
- **A directory that only groups agents is a namespace, not an agent.** `benchmarks/` holding `benchmarks:web-art` and no prompt of its own is no longer listed, offered as a tool or run by `-a benchmarks`.
- **`js init agent NAME --kind KIND --description TEXT`** fills the new agent.yaml's `kind:` and `description:`; the scaffold agent.yaml has `${kind}` and `${description}` holes.
- **Subagents get sane defaults for which agent, which model and how many.**
  - A `task` call that names no `agent_id` runs `SUBAGENT_AGENT`, stock `worker`: a lean agent for one delegated job that answers the agent that started it and has no tool to start subagents. The task tool lists the agents whose `agent.yaml` describes them, leaving out those whose `kind:` is `chat`, `benchmark` or `stage`; the stock `worker` is `kind: subagent`.
  - A subagent runs on the task call's `model`, else its `agent.yaml` `model:` (unless `SUBAGENT_INHERIT_MODEL`), else the model its parent's turn runs on; its effort is the call's `reasoning`, else its `agent.yaml` `reasoning:`, else `EFFORT` from env, a flag or `/set`, else its parent's. Only the main agent's task and agent tools offer `model` and `reasoning`; a subagent's call that passes one is refused, as is any call under `SUBAGENT_MODEL_LOCK`, which now also covers `reasoning` and the agent tools. Each start records its provider, depth, effort and where its model and effort came from (`model_from`, `effort_from`) on its chat's first record and its start event, whose effort is now the task call's `reasoning` when it gives one.
  - The model is routed before the subagent's chat is claimed, so a model that does not route (a provider nobody logged in to) starts nothing instead of leaving an empty chat.
  - `SUBAGENT_TREE_MAX` (12) caps the subagents one task call of the main agent leads to in all, its workers included; the main agent's own call is never refused. A subagent's system prompt opens with where it stands and how many it may start; at the deepest level it has no task or agent tools. A poll, wait, completion note or `TASK_RESULTS` header names the workers that started subagents of their own and how full the tree is.
- **The whole tree of subagents, live, for the agent and the operator.** Every subagent at any depth, waited on or background, is a node with a handle (`t1` a task, `t1.2` its worker); a task started inside a subagent's turn hangs under that subagent. The `task` tool's `list` and `poll` show the tree with each node's live state (`model`, `tool` and its argument, `waiting` on its own subagents, `queued` for a slot, `paused`, `retrying`, `compacting`), its model, age and tokens (its own and its subtree's); `detail=true` adds each one's task, tool calls, latest text and session. `kill` stops a node and everything beneath it, background tasks started inside subagents included, and says what it stopped; `pause` and `resume` hold a subtree at its next tool call and free its slots; `send` to `tN` reaches every running worker of it. Completion notes carry a line on what the whole tree did. `/agents` or Ctrl-W `a` opens the agents pane above the status bar, one row per subagent grouped by state, with keys to open, message, pause, stop and start, each also a typed `/agents` command; `/jobs` prints one counts line. The subagent budget counts on this tree, so what it allows and what the task tool lists are the same nodes.
- **`/agent NAME` sets the agent of the window you are in, window 1 included.** `/agent` and the `/window agent` op are one step in every window: the conversation there is left as it is and the window goes on with a new one with that agent. In a subagent's window the next line starts it; in window 1 it is a new chat, as `/wipe` makes one, on that agent, refused while a turn or a subagent runs since the new start would stop them. `/agent` alone names the window's agent. An agent that does not exist is refused before anything changes. The old reply to `/window agent` in window 1 named an `/agent` command that did not exist.
- **`/window help` and `/window help OP`.** `/window help` lists every op, one line each, from the op table `/window keys` lists; `/window help OP` (or a prefix) shows one op, its short form, what its argument is and an example. Both work without the screen. An unknown op now points to `/window help` instead of listing every op name.
- **Windows close themselves, and `/window` shows who started whom.** `WINDOW_CLOSE` (`ended`, the default; `seen`; `never`) replaces `WINDOW_KEEP_UNSEEN`: a window whose agent has finished, failed or been cancelled closes once it is off screen, and a named window stays. `/window closed` lists the closed windows kept, `/window reopen N` opens one again with its output and conversation, `/window kill_finished` clears every ended window. `WINDOW_MAX` is 100; when that many are open the window whose agent ended longest ago gives its place to a new one, never a running one's. Bare `/window` is the tree of who started whom; each row and each split-screen window line names its agent by the run's path and label its subagent lines use. New keys Ctrl-W + (next window with unseen output, the `+` the overview marks it with), u (up to the launcher's window), g (`/window ` on the input line), l (the overview) and ? (`/window keys`), and new ops `up`, `closed`, `reopen`, `kill_finished` and `keys`; the key help is generated from the live keymap and the op table. The bar's `[Act: ...]` shows runs, `[Act: 2-9,12]`.
- **Window 1 stays the main conversation while subagents fan out.** A subagent's kernel cells draw in its own window, and nowhere when it has none; they no longer land in window 1. A subagent's line names it by its handle in the task tree and its run's path, so it says who started it, and by what it is for: `*** Subagent t2.1 defaultagent-02/coder-01 (1 of 2) started: audit the read tool  claude-opus-5-5 effort medium  window 4`. The `task` and named-agent tools take `labels`, a few words per task; a task without one shows its first line. The tool count, provider, launch kind and session name are gone from the line. When no window is free, the first subagent of the task call says why and the rest say nothing of a window. A subagent's line that arrives while a reply streams in that window waits for the reply to end instead of splitting it. The chat's `screen.log` is window 1's: each subagent line is in it once, and nothing from a subagent's window. In the REPL a long kernel cell now folds to `KERNEL_LINES_MAX`, the reasoning_toggle key unfolding it (the screen's stderr went through the transcript tee, which hid the fold), and a line logged during a streaming reply starts its own row in the log.
- **The REPL stays fast while subagents stream into hidden windows.** With eight hidden windows streaming, the main thread went from 29% of a core to 12% with window 1 idle and from 29% to 18% with it streaming too, and it now grows by about 0.25% a subagent instead of 1%; numbers and causes are in `docs/performance.md`.
  - Output to a window that is not on screen redraws nothing but its activity mark, once; it used to repaint the whole screen, up to `SCREEN_REDRAWS_MAX` times a second. A hidden window's live answer block is rendered when the window is next on screen.
  - A window's text goes to the screen once a frame, and only for windows on screen; each chunk used to rebuild the whole scrollback's document. A row's colours are parsed once and reused on every frame that draws it.
  - The status bar's throbber, and its ten repaints a second, turn only while the window on screen runs a turn; subagents running elsewhere no longer keep it spinning.
  - Token estimates of each agent's history are kept for every text counted, not the last 256, so many agents no longer re-count their whole histories on every model call.

- **`js expand` prints what a prompt expands to, without calling a model.** `js expand FILE` (or `-`, or a pipe) expands one prompt file as a run would: the same built-ins, environment, working directory, `-C` jail and `INLINE_CODE`, a file in an agent's directory as that agent's. `js expand --agent NAME [-m MODEL]` prints the whole system prompt the REPL (`--mode repl`, the default) or a `-p` run (`--mode headless`, implied by `-p`) would send, byte for byte; `--messages` adds the message files as the turns they send, with `-p TEXT` as PROMPT. `--trace` shows which file each part came from and every directive: what it produced, or why it produced nothing (a missing file, a non-zero exit and its stderr, inline code off, an unknown built-in left literal), with its time; `--json` gives the same as one object. The REPL, `-p` and `js expand` settle the agent through one call (`run_assembly.settle_for`), and the prompt keeps the file each of its parts came from.
- **A home of the layout before `etc/`, `lib/` and `var/` stops js at start**, instead of an empty js that then dies on a missing theme; `js init` there refuses to lay the new skeleton over it, and `js init -b` still starts a new home.
- **`js --bench` saves its chats.** The setup exchange and each benchmark are chats of their own, `bench-YYYY-MM-DD-HH-MM[-N]` in the start directory's project, each with its `session.jsonl`, listed by `--list-sessions`; each benchmark still starts from the same clean context. A row of the JSON names its chat in `session`, and the setup exchange is a `setup` row whenever the agent has one, made model call or not. Nothing of a bench goes to `var/log/` any more.
- **The home is laid out like a Unix filesystem.** `jsrc` stays at the top; tools agents saved are in `bin/`; configuration in `etc/` (`agents/`, `commands/`, `auth/`, `themes/`, `keybindings`, `custom/`, and any file that replaces a stock one, such as `etc/help/set.txt`); skills in `lib/skills/`; everything js writes in `var/` (`sessions/`, `log/` for logs that belong to no chat, `cache/`, `lib/`, `archive/`); scratch in `tmp/`; each agent's workspace in `home/<agent>/<chat>/`. The links `agents -> etc/agents` and `skills -> lib/skills` keep the old names working. A start makes only that skeleton; every other directory is made when something is first written into it. What lived in `state/`, `logs/`, `plans/` and `probes/` now goes to the chat that made it (DEBUG_LOG's `events.jsonl`, kernel output, plans, browser and terminal captures), to `var/cache/` (each agent's `latest.json` and `run.lock`, the jail's private directories), to `var/lib/` (commit backups, notes) or to `var/log/` (the kill log, an unsaved run's logs). A project `.js/` uses the same names (`etc/agents/`, `etc/commands/`, `lib/skills/`, `bin/`, the two links), and `js init` in a project makes that shape. A home or project `.js/` of the earlier shape, and a top-level `agents` or `skills` link that leads anywhere but `etc/agents` or `lib/skills`, is named in one line at start and not read. A chat whose recorded workspace is not under `home/` gets a new one there.
- **`js init` in the home copies no stock files.** It makes the layout's directories and an empty `jsrc` where they are missing; the shipped `defaults/` are read where they are, so a newer stock file is never shadowed by an old copy. `-f`/`--force`, which only refreshed those copies, is gone; `-b` and `-a` are as before.
- **A jsrc, prompt command or agent file saved with a UTF-8 BOM reads as written.** The first line of such a jsrc was silently ignored, and the BOM reached the model at the start of an agent's prompt. A `load` in a jsrc that fails (no such file, a cycle, too deep, a bad setting inside) now warns with the files and lines involved; a top-level jsrc said nothing.
- **Small fixes to what js shows and writes.** A token count from 999,500 shows as `1.0M`, not `1000k`. A model whose catalog price has a default tier beside a long-context one is priced again. The output-cap retry names the provider's default cap instead of "a cap of default". A media label keeps the file's name under a long directory, so two images from one directory are told apart. Stats files are created with the usual permissions (0666 less the umask), not 0600, and `fetch save=` over an existing file keeps that file's permissions. `--loop` reports a run killed by a signal as 128 + the signal, so a ^C'd run stops the loop with 130.
- **A provider prefix leaves an anonymous endpoint's credentials behind.** With a bare `-u`/`BASE_URL` and no provider, `openai/gpt-5` (a provider with a saved login) went to the anonymous endpoint with its key and headers; it now uses that provider's login. The `js login` provider typeahead ignores spaces and case: `open r` finds OpenRouter and `google v` Google Vertex AI.
- **MCP: a closed host stays closed, and same-origin POST redirects are followed.** Once a run closes its MCP host, its remote and control tools are gone from the tool surface and nothing reconnects, even a connection or tool refresh that was in flight. A streamable HTTP server answering 307 or 308 on the same origin gets the request again, body and headers included, instead of the call failing.
- **Every tool call in a batch gets its own answer.** Two calls whose arguments do not parse are no longer folded into one, a call to an unknown tool with unparseable arguments says what failed to parse, and calls the model gave the same id get distinct ids, so each result answers one call and the history stays balanced.
- **`.env` reading takes tabs, and double-quoted values use JSON escapes.** `export` may be followed by a tab, and a comment after a tab is dropped. A double-quoted value uses JSON escapes (`\"`, `\\`, `\/`, `\b`, `\f`, `\n`, `\r`, `\t`, `\uXXXX`; any other backslash is kept), so a key js saved with a quote, backslash or newline in it reads back the same.
- **Automatic compaction stays quiet when there is nothing to compact.** A turn over budget with no old tool results to clear and no earlier history to summarize no longer prints a start and a skip notice on every turn. The "Context N% full" notice measures against the model's window, not the smaller input budget the triggers use. A tool-result clearing the session file cannot take after a provider overflow leaves the history as it was and the turn fails with the provider's error.
- **The jail can be handed a weaker credential under the usual name.** `JAIL_ENV` maps a variable in the jail to another variable of js's environment: `{"HF_TOKEN": "HF_READ_ONLY_TOKEN"}` gives jailed commands a read-only Hub token as `HF_TOKEN` and keeps your own out. `JAIL_HIDE` lists `~/.cache/huggingface/token`.
- **A bench can work in a new directory each time.** `BENCH_FRESH_DIR run` makes `<time>-<agent>-<model>/` inside the run's directory for each `js --bench`; `benchmark` also gives every benchmark its own directory inside it. Under `-C` the jail stays DIR, so browsers, caches and tools in DIR are shared while each benchmark's files stay apart.
- **Prompts know where the run works and where the agent lives.** `%%CURRENT_DIR%%` is the run's directory (DIR under `-C`, else the start directory) and `%%CURRENT_AGENT_DIR%%` is the directory the agent's prompt files were loaded from, so a prompt can run a script kept beside it.
- **Inline `!{...}` arguments keep balanced braces.** `!{sh echo "${HOME:-none}"}` and `!{sh awk '{print $1}' f}` run whole; they were cut at the first `}`, the shell got half a command, and the rest of the script reached the model as text.
- **`js cleanup` keeps agent workspaces on a clock, by plain rules, for a daily cron line.** Workspaces come from `CLEANUP_DIRS` (default `~/.js/work`; `DIR/*` is each directory in DIR).
  - A piece of work unmodified for `CLEANUP_ARCHIVE_AGE_MAX` (30 days) moves to `~/.js/archive/<area>/` with its junk removed: text is kept, binaries go, regenerable trees go, and a build directory first gives up its `CMakeCache.txt`, compiler identification, build info, compile commands, test log, agent text and finished binaries. At `CLEANUP_GZIP_AGE_MAX` (60 days) each file is gzipped; at `CLEANUP_TAR_AGE_MAX` (90 days) the piece is one tar.
  - A linked worktree is retired with `git worktree remove` once its repository has its work, after a patch of what it lacks is written. Branches stay.
  - The archive's `INDEX.md` lists each piece's stage and files; the workspace's `INDEX.md` gets a live section; every deletion and move goes to one `~/.js/archive/cleanup.log`.
  - No model is called for any of that. The stock `cleanup` agent then runs, kept in the workspace with the archive area, only to describe newly archived work and settle checkouts the rules left. `--dry-run` and `--no-model` skip it.
- `remove` no longer snapshots a path over `TRASH_BYTES_MAX` before deleting it permanently. The snapshot held the whole tree in memory for the session (662 MiB peak for a 600 MiB directory); such a removal now cannot be undone, as its description says.

- **Subagents run alongside the main agent, which watches, stops and talks to them.** Modelled on Claude Code's background agents and Codex CLI's multi-agent tools; `docs/subagents.md` has the comparison.
  - The main agent's `task` and named-agent calls return handles at once (`t1` for the task, `t1.1`, `t1.2` for its subagents) and the subagents run while it works or answers you. Where its results come back on their own (the REPL, and `js -p` with `SUBAGENT_WAKE` on) it never waits: `background=false` still returns a handle. A subagent's own calls still wait by default.
  - `task` actions: `list`; `poll` shows each subagent's state, tool calls, latest text and session file; `kill` stops the task or one subagent; `send` talks to a subagent, read at its next tool call while it runs (in a further turn before it finishes when it makes none), or answered in a new turn on its own session once it has finished; `wait` as before for subagents; the main agent's `wait` is refused where results come back on their own.
  - A finished result reaches the main agent without you typing: at its next tool call, with your next line, or, when it is idle, in a turn of its own (`SUBAGENT_WAKE`, default on). The reminder carries the result itself, cut at `TOOL_RESULT_MAX`.
  - `js -p` waits for the subagents the agent left running and hands it their results before the run ends; `SUBAGENT_WAKE off` keeps the old ending.
  - `/jobs` lists the main agent's task handles with how many subagents are done.

- **Swarms use every core, and each agent costs less.** Numbers and causes are in `docs/swarm-performance.md`; `just swarmbench` measures it against a fake model.
  - `python -m js.swarm run` spreads its agents over runner processes: `SWARM_PROCESSES` (or the spec's `"processes"`), default one per 16 agents up to one per CPU; 1 is the old single process.
  - Model calls on one event loop share one HTTP client, so connections are reused and TLS setup is not repeated per call.
  - Saving a session appends without re-reading the file when nothing else wrote to it; the `.txt` transcript and search index update at the end of a turn instead of after every tool batch.
  - The model catalog freshness check, tool description rendering and session path resolution are cached; a swarm's streamed text events are flushed in batches of up to 50 ms.

- **The harness repeats less of its own work.** A pass over everything js does regularly, measured against a fake model; numbers and causes are in `docs/performance.md`.
  - A tool result is rendered once for the screen and once, without colour, for the transcript log; it was highlighted two or three times and the colour then thrown away. Only the rows a folded `read` shows are highlighted.
  - `shell`, prompt `!sh` blocks and every other captured command wait on the process and its pipes instead of polling them, so a command that takes 2 ms returns in 2 ms, not 11.
  - The REPL redraws at most `SCREEN_REDRAWS_MAX` times a second (30) while text streams; 0 redraws on every change, as before.
  - Startup reads the model catalog once and keeps the rows it needs in the cache directory, loads `defaults/jsrc` without composing a confirmation line per setting, and the REPL imports the provider SDK in the background while the prompt is idle.
  - A tool call's arguments are checked against a validator kept per schema; saving a session checks only the new messages for unanswered tool calls; the usage anchor compares histories by message, not by hashing the whole history each round.
  - Colour and theme lookups, the lexer for a file name, skill indexes and layered setup lookups no longer re-read or re-walk what has not changed.
  - A stale models.dev catalog no longer holds up a start. The catalog there is gets used, and a detached process downloads the new one without printing anything; `--refresh-model-catalog` still refreshes in the foreground. The `CATALOG_UPDATE_FAILED` fset entry is gone with the message.
  - `js --help` prints its usage in 0.06 s instead of 0.8 s: the command starts in `js.entry`, and `js.cli` imports the REPL, `--bench`, `--commit`, `--verify` and `--loop` only for the mode that runs them.
  - Helpers that existed in two or more copies have one: the list pickers' application and search keys, the served context-window lookup, MCP redaction, the session config stamp, jail path resolution and the file stamp caches key on.

- **Kernel and toolbox fixes from an agent-style shakedown.**
  - `toolbox load` and `save` refuse while a kernel cell is still running, instead of queueing behind it and interrupting it on their timeout.
  - A kernel result over `TOOL_RESULT_MAX` cuts the middle of the printed output, so the traceback, `IMAGE` lines and the `HANDLE`/`NAMESPACE` line survive.
  - A call that finds the kernel dead says the previous kernel died before it starts a new one.
  - `toolbox save` accepts definitions that call js tools through `tools.<name>`, `match` capture patterns and PEP 695 type parameters.
  - A finished cell whose output was never read keeps its handle.
- **The `twotool` agent is gone.** `js --agent twotool` no longer exists; `kernel` and `toolbox` are listed in any agent.yaml like other tools.

- **CLIProxyAPI gets the session's prompt cache key.** Requests on the
  `cliproxyapi` transport now carry `prompt_cache_key`, whatever address the
  proxy runs on. CLIProxyAPI passes it to Codex as the upstream cache key and
  pins the conversation to one account; before, it guessed a session from the
  system prompt and first user message, which a compaction summary replaces.
  The key is now `js-` and a hash of the agent and the session file's full
  path: a derived session's name made the old key longer than the 64
  characters OpenAI takes, and two same-named sessions in different projects
  shared one.

- **Idle cache keepalive.** While the REPL waits for input, js resends the
  last request of a Claude route with a one-token output cap at 90% of
  `COMPACTION_CACHE_TTL`, so the prompt cache stays warm and the next turn
  reads it instead of writing the whole prefix again. Each refresh prints a
  network line (cache read, cost, next refresh) and is charged to the
  session; the status bar shows `warm HH:MM` for the next one. It stops after
  `CACHE_KEEPALIVE_IDLE_MAX` (3600s), compacting a context of at least
  `CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN` tokens first
  (`CACHE_KEEPALIVE_COMPACTION`), and on a refresh that misses or fails, a
  model switch or a history rewrite. `CACHE_KEEPALIVE off` turns it off. GPT
  routes are not refreshed.

- **Project setup layers through the repository.** The project root is the
  nearest directory holding a `.git` (a submodule lifts to its superproject).
  Each `.js/` from the root down to the working directory is a layer over
  `~/.js`, the nearest winning; outside a repository only `~/.js` is read.
  - jsrc: each layer's `jsrc`, then its `jsrc.local`; presets the same way.
    `set -KEY` in a file falls back to what the layers below that file set,
    not to the stock value.
  - Agents: the nearest layer holding an agent's directory supplies the whole
    agent. Files no longer merge across layers, stock and home included: a
    home `defaultagent/` with only an `agent.yaml` is now an agent with no
    prompt.
  - `--system-prompt-file` takes its tool surface from the run's agent
    (`--agent` or `DEFAULT_AGENT`) instead of always `defaultagent`.
  - Skills, commands, toolbox and `tools.yaml` read every layer; a nearer
    skill, command or tool of a name replaces a farther one.
  - Instructions: `JS.md`/`JS.local.md` from `~/.js` and from each project
    `.js/`; from each directory of the chain, `JS.md` else `AGENTS.md`, then
    `JS.local.md` else `AGENTS.local.md` (`PROJECT_INSTRUCTION_FILES` entries
    may now be a list: its first file present is read). Nothing above the
    root is read.

- **Isolation.** A `.isolate` file in a directory or its `.js/` cuts off
  every layer above it, `~/.js` included; its own `.js/` and the layers below
  still stack over stock. The nearest marker wins. A marker above the
  repository root cuts `~/.js` without reading above the root; outside a
  repository a marked directory is a root. A marker git tracks is ignored
  with a warning. `--isolate` /
  `--no-isolate` force or ignore it for one run. The REPL banner names the
  border, and `/save` writes the border layer's `jsrc`.

- **Sessions are filed by project.** A run files its sessions under its
  project root (the project chain's root), else under the directory it
  started in: `~/monorepo` and `~/monorepo/packages/dingus` both use
  `~/.js/sessions/-home-me-monorepo/`. Each start record still holds the
  directory the run started in. `--session NAME` looks in the project's
  folder, then in the start directory's own folder, where sessions filed
  before this change stay, then everywhere; among several generated names
  sharing a tail, the one started in this directory wins. Nothing is moved.
  Prompts get `%%CURRENT_PROJECT%%` (the root's name) and
  `%%CURRENT_PROJECT_ROOT%%` (its absolute path).

- **Dependencies bumped; ruff is no longer held back.**
  - The lock moves to current releases, including:
    - ai 0.5.2 → 0.9.0
    - openai 3.13 → 3.52
    - anthropic 1.5 → 1.17
    - httpx2 2.12 → 2.16
    - pydantic 2.13 → 2.14
    - Pillow 12 → 13
    - playwright 1.62 → 1.65
  - The declared floors follow the locked versions.
  - The `ruff<0.16` cap is gone. The lint rule set is now named in
    `[tool.ruff.lint] select` (E4, E7, E9, F, UP), so a ruff upgrade does not
    change what the gate checks.
  - `test_dependency_contract` compared versions as strings
    (`"1.17.0" >= "1.5.0"` is false); it now compares release numbers.

- **Codex and xAI OAuth logins are removed.** js no longer has an OAuth login
  of any kind. Gone:
  - the `openai-codex` provider (with its `openai-codex-device` and `codex`
    aliases), its Responses client and its browser and device-code logins
  - the `xai-oauth` provider (`grok-oauth`, `xai-login`) and its browser login
  - the shared loopback callback server
  - token refresh, the async store lock, the per-loop refresh locks and the
    in-memory overlay that kept a rotated token a save could not write
  - the OAuth token fields on a saved login
  - the six `CODEX_*` settings
  - the Codex and OAuth messages

  The `xai` provider (`XAI_API_KEY`) is unchanged. Delete any
  `[openai-codex]` or `[xai-oauth]` table left in `logins.toml` by hand.

- **The `--blocking` REPL is removed.** js kept two REPL loops, and a fix to
  how a turn is saved, kept or discarded had to land in both; the blocking one
  had fallen behind (it never saved between tool calls) and was not in use.
  Gone with it: the `--blocking` flag, the blocking prompt's key bindings
  (`keys.prompt_bindings`), the "Press ^C again to exit" prompt, and
  `loop_runner` on `runtime.run_turn` and `compaction.compact_now_sync`. The
  REPL now prints the `Resume:` command when it exits, which only the
  blocking loop did. REPL tests that ran on the blocking loop run on the REPL.
- **Large images are fitted, not refused, as Claude Code does.** An image read,
  attached, pasted or returned by a tool was refused over `FILE_BYTES_MAX`
  (2 MB) or dropped over `TOOL_MEDIA_MAX`. Now one over 2000 px on a side is
  sent scaled to fit 2000 x 2000, aspect kept, and one over 3.75 MiB is
  re-encoded smaller (palette PNG, then JPEG at quality 80 down to 20, last at
  1000 px wide). The text says what changed and how to map coordinates back
  to the original; the file on disk is never touched. New `js/imagefit.py`.
- **A failed `write` keeps its content; `from_held` finishes it.** Since
  Sep 15, 223 writes failed, and in 111 the model regenerated 80% or more of
  the same content, sometimes 45-80 KB that a local GPU took 20 minutes to
  produce. Now any failed write of at least `HELD_WRITE_MIN` bytes (jail
  refusal, unread file, I/O or encode error, invalid or unparseable
  arguments, write not on the surface) holds the content in
  `~/.js/tmp/held`, and the ERROR names the held id, the finishing call (a
  corrected path under the cwd for a jail refusal) and where the model is.
  Arguments cut off inside `content` hold the part that arrived, finished with
  `from_held` and `append=true`. `HELD_TTL` bounds how long held content stays.
- **`write` replaces a file the model has read without `overwrite=true`.**
  `WRITE_REQUIRE_OVERWRITE` now defaults to off. With it on, a model that had
  read a file and sent its whole replacement was refused for the missing flag,
  and sent the same content again with the flag: in the saved sessions that
  retry went through unchanged 16 times, about 140,000 characters of output
  generated twice. The read is the gate; `set WRITE_REQUIRE_OVERWRITE on`
  brings the flag back.
- **`just install` and `just sync` set up everything js's tools need again.**
  Since 0.2.3 `just install` made the launcher and stopped: no CLI binaries in
  `tools/bin`, no kernel packages, no Pillow, no Playwright and no Chromium, so
  on a fresh checkout `fs_search`, `ast_search`, `browse`, `kernel`, `toolbox`,
  `terminal_snapshot` and `browser_probe` each failed at their first call.
  Both recipes now install the kernel, vision and browser extras, download the
  pinned binaries and fetch Chromium, and the launcher keeps those extras in
  the venv on every start. A musl system goes without the browser extra and
  Chromium. A Termux install carries the base packages and the binaries `pkg`
  provides, names the ones with no Termux release, and finishes. The
  `browser-extra` justfile variable is gone; a missing binary's error says
  `just install` again. Rerun `just install` on a box set up since 0.2.3.

- **A directive that fails expands to nothing; the model never sees it raw.**
  An `!{...}` or ` ```! ` directive that failed to resolve (nonzero exit with
  no stdout, as `rm` of a missing file with `2>/dev/null`; a failed compile; a
  missing interpreter; a timeout; an unknown subsystem; code while inline code
  is off) stayed in the text as written, so a message file handed the model a
  bare command it then ran itself. It now expands to nothing, with the same
  warning on stderr. An unterminated ` ```! ` fence that runs into the next
  fence drops only the directive; the fence after it stays. The env-expanded
  `--printonly=e` preview still shows code directives literally.

- **A Claude model behind an OpenAI-shaped proxy shows its thinking.** Claude
  sends no thinking text unless the request asks for it. On the Anthropic wire
  js asks with `display: summarized`; on the OpenAI wire it asked for nothing,
  so a Claude turn through CLIProxyAPI showed no reasoning and the session kept
  none. A Claude model on a non-Anthropic wire now sends
  `include_reasoning: true`, unless `provider.extra` sets it or effort is off.

- **`~/.js/jsrc` is a commented file again, and `/save` edits it in place.**
  First run writes `js/jsrc.template`: every setting in sections, each with a
  written description, examples and what every level does, all commented out
  at its stock value. `/save` used to replace the whole file with one line per
  setting and copy the old one to `jsrc.bak`; that wiped every comment the
  user had and left a backup nobody asked for. It now uncomments the line of
  each setting not at its stock value (rewriting it when it is already live),
  comments out a live line set back to stock, appends new `on` and `alias`
  lines, and leaves every other line alone. No backup is written. Picking a
  default model in the model picker uncomments `model.id` the same way
  instead of appending a second line.

- **Provider resolution is read once, not once per model call.** The
  models.dev provider table and `logins.toml` were re-read and re-parsed on
  every routing lookup, several times per request; a third of a tool-using
  run's CPU went there. Both are now kept with the identity of the file they
  came from and reused while it is unchanged, so a `js --login` from another
  window is still picked up on the next call.

- **The conversation has two marks.** The input prompt is `❯ ` and a user line
  is drawn behind it in bold; an answer opens with a dim `❮` on its own line.
  An agent's startup user files now show that way as they run: in the REPL as
  its first turn (`^C` cancels it) instead of being drawn after the fact from
  the resume view, and in `-p` mode with `-d`, which also shows the typed
  prompt. A line queued behind a running turn joins the transcript when its
  turn starts, not when it was typed.

- **`just install` sets a box up in one command (`js-z3q`).** The `js` on PATH
  is a launcher in `~/.local/bin` that syncs this checkout's venv against
  `uv.lock` on every start and runs its js, so a new dependency no longer needs
  a reinstall; the uv tool install is gone. The recipe then asks for each key js
  uses that is not set (saved to `~/.js/.env`, mode 600) and, when the default
  model has no provider, for a saved login and model or a new login. A rerun
  asks only about what is still missing.

- **A stock session tag list ships with js (`js-zhy`).** `js/tags.yaml` is read
  when there is no `~/.js/tags.yaml`; a home list replaces it whole.

- **A model stream the connection dropped mid-chunk is retried (`js-lmb`)**, and
  text streamed before a failed turn stays on the REPL screen (`js-c81`).

- **The session picker and session search (`js-1g1.4`, `js-1g1.5`).** A bare
  `js --session` or `/session [query]` in the REPL lists every session newest
  first across directories and agents, branches nested under their parent,
  `•` on the current directory's. `v` cycles flat / by dir / by agent, `b`
  lists messages (Enter branches there, `r` resumes), `i` shows the path,
  model stamps, token estimate and branch parent. Empty, quick, subagent and
  commit runs are hidden until `a`. Enter resumes in the session's own
  directory and agent on its last-stamped model; from the REPL js starts again
  in it. `/` searches: turn counts, dates, `agent:`, `dir:` shell globs,
  `mode:`, `model:`, `tag:`, and words ranked with BM25 over an FTS5 index in
  `~/.js/cache/sessions.sqlite` that every session write updates. `/session`
  no longer prints the file path; `i` shows it.

- **Sessions filed by start directory, with a readable `.txt` (`js-1g1.2`).**
  Sessions live in `~/.js/sessions/<start-dir>/` (the path with `/` and `_` as
  `-`) under names like `2026-09-29T0802-6d65`; subagent runs sit in a folder
  named after their parent session. A `.txt` beside every `.jsonl` is kept in
  step with it: a fixed five-line header, one numbered line per message, tool
  rows as label + command + exit and size, no tool output. Every assistant
  message is stamped with its model, provider and reasoning level, and a resume
  continues on the last stamp. Each start records its mode (`repl`, `-p`,
  `pipe`, `subagent`, `commit`) and command line; a branch records its parent
  and message; `/name` pins a title. `--session NAME` resumes from any
  directory (its own folder first, then all; a name in two folders is refused),
  and a unique tail of a generated name resumes it. `latest.json` and the REPL history moved to
  `~/.js/state/<agent>/`. The home migration files old sessions the same way.

- **The home migration converts agents and keeps links (`js-1g1.1`).** Moved
  agents become `agent.yaml` in the same step, and tools entries that match no
  tool are dropped and printed per agent; `just migrate-agents` does the same
  and also prunes existing `agent.yaml` files. A moved relative symlink is
  rewritten to reach what it reached before. Every start creates each
  directory of the `~/.js` layout.

- **`~/.js` is the one home (`js-l7e.1`).** Config, logins, sessions, state,
  logs, the models.dev cache, notes, plans, probes and js's scratch all live
  under `~/.js/`; `js/paths.py` is the only module that names a location. On
  first start js moves the old XDG config and data directories and
  `~/inbox/agents/js` in, one line per move, once; `just migrate-home` previews
  it and `--apply` runs it by hand. Symlinks move as links, a differing target
  is refused and left in place. The plan tool, browser probes, terminal
  snapshots and kernel images no longer write into the working directory, and
  oversized tool results spill to `~/.js/state/tool-results/`. XDG variables no
  longer move js's home; the `platformdirs` dependency is gone.

- **Built-in skills and user-only skills (`js-czp.1`, `js-czp.2`).** js ships
  nine skills in `js/skills/` (grilling, grill-me, wait-what, diagnosing-bugs,
  code-review, codebase-design, improve-codebase-architecture, handoff,
  wayfinder), vendored from mattpocock/skills with a `SOURCE:` line each; a
  global or project skill of the same name shadows one. `just skills-diff
  [upstream]` shows upstream drift. `disable-model-invocation: true` is now
  honored: such a skill is out of the model's catalog and the `skill` tool
  refuses it; `/skill <name> [request]` in the REPL sends any skill's
  instructions as that turn's message.

- **Removed `--tui` and textual (`js-jwc.5`).** `js/tui.py`, the flag, and the
  textual dependency are gone. The `/model` picker is now prompt_toolkit and
  works under the default non-blocking REPL. Dead `codex_models.py`, the
  `js/tools.py` facade, and the never-emitted `notice`/`subagent`/`idle` events
  are deleted. A failed models.dev refresh is tried once per process and warns
  on one line; a malformed `SKILL.md` warns on one line, once.

- **Tool exchanges at `ui.tools` 0-3 (`js-q7v.3`, `js-knk`).** Level 1 (the
  default) prints one metrics line per exchange; level 2 adds the highlighted
  call and a result preview ending in `...` and shown/total metrics, replacing
  the old `[…truncated]` preview; level 3 prints the whole result. Each
  exchange carries one ASCII `>` marker, so a saved transcript can be grepped
  for it; the `▸`/`◂` glyphs are gone. Tool output, tool arguments and model
  text pass through `clean()`, which strips escape sequences and control bytes,
  so a model catting a binary no longer leaves the terminal needing `reset`.

- **Markdown answers (`js-d6m.3`).** On a terminal, finished Markdown blocks are
  rendered once and committed; only the last block is live. `ui.markdown off`
  or a non-terminal stdout writes plain text.

- **Reasoning on screen (`js-q7v.2`).** Thinking now streams separately from the
  answer and stays visible by default. `/set ui.reasoning 0–3` controls display;
  the standard async screen supports auto-collapse and Ctrl-R expansion without
  disturbing input. One-shot/blocking modes use stderr. Reasoning stays out of
  the human answer transcript but remains in append-only session history,
  including partial thoughts received before cancellation.

- **Review corrections for local inference.** Local/custom chat-completions
  endpoints receive the parser-recognized `reasoning_content` field. Vision
  respects merged CLI/live settings, including unset-to-detection behavior.
  Context probes retain model IDs whose apparent vendor prefix differs from
  the explicitly selected provider, including multi-model endpoint listings.
  Default xAI endpoints retain their SDK reasoning format, while operator-hosted
  endpoints use the adapter even at their default URLs. Explicit OpenAI default
  URLs bypass local context probing.

- **Reasoning replay on OpenAI-compatible endpoints.** Live turns and resumed
  sessions now retain tool-free assistant reasoning for prefix-stable replay on
  llama.cpp and other chat-completions transports. Compaction rebuilds and child
  sessions preserve it too; native-provider behavior and GLM rejection handling
  remain unchanged. The session journal remains append-only.

- **Streaming without inference overrides.** Optional stream `params` now defaults to `None`, fixing the missing keyword-only argument error when no inference parameters are configured.

### Added

- **`model.vision` knob.** Whether `read` sends image bytes is now a registered
  setting: `/set model.vision on|off` overrides per-model detection for the
  session and persists through `/save`. `JS_VISION` remains the env alias;
  CLI extras and live settings take precedence. Unset falls back to models.dev
  modalities and the curated name hints.
- **Pinned tool-binary installer.** `just install` now downloads checksummed
  ripgrep, ast-grep, and obscura release assets into ignored `js/tools`, and
  reports the system aria2c used for those release-asset transfers. obscura is
  pinned to the stealth build, which carries TLS impersonation alongside the
  browser fingerprint, and installs the `obscura-worker` binary it spawns. `fs_search` and `browse` prefer these
  absolute managed paths, with PATH used only as the documented pre-install
  fallback.
- **aria2c transfer engine.** GET downloads from `fetch`, including saved,
  binary, and oversized responses, now use segmented, retrying, resumable
  aria2c transfers with atomic publication and the existing size/time limits.
  The pinned tool-binary installer uses the same engine. A missing aria2c emits
  a visible warning and retains the urllib behavior.
- **Two-tool mode: `kernel` and `toolbox`.** A second, separate side of js. `kernel` executes Python in a persistent IPython kernel — one per session, so a function defined in call 3 is callable in call 30 — and nothing else: it does not save, load, or version anything. Every result carries a `NAMESPACE` line re-derived from the live kernel, which is what keeps the agent's own tools visible after compaction has eaten the transcript that defined them. A cell over its timeout is interrupted with SIGINT, never restarted, so a runaway loop costs the cell and not the session. A kernel that dies is reported, naming the cell, instead of blocking until the deadline. Image output lands in `.js/kernel/` as artifact files and the kernel process's own stderr goes to `.js/kernel/kernel.log` rather than the operator's terminal.
- **`toolbox`: tools that outlive the session.** The learning layer on top of `kernel`, so a tool a weak local model writes on Monday is loadable, refinable, and re-saveable by a stronger model on Tuesday. Each tool is one file with a machine-readable provenance header carrying a per-revision `{date, model, note, revision}` history. `save` never overwrites — revision N is archived to `.history/<name>.rN.py` — and `restore` rolls back by writing the old body as a *new* revision, so history is append-only. `save` also resolves the definition's free names against the live kernel and hoists the `import` lines it needs into the file, warning by name about anything it could not resolve; without that, a saved tool referencing a module imported in another cell `NameError`ed the moment its session ended. `load` execs each file in its own try/except, so one broken tool costs one tool.
- **Rendering for the two-tool mode, at three verbosities.** Both tools render what happened to the terminal with rich, on stderr so piped output still works: `quiet` (errors and interrupts), `normal` (code, output, elapsed, namespace), `verbose` (streams split apart plus kernel lifecycle). `set kernel.verbosity` sets the baseline and each call's `verbosity` parameter overrides it; `set kernel.render_max_lines` (default 24) caps each rendered section with the hidden count shown. Verbosity governs the terminal only — the model always receives the full result, because a display knob able to delete the `NAMESPACE` line would break the feature.
- **The `twotool` agent.** `js --agent twotool` ships the mode assembled: `kernel`, `toolbox`, `shell`, nothing else. `jupyter_client`, `ipykernel`, and the already-imported `rich` are now declared dependencies; if an environment lacks the Jupyter packages the tools return one ERROR naming them instead of a traceback.
- **Lazy MCP host integration.** Added configured stdio and streamable-HTTP servers, per-agent server/tool policy, canonical discovery/resource/prompt controls, namespaced remote tools, turn-scoped schema loading and refresh, reconnect-safe transport handling, credential redaction, and fully offline end-to-end and prompt-budget coverage.
- **Persistent interactive terminal tools.** Added `terminal_session` for starting and driving isolated real PTYs across tool calls and `terminal_snapshot` for rendering their current screen as a PNG when layout, colour, wrapping, or clipping matters.
- **Pixel-level browser probing.** Added `browser_probe` to serve local HTML or open HTTP(S) pages in Playwright Chromium, interact with visible controls, capture page or canvas frames, and report WebGL, visual-change, console, and page-error measurements.
- **Interactive-tool regression coverage.** Added tests for canonical registry names and schemas, persistent and context-isolated PTY sessions, PNG terminal snapshots, and local browser interactions with screenshot and error reporting.
- **Context-budget accounting for provider requests.** Added `js/context_budget.py` with deterministic token estimation, provider-usage anchoring, output/buffer reserve accounting, and regression tests so compaction decisions can reason about the full model-visible request instead of only the previous turn.
- **Preflight, mid-turn, and overflow-recovery compaction.** Runtime turns now compact before an oversized request is sent, between tool-result follow-up calls when context grows during a turn, and once after provider context-overflow errors before durable side effects begin; `compact.buffer_tokens` configures extra reserved headroom.
- **Compaction and modularity planning documents.** Added audits for compaction gaps, harness-wide gaps, and a lean-core extension roadmap so future work has explicit reference comparisons and priorities.
- **Tool-call argument JSON helpers extracted into `js/tool_args.py`.** The `repair_jsonish`, canonicalization, and SDK-safe sanitization logic previously inlined in `runtime.py` now lives in a dedicated module with explicit public API: `repair_jsonish()`, `is_json_object()`, `canonical_tool_args()`, and `sdk_safe_tool_args()`. Used by both `runtime.py` (dispatch/history replay) and `model_client.py` (SDK message construction).
- **Incomplete-reason and token tracking on `ToolContext`.** `last_incomplete_reason`, `last_output_tokens`, `last_max_output_tokens` fields are now set on `T.DEFAULT_CONTEXT` after each turn, so downstream logic (auto-compaction, telemetry) can inspect why a response ended and what was produced.
- **Truncated tool-call arguments from incomplete responses are dropped instead of dispatched.** When a response ends with `incomplete:max_output_tokens` (or similar) and any pending tool call has malformed/dangling argument JSON, the tool calls are silently dropped and a user-facing notice is emitted explaining why. A telemetry event `tool_call_dropped` fires so integrations can observe the truncation.
- **Auto-compaction triggers after two consecutive max-output-token incomplete responses.** `_maybe_auto_compact` now detects when the last two turns both ended with `max_output_tokens` or similar length-related incomplete reasons (via `_is_max_output_incomplete`), and forces a compaction even when the context fullness is zero or below the usual trigger threshold. A status message is printed and the counter resets after the forced compaction.
- **`_fetch_model_ids` internal helper in `logins.py`.** The shared model-fetching logic (codex-detour, provider resolution, endoint assertion, SDK list call) is extracted into a single private helper consumed by both `fetch_models` and `fetch_models_with_metadata`, removing the code duplication that caused metadata to be fetched with a potentially stale provider definition.
- **`/compact -m <model>` picks the summarizer for one manual compaction.** The flag overrides `compact.model` for that compaction alone and is leading-only, because the rest of the line is focus text. Auto-compaction still reads `compact.model`, whose default stays `same` (the active model).

### Changed

- **The `task` tool no longer writes the worker's prompt for it.** A subagent's system prompt is now exactly its own prompt file. The harness used to append a paragraph after it — "You are a fresh non-interactive worker agent", "Keep your final answer compressed: outcome, changed files if any, commands run, blockers", "Do not ask follow-up questions unless the task is impossible without operator input" — which landed later in the prompt than the agent's own delivery rule and asked for the extra lines an agent like `summarizer` forbids ("your reply is one line: the path to that file"). Recency gave the harness text the win. The caller writing the shape into `tasks`, or the agent declaring it in its own prompt, is now the only source. `agent_id` and `session_id` were already on the child's `ToolContext`, and nothing read the prompt copy of them.
- **`patch` absorbed `multi_patch`; there is now one edit tool.** `patch` keeps its scalar `old_string`/`new_string` form and also accepts an `edits` array, applied in order with each edit seeing the previous one's result. The array is atomic: a miss, an ambiguous match, or a no-op anywhere in it writes nothing and returns an error naming the offending edit by position. Passing both forms in one call is an error rather than a silent precedence rule. `multi_patch`, its description file, and its `prompts/defaultagent` selector entry are removed. The two tools had drifted. `multi_patch` was missing the `old_string == new_string` guard, so a no-op edit reported `1 edits` with an empty diff and the model believed a change had landed. That guard now runs for every edit in the list.
- **Interactive and visual tooling is part of the default registry.** Registered the PTY and browser probes, added their model-facing contracts and public reference documentation, promoted Pillow alongside pexpect and pyte to runtime dependencies, and added Playwright through the automatically selected browser extra.
- **`_dispatch_batch` now uses explicit `ThreadPoolExecutor` with guaranteed cleanup.** Replaced `functools.partial` + `loop.run_in_executor` with direct `ThreadPoolExecutor` construction and a `finally` block that calls `executor.shutdown(wait=True)`, so leaf-tool threads are reliably joined before the coroutine returns even when fan-out tasks raise.
- **`_login_for_provider` validates API key before constructing a `Login`.** The API key is resolved early via `providers.provider_api_key` and checked against `provider_def.requires_api_key`. A missing required key now raises a `ValueError` with a clear message suggesting `--login` or `set provider.api_key`, rather than passing `None` through to a confusing downstream failure.
- **`_canonical_tool_args` and `_repair_jsonish` delegate to `tool_args` module.** Inline implementations in `runtime.py` now call through to the extracted module; behavior is unchanged.
- **`history_to_ai_messages` uses `tool_args.sdk_safe_tool_args`.** Tool-call arguments in persisted history are sanitized through the new module so the SDK integrity pass always receives valid JSON objects.
- **`test_run_turn_hydrates_tool_context_caps_from_config` assertion tightened.** The truncation check now also requires the `[truncated: limits.max_bash_output_bytes (3) reached]` marker in the result string, matching the actual capped-process output format.

### Fixed

- **`just sync` failed on musl Linux because Playwright has no musllinux distribution.** Moved the browser backend to an optional extra, made `just` select it automatically on supported libc targets, and skip only the Playwright integration test when the backend cannot be installed.
- **Test `test_run_turn_hydrates_tool_context_caps_from_config` assertion was too loose.** The old assertion only checked for `"--- stdout ---\nabc"` in the result; the capped subprocess runner appends a truncation marker that the assertion now also verifies, preventing false passes when the truncation message is absent.

### Added

- **11 self-hosted local provider definitions.** New built-in `ProviderDef` entries for vllm, lmstudio, koboldcpp, text-generation-webui, localai, tabbyapi, tgi, sglang, llamafile, jan, and xinference — each with sensible defaults for port, env vars, and aliases.
- **`variable_endpoint` flag on ProviderDef.** Marks providers whose endpoint address changes per box/run, separate from `local`, so the Base URL prompt is never skipped for these providers.
- **`shape_provider_id` on Login.** The login picker offered shape choices (openai-completions, openai-responses, anthropic-custom, cliproxyapi) but was discarding the choice at storage. Now the chosen shape is persisted in `logins.toml` and used by the provider resolver to pick the correct transport, so an openai-responses login no longer collapses to completions on reload.
- **Server model metadata cached during login.** When logging in to an OpenAI-compatible endpoint, `/v1/models` metadata is fetched to harvest per-model served limits (`context_window`, `max_output_tokens`, `training_context_window`). These are cached alongside the model list and used by the runtime to prefer the server's advertised limits over the catalog's training-only hints. `ModelCacheMetadata`, `fetch_models_with_metadata`, and `test_login_with_metadata` added.
- **Friendly provider errors at the model_client boundary.** Raw SDK exceptions (missing API key, unknown provider id, authentication failure, connection error) are wrapped into one-line actionable messages with suggested next steps. `FriendlyProviderError` extends `ProviderNotLoggedInError` so existing error formatting passes it through cleanly.
- **Visible-screen transcript logging.** The operator's terminal output (user input in REPL/one-shot mode, streamed assistant text, final answers, error messages, and the startup banner) is now recorded to `transcript/<agent>/<session>.log` under the js data directory, with IRC-style `<KING>` and `<APE>` speaker tags for user and assistant turns. ANSI escape codes are stripped so the log is plain text. Controlled by `runtime.transcript_log` (default on) and `runtime.transcript_log_dir` knobs; same shape as the existing debug autolog but records what the user saw, not the raw request trace.
- **Debug trace autolog.** Full request traces (unclipped system prompt, tool schemas, and per-call messages) are appended to `logs/<agent>/<session>.log` by default, with `runtime.debug_autolog` and `runtime.debug_autolog_dir` knobs; the terminal still only shows the concise trace when `-d` is used.
- **Effective settings save.** `/save` writes the live REPL configuration back to the global `jsrc`, including off-store values such as the current model, provider login, and sampling overrides, while backing up the previous file.
- **Commit-agent worktree snapshots.** `js --commit` saves tracked diffs and untracked files under `commit-backups/` before the commit agent touches a dirty tree, keeping the latest snapshots for recovery.
- **Safe commit-message helper.** `js.commit_helper commit <message-file>` commits staged changes with a message read verbatim from a file, including markdown headers and shell-looking text.
- **Capped subprocess runner shared across all shell paths.** `_run_capped` with `CappedProcessResult` is extracted from `js/toolkit/process_net.py` into `js/capped_process.py` and used in the shell tool, the compact pre-hook, and all prompt-expansion directives (`!{sh}`, `!{bash}`, `!{python}`, `!{node}`, `!{c}`, and fenced code blocks), so every subprocess path respects `limits.max_bash_output_bytes` with a `[truncated: ...]` marker instead of buffering unlimited output.
- **Provider validation at set time.** `set provider.id` now rejects unknown provider ids with a clear error; `set provider.base_url` rejects values without an http(s) scheme. Invalid env-var overrides (`JS_PROVIDER`, `JS_BASE_URL`) now print a warning to stderr instead of silently skipping.
- **Regression coverage for capped shell output.** Added a test proving the capped reader holds memory at the cap while draining to EOF, preventing OOM from runaway commands.
- **Regression coverage for byte-limited UTF-8 previews.** Added tests proving attachment sniffing and artifact previews survive when a byte cap splits a multibyte character.
- **Regression coverage for non-blocking state commands.** Added tests for detecting `/reset`, `/wipe`, and `/compact` commands that would mutate live turn state.
- **Regression coverage for drain staging collisions.** Added a test proving split text files with the same name in different inbox subdirectories keep distinct staged pieces.
- **Regression coverage for post-heal memory marks.** Added tests showing rollback and compaction markers keep the intended messages after orphaned tool calls are healed.
- **Regression coverage for OpenAI-compatible sampling extras.** Added tests proving `top_k` and `repetition_penalty` stay in raw `extra_body` while accepted sampling knobs remain structured.
- **Regression coverage for symlinked undo snapshots.** Added a test proving `undo` can restore a removed file when the removal path crosses a symlinked parent.
- **Regression coverage for wiki conversion edge cases.** Added tests for stale LibreOffice output and binary paths whose names contain the word `text`.
- **Non-blocking job controls.** Added `/jobs` and `/cancel [id]` REPL commands so `js --nonblocking` users can inspect running turns/subagents and cancel a specific job or the active turn without leaving the session.
- **Non-blocking job command tests.** Added command-level coverage for listing jobs, cancelling active turns or explicit ids, and handling invalid or missing targets.
- **Non-blocking REPL integration tests.** Added headless coverage for the async REPL path so a real queued turn persists messages and blank input exits cleanly without launching prompt_toolkit terminal machinery.
- **Experimental non-blocking REPL mode.** Added `js --nonblocking` so interactive input stays live while a turn streams on a shared async loop, with Ctrl-C cancelling the active turn instead of exiting the process.
- **Supervisor fan-out tests.** Added coverage for subagent fan-out through the live supervisor ramp, including cancelable job registration and per-task error reporting.
- **Supervisor job registry.** Added a single-loop supervisor for tracking, cancelling, and cross-thread scheduling turn and subagent tasks, with tests covering lifecycle cleanup and cancellation semantics for the non-blocking REPL work.
- **Non-blocking output event contract.** Added the `OutputEvent` data shape, stdout sink fallback, agent identity helper, and design notes for the future non-blocking/windowed runtime so output can move toward structured events without changing current default behavior.
- **Claude Code repo guidance.** `CLAUDE.md` now documents the local workflow, command entry points, architecture map, and project landmines so Claude-based agents start with the same operating rules as the rest of the harness.
- **Configurable inline prompt expansion timeout.** Inline code directives now default to 300 seconds and can be tuned with `limits.inline_code_timeout_s` or `JS_INLINE_CODE_TIMEOUT`, so slower prompt assembly commands can complete without hard-coded limits.
- **`js --login` model curation.** After fetching a provider's live model list, a spacebar checklist lets you keep only the models you want cached for `/model` and `--list-models` (all preselected, so a bare Enter keeps everything; `a`/`n` select/clear all). Each row is tagged with its wire dialect from models.dev `provider_config.npm` (e.g. `anthropic` vs `openai`), so a multi-endpoint gateway's anthropic-only models are visible at a glance. A free-text line adds ids the endpoint omitted. Falls back to caching the full list when there's no TTY (piped logins).
- **`--list-models [PROVIDER]`.** Print a concise `provider/model`-per-line list for every saved login (or one named provider), served from the model cache for offline speed, so external pickers and shell users can discover valid model flags without digging through JSON.
- **REPL Tab completion.** Tab completes by prefix (never fuzzy) with a rotating menu: commands at line-start (a slashless word gets an implicit `/`, so `comp`→`/compact`), `/set`/`/show` knob keys, `/login`/`/provider` names, file paths for `/…`/`@…` tokens, and hunspell spelling suggestions for prose words. Tab-triggered only (`complete_while_typing=False`).
- **`/login <name> [apikey] [baseurl] [provider]`.** Build and persist a named login inline — a custom name with an explicit transport (e.g. a local vLLM endpoint as `openai`), or a known provider that infers its own type. Bare `/login <name>` still loads a saved login.
- **`/compact-auto on|off`.** Real handler that toggles `compact.auto` live (it was advertised in help with no handler before).
- **`/load <file>` ircII-style script loading.** Load slashless command scripts from the REPL or nested within other scripts. Script files accept `set`, `show`, `load` (nested, resolved relative to the containing script), and `on` — the same command surface as the REPL minus provider commands. Cycle detection and a depth limit guard against runaway nesting.
- **`/on [event handler]` typed event hooks.** Register and inspect named event hooks against the runtime event stream. Canonical events include `turn_start`, `turn_end`, `prompt`, `stream`, `response`, `tool_call`, `tool_result`, `error`, and more. The `^` prefix marks a hook as suppressive. The runtime now emits these events at the appropriate lifecycle points and executes handlers through the slash/setcmd command surface (`set`, `show`, `load`, `on`). Handler failures are captured as event results/debug telemetry instead of aborting turns, and nested dispatch is guarded.
- **Ruff lint/format dev tooling.** Ruff lives in a `uv` dev dependency-group
  so `uv sync` puts it on the project venv PATH (agents can call `ruff check` /
  `ruff format` through the shell tool directly); config in `[tool.ruff]` (line
  length 100, `js/toolkit/wiki/prompts.py` excluded as a prompt-template
  builder). A `mypy` pass was tried and dropped — it flooded the dynamic
  codebase (ToolContext dynamic attrs, `**kwargs` splats, implicit optionals)
  with unactionable errors.
- **tok/s in the tool-call debug trace.** The `-d`/`--debug` per-call finish line now reports output tokens and tokens/sec (`{out} tok  {tps:.1f} tok/s`) alongside elapsed ms and tool-call count.
- **`JS_*` sampling overrides.** Pin sampling for a run without editing config: `JS_TEMP`, `JS_TOPP`, `JS_PRPEN` ride top-level (OpenAI-standard); `JS_TOPK`, `JS_REPPEN` ride `extra_body` (vLLM extensions) and merge with any provider extras (e.g. DeepSeek `max_reasoning_tokens`). Unset = send nothing and defer to the backend/model default. Swaps qwen coding (`0.6/20/0.95/1.0/0.0`) vs creative (`1.0/20/0.95/1.1/1.5`) presets per invocation.
- **`justfile` task runner over `uv run`.** `run`/`drain`/`commit` (pass-through), `sync` (rebuild env from `uv.lock`), `test` + focused suites + `test-file`/`test-mark`/`test-live`, `lint`/`fix`/`format`/`check`, `build`/`lock`/`upgrade`/`clean`/`shell` — replaces the `.venv/bin/js` + manual pip dance.
- **The `js` harness.** A terminal LLM agent you run as a bare command from any
  directory: an interactive REPL with slash commands and real arrow-key history,
  a one-shot `js -p "prompt"` mode, stdin piping (`echo prompt | js`), and
  `--no-save`/`-n`, `--agent`, `--session`, `--debug`, and continuation flags.
  Turns stream through a provider boundary that aggregates tool-call fragments as
  they arrive and classifies failures (retriable transport errors back off and
  retry; auth/bad-request errors abort the turn cleanly; a crash inside a tool is
  handed back to the model as a result so it can self-correct).
- **Persistent sessions.** Every turn is appended to a per-session JSONL file
  under an `fcntl` lock with `fsync`, schema versioning, and control marks, so
  two shells can't tear each other's lines and a crash mid-write can't leave a
  half-record. Sessions get unique timestamped ids, are load-only, and any past
  session can be reopened and continued.
- **Tool runtime and the canonical tool surface.** A dataclass tool registry
  that auto-derives each tool's schema, drops unknown arguments instead of
  crashing, and coerces mistyped ones. Guardrails include read-before-overwrite
  enforcement, anchored reads, exact patching, undo snapshots, and search
  deduplication. The core surface is `read`, `write`, `fs_search`, `sem_search`,
  `patch`/`multi_patch`, `undo`, `shell`, `fetch`, `followup`, `plan`, `skill`,
  `todo_write`/`todo_read`, and `task`.
- **Tool definitions rework.** Tool descriptions became model-facing `*.md`
  contract files, image and PDF reading was added, and tool parameters were
  reshaped to the Forge shape. (The transitional `fs_*` names were retired in the
  same pass; see Removed.)
- **Subagents via `task` and generated agent tools.** `task` spawns concurrent
  worker turns: every task string inside one call runs in a thread pool, and
  multiple `task` calls in one turn dispatch concurrently, with stable result
  ordering. Work is bounded by a concurrency cap, a per-job timeout, and a
  recursion-depth limit (`limits.task_max_depth`, default 2). A failed child
  returns `ERROR ...` without sinking its siblings. Each prompt directory also
  becomes a direct agent tool (`autocoder`, `commit` by default). Children load
  their own prompt and select their own tools — they never inherit the parent's
  tool surface, read set, undo snapshots, todos, or search cache.
- **Wiki mode.** Maintain local Obsidian-style vaults through deterministic
  `wiki_*` tools and `js --wiki=<modes> --vault=<v>`. `ingest` writes one source
  page per raw unit (plus candidate entity/concept lists); `synthesize` owns the
  shared entity/concept and cross-source synthesis pages; `query` answers from
  the vault; `lint` checks vault health. The two write modes are enforced at the
  tool layer so a cheap model in a wide fleet physically cannot write a shared
  page during ingest, making parallel ingest fleets disjoint and safe. Includes
  single-file ingest (`js --wiki=ingest --vault=<v> <FILE>`), orphan self-heal,
  file conversion (PDF/office/HTML/image/audio via
  pdftotext/pandoc/soffice/tesseract/ffprobe), qmd-backed search, and a
  vault-level lock that serializes only the shared log/commit moments.
- **`js-drain`.** Drain a wiki inbox or any folder (`-f DIR`) into a vault as
  sequential `js --wiki=ingest` jobs sized to the active model's context window:
  small files are packed into bundle jobs, large text is split line-aligned, and
  binaries pass whole. Originals are left in place by default and only moved to
  `Clippings/` with `-a` after every job covering them succeeds. Adds Ralph mode
  (`-R`, whole-file jobs), a `-l N` job limit for smoke tests, a live in-place
  TUI on a TTY (line-per-event when piped), and an end-of-run failed/interrupted
  summary with a copy-paste retry command per failure. A clean drain exits `0`;
  any failure exits `1`.
- **Artifact mode.** Curate and query a local artifact library through
  `artifact_*` tools and `js --artifact=<modes>`: `curate`, `digest`, `query`,
  and `lint`, organized over stable broad topic shelves and driven through the
  external `artifact` CLI.
- **Inline prompt directives.** The assembled system prompt expands `{{VAR}}`,
  `!{env NAME}`, and `!{file PATH}` (all always on), plus `!{sh ...}`/
  `!{python ...}`/`!{node ...}`/`!{c ...}` and fenced ` ```!lang ` blocks that
  run a subsystem and inject its stdout. Code-running directives are gated behind
  `--dangerously-evaluate-inline-code`. Expansion is single-pass and
  injection-safe (subsystem output is never re-scanned).
- **Vision support.** Robust image/PDF detection driven by a model-name
  heuristic (overridable with `JS_VISION`); when enabled, `read` sends image
  bytes for that one turn while session history keeps only a text stub, so a
  base64 image is billed once instead of resent on every following turn.
- **Config is a `set`-script now, not TOML.** The whole config system is one
  mechanism: `set <key> <value>`. Every knob is defined once in a registry in
  `js/settings.py` — its key, type, default, env var, and how it shows when
  empty. That one registry builds the env layer, the first-run file, the
  `set`/`show` commands, and the docs, so they can't fall out of sync. The
  config file is a plain list of `set` lines read at startup: global
  `~/.config/js/jsrc`, project `.js/jsrc`, local `.js/jsrc.local` (low to high,
  then env vars, then `--extra`). TOML is gone — deleted `_KNOWN_KEYS`,
  `_ENV_OVERRIDES`, the TOML loader, and `docs/config.example.toml`.
  `js --migrate-config` rewrites an old `config.toml` as a `jsrc` once, then you
  delete the old file; that flag goes away in 2 releases. The same `set` works
  live in the REPL (`/set`), and `/show` lists every knob and its current value.
  Empty states mean what they say: `off` = boolean off, `<none>` = nothing set,
  `<unset>` = not sent so the provider default wins; `provider.api_key` shows
  `<set>`, never the key. Registered the knobs the old list never had but the
  code already reads — `compact.auto`, `compact.model`,
  `compact.summary_max_tokens`, `subagents.prefer_inherit`,
  `subagents.lock_model`, `tools.alias_profiles`. Fixed `/set debug`, which used
  to silently flip `trace` instead.
- **Agent config out of markdown, into `00-tools.yaml`.** An agent's tools,
  model, and sampling live in a plain YAML `00-tools.yaml` now — config only, no
  prompt text. The prompt stays in `01-prompt.md`. An old `00-tools.md` with
  `---` frontmatter still loads for 2 releases and prints a one-time deprecation
  note.
- **Append-only compaction.** `/compact [focus]`, `/compact up to here`, and
  offline `js --compact <session>` append a compaction mark instead of rewriting
  the JSONL; on load the mark rebuilds context as the system prompt, one
  `<compaction-summary>` user message, and a verbatim recent tail whose boundary
  backs up so an assistant `tool_calls` message is never split from its results.
  Post-turn auto-compaction triggers on context fullness, with stream usage
  capture and cache-token normalization for DeepSeek and OpenAI usage shapes. An
  optional `set compact.pre_hook` can steer the summary.
- **Layered agent prompts.** Prompt directories are discovered from repo
  `prompts/`, global `agents/` in the platform config dir, and project
  `.js/agents/`, with project scope winning over global winning over repo.
  Global then project `AGENTS.md`/`AGENTS.local.md` are prepended to every main
  and subagent prompt. Bundled prompt dirs: `defaultagent`, `autocoder`,
  `commit`.
- **Provider login flow.** `js --login` opens a registry picker of saved,
  env-configured, and known providers; `js --login <provider>` validates the
  credential by listing models and saves it to `~/.config/js/logins.toml` with
  the model list cached in `~/.config/js/models-cache.json`. Multiple providers
  can be logged in at once; `js --logout <provider>` removes a login and its
  cache. A `<add custom provider>` option saves arbitrary providers backed by an
  `openai-completions`/`openai-responses`/`anthropic` API shape.
- **REPL model picker.** `/model` and `/pick-model` open a Textual picker
  showing saved logins and their cached models. Quick in-session switching is
  available via `/provider`, `/baseurl`, `/apikey`, `/login`, `/logout`,
  `/models`, and `/model model/id`.
- **First-class local and custom provider shortcuts** so they appear in
  `js --login`, REPL `/provider`, and the picker without configuring a custom
  provider first: local `llama.cpp` (`http://127.0.0.1:8080/v1`), Ollama
  (`http://127.0.0.1:11434/v1`), and Xiaomi MiMo API and Token-Plan endpoints.
- **OpenAI Codex OAuth provider.** `js --login openai-codex` runs the browser
  PKCE flow and `js --login openai-codex-device` runs device-code auth; the
  runtime talks to the Codex Responses endpoint with refreshable ChatGPT OAuth
  tokens kept only in the private login store.
- **models.dev model catalog.** js keeps a writable local mirror of the
  models.dev catalog under platform data, uses it to size max-output and
  compaction context windows, auto-refreshes when it is older than 72 hours, and
  exposes `js --refresh-model-catalog` / REPL `/refresh-model-catalog` to force
  it.
- **`JS_REASONING` env override** for `model.reasoning_effort`, matching
  `--reasoning` and REPL `/set reasoning`.
- **`-q`/`--quiet` flag** to suppress the "Continue: ..." resume hint after
  one-shot prompt mode.
- **Richer `-d` debug trace and `--debug-file PATH`.** Debug runs show a run
  header (model, endpoint, output cap, effort, vision, tool count), per-call
  timing, and the full system prompt / tool schemas / messages sent each call;
  `--debug-file` sends that trace to a file while keeping the clean answer on
  stdout. Wiki tools also print concise `[wiki]` progress to stderr during
  `--wiki` runs.
- **JSON bridge commands** for external pickers: `--providers-json`,
  `--logins-json`, and `--models-json <provider>`, each printing a single line.
- **Documentation.** README, full harness docs (wiki, drain, artifact,
  subagents, tool system, configuration/sessions, inline directives, models and
  providers, technical and user guides), an annotated `config.example.toml`, and
  agent-skill docs (issue tracker, triage labels, domain).
- **CLAUDE.md "quick do shit" agent mode** — a hard cap on ceremony when the
  operator signals urgency — and commit-policy guidance teaching the commit
  agent to write operator-readable changelog entries (lead with what broke, then
  what now works) instead of restating the diff.

- **Deterministic commit helper (`js.commit_helper`).** Two subcommands run from inside a repo: `survey` produces one compact snapshot (branch, porcelain status, every diff hunk numbered per file, untracked files, recent log) so the commit agent reads once instead of probing; `stage <file> <hunks|all>` stages exactly the named hunks via `git apply --cached --recount` (or `git add` for new files), replacing the fragile interactive `git add -p` dance with deterministic git plumbing.
- **`--preset NAME[,NAME...]` flag.** Layer `jsrc.<name>` files on top of base config in order (last wins); project `.js/jsrc.<name>` overrides global `jsrc.<name>`. Repeatable and comma-list, so `--preset fast,debug` stacks both.
- **`/set -key` knob clearing.** `/set -sampling.temperature` (with a leading dash) clears the knob back to its default instead of lingering at the last live-set value; works for any registered or dotted knob.
- **`runtime.allow_inline_code` config knob.** Inline-code eval (`!{sh|python|...}`) is now a real jsrc/env knob (`JS_ALLOW_INLINE_CODE`) instead of only the `--dangerously-evaluate-inline-code` CLI flag.
- **Canonical `JS_<DOTTED>` env vars for every knob.** `JS_SAMPLING_TOP_P`, `JS_LIMITS_MAX_READ_LINES` etc. work alongside any hand-picked short alias; the short alias wins when both are set.
- **`just install` / `just uninstall` recipes.** `just install` puts `js` + `js-drain` on PATH via `uv tool install --editable` so they track the working tree; `just uninstall` removes them.
- **Model picker persistence.** `/model` and `/pick-model` now write the selected model as `set model.id provider/model` in the global jsrc, so the choice survives restarts and boot-time config picks it up.
- **Subagent model control with sampling frontmatter and conditional tool descriptions.** `prefer_inherit` and `lock_subagent_model` config knobs control whether subagents inherit the parent model or use their own frontmatter primary. Agent `00-tools.yaml` carries `sampling:` (temperature, top_p, top_k, repetition_penalty, presence_penalty) as a typed object, plus `model:` and `secondary_model:` (a marked no-op stub for a future non-config flag). Tool descriptions support `<!--if:FLAG-->...<!--endif-->` conditional blocks so the task tool's `model` section and schema both vanish when subagent model override is locked off. Subagent model precedence: tool-call `model` arg (unless locked) → inherit parent (if `prefer_inherit`) → frontmatter primary → parent model fallback.
- **`--bench AGENT` mode.** Runs each `NN-benchmark.md` turn on a clean slate (fresh context, no session), measuring TTFT, tok/s, and wall-clock turn time. The persona is rebuilt per benchmark; benchmarks never see each other. Max tokens resolve per turn: `--max-out` > per-benchmark frontmatter > agent `00-tools.yaml` default.
- **`--stats-json PATH` and `--stats-csv PATH`.** Write per-turn timing and token statistics (TTFT, tok/s, turn time, output/prompt/cached tokens) for both normal one-shot runs and `--bench` mode, using the same aggregation code path.
- **Agent-default `max_tokens` cap from `00-tools.yaml`.** The agent manifest's `max_tokens:` field becomes the per-call output cap for one-shot, REPL, and bench runs. Config, `JS_MAX_OUTPUT_TOKENS`, and `--max-out` all override it; `-1` means uncapped (fall back to the provider/metadata default).
- **REPL Ctrl-C keeps partial work when the turn produced output.** When an interrupt lands after the model emitted assistant or tool messages, the partial turn is persisted (with orphaned tool calls healed in memory) and survives a session reload. A bare user prompt with no model output is still dropped cleanly.

### Changed

- **`/set` and `/show` display effective live values.** Read-only settings views now annotate values supplied by flags, saved logins, agent sampling, or env aliases, so the displayed configuration matches the next turn instead of only the stored `jsrc` layer.
- **Commit agent model is pinned.** The bundled commit agent now uses `deepseek/deepseek-v4-flash` by default instead of inheriting a potentially unsuitable saved model.
- **Local Claude editor state is ignored.** The root `.claude/` directory is ignored again so local Claude workspace files do not appear as repo changes.
- **Login model curation preselects freshly fetched models.** The interactive checklist now preselects models returned by the live provider listing (and shows stale cached-only rows as unselected), so a bare Enter on first login keeps all fetched models instead of caching zero.
- **Commit-safety design notes are backfilled.** `PLAN.md` records the P0 root causes found during the commit-session autopsy, including stale model precedence and commit-agent worktree destruction risks.
- **`show <key>` output includes the setting's doc string.** The single-key variant now prints the setting's documentation on a second line below the value, so users can see what a knob does without leaving the REPL.
- **`just install` now catches stale or shadowed launchers.** After reinstalling, the recipe verifies that the `js` command on `PATH` imports this working tree so users do not keep running an old or foreign install by mistake.
- **Inline-code documentation matches default-on execution.** Operator docs and repo guidance now describe `runtime.allow_inline_code` as enabled by default, `--im-a-pussy` / `JS_ALLOW_INLINE_CODE=0` as opt-outs, literal directive escaping, and non-fatal expansion failures so users understand the current prompt-security model.
- **Claude local configuration can be tracked deliberately.** The root `.claude/` directory is no longer ignored, so project-specific Claude settings and guidance can be reviewed and committed when they are real repo work.
- **Commit-agent subject guidance.** Claude Code repo instructions now require plain-English commit subjects so automated commits keep the owner's voice instead of leaking conventional-commit syntax.
- **Non-blocking window design plan.** Updated the design notes to reflect the completed async runtime and shared-loop supervisor, replacing the old worker-thread build path with the next output-event wiring step.
- **Subagent fan-out scheduling.** Subagent tasks now run as async turns gathered on the active REPL supervisor when present, keeping child jobs visible and cancelable while preserving ordered results outside the REPL.
- **Runtime turns can run without blocking the shared event loop.** `run_turn_async` now awaits async model streaming, uses non-blocking retry sleeps, and dispatches synchronous tools through an executor; the existing `run_turn` remains a sync wrapper for current CLI and subagent callers while tests patch the async model seam.
- **Model streaming exposes an async primitive.** `stream_model_async` now runs on the caller's event loop and closes the provider asynchronously, while `stream_model` remains as the blocking compatibility wrapper for existing sync callers.
- **Async model streaming concurrency is covered by tests.** A new stream test proves two model turns can overlap on one shared event loop instead of serializing through per-call `asyncio.run` loops.
- **Commit workflow recipe simplified.** `just commit` is now a no-argument wrapper around `js --commit`, preventing target paths, prompts, or prewritten messages from bypassing the commit agent's own inspection, staging, and message choices.
- **Ignore rules narrowed to local scratch files.** Repo-root TODO/FIXME/review/handoff patterns remain ignored, while `CLAUDE.md`, `AGENTS.md`, and project `.js/` content are no longer globally hidden so real guidance and project config can be tracked deliberately.
- **Dependency `ai` unpinned from `==0.2.0` to latest compatible.** `pyproject.toml` drops the version pin; `uv.lock` upgraded to `ai==0.2.1` (plus all transitive deps — anthropic, openai, pydantic-core, pytest, ruff, jiter, certifi, anyio, tqdm, wcwidth). Dropped transitive deps from the lockfile that `ai` no longer pulls: `mcp`, `cryptography`, `cffi`, `pycparser`, `pyjwt`, `click`, `uvicorn`, `starlette`, `sse-starlette`, `httpx-sse`, `python-multipart`, `python-dotenv`, `pydantic-settings`, `jsonschema`, `jsonschema-specifications`, `referencing`, `attrs`, `rpds-py`, `pywin32`.
- **Tool schema ported from `FunctionToolArgs`/`args` to `ToolSpec`/`spec`.** ai>=0.2.1 renamed the tool argument class and field; `js/codex_provider.py`, `js/model_client.py`, `tests/test_codex_oauth.py`, `tests/test_model_client.py` updated accordingly.
- **`ai.Model` constructor ported to keyword-only `id=` parameter.** All callsites (`js/model_client.py`, `tests/test_codex_oauth.py`, `tests/test_model_client.py`) use `ai.Model(id=..., provider=...)` instead of the old positional `ai.Model(..., provider=...)`.
- **Stream params ported from flat dict to structured `InferenceRequestParams`.** The old `params: dict[str, Any]` plumbing is replaced by `ai_params.InferenceRequestParams` with typed sub-objects (`OutputParams` for `max_tokens`, `ReasoningParams` for `reasoning_effort`, `SamplerParamsMap` for sampling knobs). `js/model_client.py` gains `_sampler_map` and `_build_inference_params` helpers that encode the existing transport-aware sampling filter (anthropic drops penalties, openai takes temp/top_p/presence_penalty, openai-compatible adds top_k/repetition_penalty) into the structured model. DeepSeek `max_reasoning_tokens` now rides `extra_body` unconditionally (the old code had separate explicit-provider vs. gateway paths that are no longer needed). Test assertions in `tests/test_model_client.py`, `tests/test_provider_params.py`, `tests/test_login_compact_cmds.py`, `tests/test_repl_harness.py`, and `tests/test_codex_oauth.py` updated to use a `_pview` helper that flattens the structured params back to dicts for readable assertions.
- **OpenAI chat-completions wire protocol pinned for openai-SDK providers.** ai>=0.2.1 flipped the OpenAI SDK's default wire from chat-completions to the Responses API; every endpoint `js` targets through the openai SDK (opencode-go, mimo, ollama, llama.cpp, custom OpenAI-compatible base URLs) 404s on `/responses`. `resolve_model` now passes `OpenAIChatCompletionsProtocol()` to `ai.get_provider()` for `sdk_provider_id == "openai"` unless the transport is `"custom_responses"`.
- **Models.dev catalog refresh TTL lowered from 72h to 8h.** The `_CATALOG_MAX_AGE` constant in `js/model_metadata.py` drops to 8 hours so model metadata (new models, window sizes) is picked up more promptly.
- **OpenAICodexProvider ported to the ai>=0.2.1 frozen-pydantic Provider base.** The provider is a pydantic model now: `provider_class_id`/`name`/`default_base_url` are class fields, the upstream httpx client installs via `_set_client`, and the rotating OAuth state (access/refresh token, account id) lives in `PrivateAttr`s so token refresh still mutates in place. `_build_body_async` reads the structured `InferenceRequestParams` (effort from `ReasoningParams`, temp/top_p from the sampler map) instead of a flat dict. The four quarantined tests are un-skipped and pass, plus an end-to-end test that drives the whole `stream_model` → `ai.stream` → provider chain over a fake Codex wire.

- **`--list-models` covers every saved login, not just the active provider.** With no argument the listing spans all saved logins (cache-first, offline-friendly); a named provider still scopes to that one. Output is one `provider/model` per line with no extra prose.
- **Client-side model allowlist gate removed.** `resolve_model` no longer rejects models absent from a provider's static `allowed_models` tuple — that list is a curated hint for filtering noisy `/models` listings, not an authority on what the endpoint serves. The provider is the source of truth and will 400 on genuinely unknown ids itself.
- **Saved-login model-id prefix overrides a pinned provider.** A model id like `opencode-go/glm-5.2` that names a provider the operator has logged into now routes through that provider even when a different `provider.id` is pinned in jsrc, carrying the saved login's credentials. This does not hijack gateway ids like `anthropic/claude-...` under a pinned `omp` when there is no saved `anthropic` login.
- **Login secondary test uses `1+1=` and enter always skips.** The verify prompt is a trivial arithmetic question instead of a factoid. Enter always means "add without testing" regardless of `require_test` mode; a model number still tests that specific model.
- **`allow_inline_code` reads from config settings, not env-only.** The knob is settable via `set runtime.allow_inline_code on` in jsrc or the `JS_ALLOW_INLINE_CODE` env var (which the `--dangerously-evaluate-inline-code` flag already sets).
- **Sampling env reads accept `JS_SAMPLING_<FIELD>` canonical names.** `JS_SAMPLING_TEMPERATURE`, `JS_SAMPLING_TOP_P`, etc. work alongside the short aliases (`JS_TEMP`, `JS_TOPP`); the short alias wins when both are set.
- **Docs reconciled with shipped behavior.** `fetch` documented as the full HTTP client it is (method/headers/body/json_body/save/download, `file://`, 32 MiB cap); `remove` documented with trash-by-default, the `permanent` flag, and the 512 MiB guard; the `-C`, `-q`/`--quiet`, `--ignore-local`, `--ignore-global` flags, the `commit_helper` CLI, and slashless `set`/`show`; plus the `minimax`, `omp`, `cliproxyapi`, `ollama-cloud` providers and the `DEEPSEEK_API_KEY` auto-select (`reasoning_effort=xhigh`).
- **Artifact config actually applies.** `set artifact.dir/url/bin` in jsrc now reaches the artifact tools. Precedence: jsrc config → `ARTIFACT_*` env → built-in default (`/srv/artifacts`, `http://localhost`, `artifact`). `Config` carries the fields and `run_turn` copies them onto the tool context — before, they sat unread in the settings dict and the tools always used the env/default.
- **Wiki vaults fail closed.** No more silent `creative` default. Give a vault with `--vault <alias|path>`, or run inside one (a `PURPOSE.md` sentinel or a `wiki-*` directory, walking up); otherwise the run stops with a clear error. Aliases are config now (`set wiki.aliases.creative /path`) — the hard-coded `creative`/`general` are out of the code and shipped in the stock jsrc instead. `resolve_vault` reads aliases off the tool context; `infer_vault` returns nothing when it can't find a vault.
- **Source + tests modernized by ruff safe autofixes.** Dequoted forward-ref annotations, `lru_cache(maxsize=None)`→`cache`, and deprecated-import updates; `js/toolkit/wiki/prompts.py` is excluded as a prompt-template builder.
- **Replaced LiteLLM with the Vercel AI Python SDK (`ai-python`).** The provider
  boundary now lives in `js/model_client.py`; `js/runtime.py` no longer imports
  `litellm` or any LiteLLM-shaped chunk/exception helpers. The `litellm_proxy`
  pytest marker was retired and an `ai_provider` marker added for live-provider
  tests. `requires-python` was bumped to `>=3.12` and the dependency pinned to
  `ai[openai,anthropic]==0.2.0`.
- **No built-in proxy route.** Default model is `deepseek/deepseek-v4-flash`;
  unprefixed model ids route through AI Gateway and `provider:model` ids go
  directly to the named provider. Explicit `set provider.id/base_url/api_key` is
  opt-in; otherwise official SDK env vars (`AI_GATEWAY_API_KEY`,
  `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`) are read directly by
  the SDK. `JS_MODEL` overrides the configured model and `ME_MODEL` is a silent
  alias that applies only when `JS_MODEL` is unset.
- **Config and tool inputs are sanitized.** Numeric config keys reject boolean
  values, read/search line and byte bounds ignore boolean and negative inputs,
  and shell, artifact, wiki, and semantic-search parameters go through shared
  sanitizers — so a model passing a mistyped or out-of-range argument no longer
  poisons a run.
- **Wiki/artifact in-process mode is threaded through `ToolContext`** instead of
  mutating `os.environ`, and runtime limits are exposed as `limits.*` knobs (fetch
  timeout defaults to 15s, wiki vault locks to 30s).
- **Provider reasoning parameters use provider-accepted fields.** DeepSeek gets
  `max_reasoning_tokens=32000` when reasoning is enabled, sent via `extra_body`
  on direct OpenAI-compatible transports rather than as an invalid top-level
  kwarg; MiniMax strips the OpenAI-shaped reasoning object its adapter rejects;
  Codex keeps reasoning as a separate request knob instead of a suffixed model
  id; and reasoning content is round-tripped only on assistant turns that carry
  tool calls, where providers require it, saving wasted prompt tokens elsewhere.
- **opencode-go Zen "go" plan is split into two transports** — `opencode-go`
  (OpenAI-compatible) and `opencode-go-anthropic` (Anthropic-compatible) — each
  sharing one API key but filtering its model list to the set its transport
  actually serves, so selecting an unsupported model is rejected before a request
  is sent.
- **Claude tool-name handling is opt-in.** The runtime no longer auto-renames
  `read`/`write`/`task` to `Read`/`Write`/`Task` whenever the model id contains
  "claude"; the rename is now configured via `set tools.alias_profiles`, which
  matches model/provider substrings and rewrites schema names (and backtick
  cross-references) outbound while dispatching the alias back to the canonical
  handler. No profiles ship by default, so default tool names are unchanged.
- **Default model** updated to `deepseek/deepseek-v4-flash` (from the earlier
  `deepseek-v4-pro`/proxy default).
- **`read` caps `.jsonl` lines separately** (`limits.jsonl_max_line_chars`, env
  `JS_JSONL_MAX_LINE_CHARS`, default 65536) so single-line JSON records aren't
  truncated, while other files keep `limits.max_line_chars`.
- **Tool descriptions moved** to `js/toolkit/tool_descriptions/` alongside the
  tool implementations, and the autocoder agent prompts were reorganized for
  consistent numbering with a tools definition added.
- **`banks/` and `handoff/` are git-ignored.** These directories hold per-session
  runtime state (SQLite DBs, handoff notes, prompt audits) that were never meant
  to be tracked; accidental commits of local workspace data are now blocked.

- **Default agent toolbelt: `wiki_*` out, `artifact_*` in.** The default agent doesn't carry `wiki_*` — wiki work goes through `--wiki` or a dedicated wiki agent. `artifact_*` is on the default toolbelt.
- **Default agent prompt rewritten as the SHE APE persona.** `prompts/defaultagent/01-prompt.md` went from a 40-line generic blurb to KING's full persona (244 lines): conversation-first, a body/emotion barometer, telegraphic voice, separate code/sysop/assistant modes, a writing/character mode for KING's adult-fiction work, and headless + `{reasoning}` scaffolds. It names tools by what they do instead of hardcoding a list and carries no "what you can't do" prose — so the prompt can't claim a tool the agent doesn't have.
- **`remove` trashes by default and won't follow symlinks.** Targets up to 512 MiB go to `trash`/`trash-put` (undo snapshot taken first); over 512 MiB it stops instead of stuffing trash; `permanent=true` deletes directly. Paths resolve without following symlinks, so a symlink is unlinked as itself, never its target. No `trash` binary → it says so and points at `permanent=true`.
- **Commit bot is wired up.** `js --commit` drives the deterministic `js.commit_helper` (survey + `stage`) instead of `git add -p`: it injects a one-shot survey snapshot into the kickoff, auto-runs `git init` in a non-repo, binds the helper to the target dir with `-C`, and never reports a git failure as a clean tree. The repo commit prompt is generic; a personal push/remote stays a `~/.config/js/agents/commit` override.
- **Model routing lives in one resolver.** `js/routing.py`'s `resolve_model_route` turns a requested model id plus provider hints into a full route (model, provider, base URL, key, headers, transport). `from_env`, the REPL active-model switch, and compaction all go through it instead of three copies of the prefix-parsing logic; `model_client.resolve_model` is now just the final `ai` provider factory.
- **Sampling is typed and per-wire — no more `os.environ` mutation.** A frozen `Sampling` object flows through the call instead of being written to `JS_*` env vars. Each set field is sent per the provider's wire: anthropic takes temperature/top_p/top_k and drops the OpenAI/vLLM penalties, OpenAI takes temperature/top_p/presence_penalty, OpenAI-compatible adds top_k/repetition_penalty via `extra_body`, and an unknown wire sends nothing. Precedence low→high: `set sampling.*` (jsrc) < agent `00-tools.yaml` `sampling:` < `JS_*` env < CLI/live. Loading an agent no longer leaks sampling into the process env.
- **Agent model selection runs through the resolver.** `--agent <name>` applies that agent's `00-tools.yaml` `model:` (a provider-prefixed id re-routes the provider too), unless you pin one with `-m` / `JS_MODEL`. A subagent's frontmatter `model:` likewise re-routes its provider, not just the model string. `lock_subagent_model` drops the task tool's `model` arg entirely; frontmatter `model:` survives the AGENTS-file prepend.
- **`fetch` is whole-hog.** The `fetch` tool grew from GET-only text to methods + headers + raw/JSON body, `file://` URLs, download-to-disk (`save`, 32 MiB cap), binary descriptors instead of mojibake, and image-for-vision (an `image/*` response becomes a vision part when the model supports it). Errors still come back as `ERROR:` strings, never raises into the loop.
- **Prompt file attachments (`-f`/`@file`).** `js -p "..." -f path` attaches files to a one-shot prompt (repeatable; `-f -` reads stdin bytes); the REPL takes an `@path` token. Text inlines (delimited, ≤64 KiB); images attach as vision FileParts when the model supports vision, else a "vision off" note; other binaries become a short descriptor. `history_to_ai_messages` now routes non-string user content through `_coerce_parts` so image parts reach the model while persisted history keeps a text stub.
- **Provider audit pass.** DeepSeek's cache-hit rate now shows in the `-d` trace (`cache NN%`, from the SDK's normalized cache-read tokens). Local OpenAI-compatible / Ollama / llama.cpp servers are probed for their real context window (vLLM `/v1/models`, Ollama `/api/show`, llama.cpp `/props`) and that wins over name-based guessing for compaction math — best-effort, falls back cleanly on any failure, no new model-name heuristics. New offline evidence tests assert the exact params emitted per provider/wire (DeepSeek `max_reasoning_tokens` via `extra_body`, anthropic drops penalties, OpenAI gets `reasoning_effort`, append-only history not rewritten).
- **De-slop pass.** `ruff check` is clean — cleared the standing lint debt (`codex_auth`/`codex_provider` `Login` F821s via `TYPE_CHECKING` imports, a dead `meta` local, re-export F401s). Removed prose-policing/ceremony doc tests that only froze exact wording or banned removed substrings (kept every test that exercises real behavior); fixed a few stale doc lines. `test_docs_guidance` is intentionally much smaller now.
- **`ModelStreamResult` carries per-call stream timing.** `first_token_s` (time-to-first-text-token, `None` when the model emitted no visible text) and `elapsed_s` (wall-clock duration of `ai.stream` itself) are measured inside `_stream_async`, isolated from `run_turn`'s setup and bookkeeping, for honest TTFT and tok/s reporting.
- **`run_turn` debug trace now includes TTFT.** The `-d`/`--debug` per-call finish line prints `ttft Nms` alongside the existing elapsed ms, tok/s, and cache-hit percentage.
- **Prompt expansion subprocess timeout raised from 30s to 120s.** Long-running `!{sh ...}` and ` ```!lang ` blocks in system prompts no longer time out during agent startup.

### Removed

- **Client-side model allow-list.** The hardcoded `_OPENCODE_GO_OPENAI_MODELS`/`_OPENCODE_GO_ANTHROPIC_MODELS` tuples, the `ProviderDef.allowed_models` field, `filter_models`/`supports_model`, and the unused `filter_login_models`/`provider_supports_model` helpers are gone. `logins.fetch_models` returns the endpoint's live `list_models` verbatim, so `js --login` and the `/model` picker show exactly what the provider serves (e.g. opencode-go's `glm-5.2`, previously hidden by the stale tuple). The endpoint stays the one authority — an unknown id 400s with the provider's own message instead of being pre-filtered.
- **Stale docs/comment.** The picker `:` command-mode vocabulary (`:/provider`, `:/key`, … — never implemented; `picker.py` has no `:` binding) is cut from the user guide, and the `JS_MODEL`/`ME_MODEL` troll line in `config.py`'s `from_env` docstring is gone (it was a one-off troll, done).
- **`ME_MODEL` env alias.** The silent env-layer alias for `model.id` (applied when `JS_MODEL` was unset) is gone for real — `config.py` explicit-model check, `settings.py` table entry + special-case, and every doc/test reference. A prior pass had renamed it 'silent' instead of deleting; this removes it. Model override is `JS_MODEL` / `-m` only.
- **LiteLLM.** The `litellm` dependency, the `litellm_proxy` pytest marker, and
  the regenerated `uv.lock` no longer carry LiteLLM or any of its transitive
  dependencies.
- **Legacy proxy and aliasing config.** Removed `provider.api_base`,
  `OPENAI_API_BASE`, and the implicit "model id contains claude" tool-alias
  magic. Use explicit `set provider.id/base_url/api_key`, official SDK env vars,
  or opt-in `set tools.alias_profiles`.
- **Transitional `fs_*` tool names** retired for the canonical lowercase surface
  during the tool-definitions rework. (Earlier Forge-era aliases such as
  `read_file`/`write_file`/`grep`/`bash` were also dropped.)
- **Deprecated agent prompts** — cockmongler (replaced by, then itself replacing,
  the curator), curator, ircii, wikiape, ape-creativeingest, and the old
  top-level ape prompt — along with the `remove` tool from the commit agent's
  surface.
- **Stale scratch and spec files.** Three bash launcher scripts (`1`, `2`, `3`)
  for long-deleted TUI picker examples, the pre-existing test-failure tracker
  (`TODO.md`), a 32 MB OMP session HTML export, OMP provider-rebuild plan specs,
  and the old LiteLLM-era `uv.lock` are gone from tracking; `.gitignore` was
  reorganized by category with these patterns added.

### Fixed

- **Explicit provider-prefixed models no longer ride a stale saved provider.** `-m`/`--model` and `JS_MODEL` now treat a known provider prefix as authoritative: logged-in prefixes reroute, known unlogged prefixes raise the friendly `js --login <provider>` error, and unknown slashy ids still pass through pinned gateway providers.
- **Provider-native env keys no longer authorize routing by themselves.** A model prefix such as `deepseek/...` or `huggingface/...` now requires a saved login or explicit provider selection instead of silently farming vendor env vars and sending traffic to an unintended backend.
- **Commit messages no longer execute shell substitutions.** The commit agent now writes messages to a file and uses the helper's `commit <message-file>` path, so backticks, `$()`, quotes, and newlines are committed as prose instead of passing through shell quoting.
- **Byte-limited UTF-8 reads no longer misclassify valid text as binary.** Attachment detection drops only an incomplete trailing multibyte sequence, and artifact previews decode split characters leniently so non-ASCII content still shows useful text.
- **Non-blocking REPL state resets no longer race active turns.** `/reset`, `/wipe`, and `/compact` are refused while a turn is running so they cannot clear the live message list mid-append and corrupt output.
- **Drain staging no longer overwrites split files that share a stem.** Large text pieces include a per-source sequence prefix, so same-named files in different subdirectories both survive staging.
- **Rollback and compaction markers no longer cut the wrong messages after healing orphaned tool calls.** Session loading now heals before applying marker indexes because those indexes were computed against the healed live message list.
- **OpenAI-compatible providers no longer receive unsupported structured `top_k` or `repetition_penalty` params.** Those knobs stay in raw `extra_body` and merge with provider extras while supported sampler fields remain structured.
- **Undo no longer misses remove snapshots through symlinked parents.** It checks both resolved and no-follow snapshot keys so deleted files can be restored regardless of how the snapshot was keyed.
- **Wiki conversion no longer returns stale office output or treats binary files as text because their path contains `text`.** LibreOffice results are accepted only after a successful fresh conversion, and `file` fallback classification inspects the description rather than the path.
- **Non-blocking REPL no longer drops a submitted turn on EOF.** Graceful quit now waits for queued and in-flight turns to finish before teardown, so headless or piped prompt sessions persist completed work instead of cancelling it during shutdown.
- **Reasoning effort is a dial snapped to each model's real stops.** js exposes one seven-stop knob (`none<minimal<low<medium<high<xhigh<max`), but no endpoint serves all of them — Xiaomi MiMo 400s on anything outside `low|medium|high`, kimi caps at `high`, glm and DeepSeek take `xhigh`/`max`. `js/reasoning.py` snaps the requested stop to the nearest one the target serves (ground-truthed by live probe, not vendor docs), so `-r xhigh` on MiMo sends `high` instead of erroring. Fixes the MiMo `reasoning_effort` 400 (it was never a MiniMax — MiMo is Xiaomi's model and was never gated).
- **Sessions resume and switch models cleanly across the OpenAI wire.** ai's chat-completions protocol re-serializes a replayed assistant turn's chain-of-thought as a non-standard `message.reasoning` field that the glm backend rejects ("Extra inputs are not permitted, field: messages[..].reasoning"), so resuming a tool-using session onto glm — or switching to it mid-conversation — 400'd on every prior turn. `stream_model` now strips replayed reasoning for backends that reject it (glm), while backends that accept it (mimo, kimi) and providers that require it (DeepSeek's own `reasoning_content`) keep theirs untouched.
- **`--model` provider prefix now routes correctly in interactive mode.** The REPL path calls `_resolve_cli_model_override` so a provider-prefixed model id on `-m` re-routes provider, base URL, and API key instead of passing the raw string as a model override the backend can't resolve.
- **Session resume hint echoes `--agent` for non-default agents.** Plain `-p` mode has no `resume_prefix`, so the "Continue:" hint must include `--agent <name>` when a non-default agent is in use; without it `js --session ...` resolves against `sessions/defaultagent` and 404s the session JSONL.
- **Inline-code interpreters run in the invocation cwd, not the temp compile dir.** Interpreted (`!{python}`, `!{node}`, etc.) and compiled (`!{c}`) directives now inherit the shell working directory so env-probing snippets see the real project; the snippet temp file is never left behind in the working directory.
- **REPL event handler errors now appear in debug telemetry.** Direct `state["events"].emit()` calls in the REPL (for `input` and `cancel` events) were replaced with `_emit_repl_event()`, which logs handler failures to the debug log instead of silently swallowing them.
- **Event hooks close out error and cancel paths.** Fatal model-call errors now emit `turn_end` with an `error` reason after the `error` event, and Ctrl-C during a REPL turn emits `cancel` before rollback, so `/on` hooks can observe cleanup paths instead of only successful turns.
- **Past-EOF `read` ranges are no longer retriable errors.** Asking `read` for a start line beyond the end of a file now returns a non-error EOF note with the file's total line count instead of `ERROR: invalid line range`, avoiding pointless retry loops during agent inspections.
- **`/compact-auto` no longer misroutes into `/compact`.** REPL command dispatch matches `/compact` exactly (`== "/compact"` or a `"/compact "` prefix) instead of `startswith("/compact")`, so `/compact-auto on` reaches its own handler instead of firing a compaction with a garbage `"-auto on"` focus.
- **Tests no longer snap on operator state.** Prompt-dir agent tests discover `prompts/` dynamically (so agent churn can't break them), and the provider-shortcut test isolates saved logins + env so `/provider ollama` resolves DEFAULTS on any box instead of leaking the operator's saved ollama login.
- **Double-encoded tool-call args no longer flail the model.** `_canonical_tool_args` keeps the model's raw bytes only when they're already a JSON object; valid-but-double-encoded args (a JSON string wrapping the real object) get repaired to the canonical object, so the history resent each turn matches what actually executed instead of being blanked by the SDK's integrity pass.
- **`js --commit` and all tool use crashed.** `call_tool` was used in the
  runtime tool-dispatch path but never imported, so every tool call raised
  `NameError`, burned the retry limit, and aborted the turn. Importing it
  un-broke 9 tests that were failing only because dispatch couldn't run.
- **Tool-retry-limit and followup early-exits orphaned `tool_calls`.** A
  saturated error tracker (e.g. three parallel `fs_search` failures) could cut a
  tool batch after the first result, leaving `tool_calls` without their tool
  messages and getting the whole session rejected by DeepSeek. Now every tool
  call in an assistant batch gets its tool message appended before the turn
  returns, and the session loader backfills synthetic results for histories
  already corrupted this way so they replay again.
- **Provider picker routed wrong.** The picker now lists only saved logins and
  current manual targets instead of every SDK provider, keeps logout-cleared
  state cleared, invalidates stale model caches when credentials change, fixed
  routing leaks between providers, and sends vision images as a provider-visible
  `FilePart`.
- **OpenAI Codex model discovery** keeps `gpt-5.5` visible even when the
  model-list endpoint lags behind the live Responses route.
- **CLI `-m` flag now routes through the model resolver.** A provider-prefixed model id (e.g. `openai-codex/gpt-5.5`) on `-m` re-routes provider, base URL, and API key instead of passing the raw string as a model override that the backend can't resolve.
- **Wiki destructive re-archive.** Orphan detection no longer flags inbox names
  already safe in `Clippings/`, which had been re-archiving and eating
  freshly-staged logs; genuine-orphan self-heal still works.

- **Wiki vault detection no longer false-positives on bare `inbox/` directories.** `find_vault()` walked up to any directory containing an `inbox/` subdirectory, which matched home directories and any project with an inbox folder. Now only a `PURPOSE.md` sentinel or a `wiki-*` directory name marks a vault root.
- **Ctrl-C during an active turn that produced real work no longer silently discards the partial turn.** The REPL now keeps assistant and tool messages emitted before the interrupt, persists them with a `turn_interrupted` mark (instead of `rollback_to`), and heals orphaned tool calls in memory so the next turn starts from a valid state. A bare user prompt that produced nothing from the model is still dropped cleanly. The `cancel` event fires before the keep/abort decision so `/on` hooks always observe it.

### Changed

- **Base URL always prompted during login.** Instead of only prompting when `login_base_url_field` is set, the prompt is always shown (prefilled with the current value, enter-to-keep). Variable-endpoint providers get a prefilled default; official providers get an empty default so enter retains the official default.
- **Runtime prefers server-cached model limits over the catalog.** Context-window and max-output resolution checks the login-time server metadata cache before falling back to models.dev. The server's advertised limits (`max_model_len`, `context_window`) reflect the actual served context, which may be much smaller than the training ceiling (`n_ctx_train`). The training ceiling is now only used as a cap on catalog values, never as a hard limit on its own.
- **`_error_text` helper for cleaner error display.** Error messages in CLI and TUI now pass `ProviderNotLoggedInError` (and `FriendlyProviderError`) through verbatim, formatting all other exceptions as `TypeName: message`, so friendly errors appear without the raw exception class prefix.
- **Progress and error output during models.dev cache refresh.** `ensure_fresh_catalog()` now prints "*** updating models.dev cache..." to stderr when a refresh fires, and wraps exceptions with a warning showing the error type and message, so the operator can tell whether the cache is stale or silently failing.

### Security

- **Shell subprocess env is whitelisted.** The `shell` tool runs with a minimal
  whitelisted env (PATH, HOME, USER, SHELL, PWD, TERM, LANG, LC_ALL); secrets in the parent environment such as
  `ANTHROPIC_API_KEY`/`OPENAI_API_KEY` do not propagate to model-run commands.
- **Login secrets are protected.** `logins.toml` is created with private
  permissions before any secret is written, and the `--logins-json` bridge nulls
  every login's refresh token and Codex `provider_api_key` so it never leaks long-lived
  credentials.
