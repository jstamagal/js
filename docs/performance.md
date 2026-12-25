# js performance

What js itself costs for the things it does regularly: starting, reading its
setup, running each tool, saving, the work around a model call, a whole turn,
and sitting idle. Measured against a fake model in its own process
(`bench/swarm/fake_llm.py`), so the times are js's. Numbers are from a
4-core cloud VM on 2026-11-26. "Before" is bf7771a, which already has the
swarm work in `docs/swarm-performance.md`.

## Numbers

| what | before | after |
|---|---|---|
| `js -p` with one short reply, cold, CPU | 1.84 s | 1.37 s |
| `import js.cli` | 0.80 s | 0.77 s |
| `js --help` | 0.81 s | 0.06 s |
| settling a run (agent, prompt, tools) | 56 ms | 35 ms |
| one turn of 40 tool rounds, `-p`, CPU | 2.85 s | 2.00 s |
| the same turn drawn in the REPL, CPU | 4.06 s | 2.12 s |
| the same turn drawn in the REPL, wall | 5.3 s | 2.3 s |
| REPL idle at its prompt | 5.0 ms CPU/s | 3.8 ms CPU/s |
| usage anchor on a 600-message history, per round | 8.3 ms | 0.2 ms |
| budget status on a 600-message history, per round | 19.3 ms | 7.2 ms |

One call of a tool through the dispatcher a turn uses (the handler, plus
argument repair, the trace, the result cap, and drawing it for the console and
for the plain-text screen log js wrote when this was measured):

| call | handler before | handler after | whole call before | whole call after |
|---|---|---|---|---|
| `read`, 40 lines | 0.10 ms | 0.10 ms | 27.0 ms | 1.9 ms |
| `read`, 3000 lines | 1.2 ms | 1.2 ms | 1230 ms | 58 ms |
| `write` | 0.3 ms | 0.4 ms | 19.4 ms | 3.0 ms |
| `patch` (now `edit`) | 3.1 ms | 3.2 ms | 42.3 ms | 9.9 ms |
| `fs_search`, file names | 4.0 ms | 4.5 ms | 36.4 ms | 7.9 ms |
| `fs_search`, content | 4.9 ms | 5.2 ms | 60.8 ms | 12.9 ms |
| `shell`, `true` | 11.2 ms | 1.9 ms | 15.1 ms | 3.0 ms |
| `remove` | 0.08 ms | 0.12 ms | 5.4 ms | 1.5 ms |
| `skill` | 5.0 ms | 1.7 ms | 41.8 ms | 6.9 ms |
| `fetch`, local server | 0.7 ms | 0.5 ms | 7.5 ms | 1.7 ms |

Saving a session (300 rounds: 0.9 s to 1.0 s in total, 3 to 4 ms a save) and
replaying a 1.4 MB session (7.5 ms) did not move: each save is two appended
records, each synced to disk.

## What repeated

- **A tool result was drawn more than once.** The console drew it folded
  and drew it again whole for the unfold key.
  Now the whole form of a result is drawn only when it is unfolded. A block is printed in one call, not one a row.
- **Every captured command polled.** `capped_process` read its pipes
  non-blocking with a 10 ms sleep and waited for exit through `Popen.wait`'s
  backoff loop, so `true` took 11 ms and each running command woke 200 times
  a second. It now sleeps in `poll()` on the pipes and on the process's pidfd.
  This is under `shell`, prompt `!sh` blocks, and everything else that
  captures a command.
- **The REPL redrew on every token.** A third of a streamed turn's CPU was
  prompt_toolkit laying out the screen. `SCREEN_REDRAWS_MAX` (30) caps the
  redraws a second; 0 is the old behaviour.
- **Each start read the whole models.dev catalog twice**, building 13,000
  model objects each time, to answer whether one model takes images and what
  its context window is. It is read once, and the rows js matches against
  are kept in the cache directory until the catalog database changes.
- **Loading the shipped defaults composed a "NAME is now VALUE" line for each of
  its 250 settings**, each one resolving the theme from disk, and nothing read
  them. A config load now asks for no confirmation lines.
- **Each tool call re-checked its tool's schema against the JSON Schema
  metaschema** before checking the arguments. The validator is kept per schema.
- **Each save re-walked the whole history** for unanswered tool calls, and
  **each round hashed the whole history** as JSON to see whether the last
  usage figure still applied. Both now look at the messages that are new;
  the hash is the fallback when the message objects differ.
- **Colours.** `theme()` resolved twelve colours, each resolving the fset file
  and the theme file from disk two or three times; one read now serves all
  twelve, and `paths.find` builds its cache key from strings.
- **Smaller ones.** The `skill` tool re-parsed every skill's YAML front matter
  on each call (now by file size and modification time). The lexer for a file
  name walked every pygments lexer on each result. Telemetry events were
  JSON-encoded with nowhere to write them.

## Redraws while subagents stream

With 8 task workers and their helpers streaming, a live REPL's main thread
was 30-50% busy (py-spy, 6 s at 50 Hz): two thirds of the busy samples were
prompt_toolkit's renderer, almost all of the streaming went into windows
that were not on screen, and everything shares the one event loop, so that
time came out of typing and every agent's stream. Measured with eight
subagent windows on a 60x200 screen, each fed
reasoning, a Markdown answer, tool exchanges and printed rows every 10 ms
through the screen's own writers, a key typed at the prompt every 100 ms,
for 6 s; window 1 idle, then streaming too. On a Ryzen 9 9950X,
2026-11-29, the mean of two runs; "before" is c66e9146.

| window 1 idle | before | after |
|---|---|---|
| main thread, % of a core | 28.6 | 11.8 |
| renders a second | 25.3 | 18.8 |
| time in renders, % of a core | 18.1 | 8.3 |
| one render | 7.1 ms | 4.4 ms |
| loop lag, 99th percentile | 13.7 ms | 3.4 ms |
| key to screen, median / worst | 8.1 / 45 ms | 4.4 / 34 ms |

| window 1 streaming too | before | after |
|---|---|---|
| main thread, % of a core | 28.5 | 17.9 |
| renders a second | 26.5 | 26.9 |
| one render | 6.0 ms | 5.1 ms |
| key to screen, median / worst | 6.9 / 57 ms | 4.6 / 36 ms |

The main thread with window 1 idle, by the number of hidden windows
streaming (`WINDOW_MAX` raised to 17 for 16): before 21%, 31% and 37% for
2, 8 and 16; after 11%, 12% and 15%. The renders are the same at every
count after (the status bar's throbber and the typed keys); what grows is
each window keeping its own text.

What it was:

- **Every write asked for a redraw of the whole screen**, whichever window
  it went to. Each writer called `app.invalidate()`, so any hidden window streaming kept the screen at
  `SCREEN_REDRAWS_MAX` frames a second. Now the window asks
  (`Windows._changed`): on screen it asks for a redraw, hidden it asks once,
  to show the activity mark.
- **Each chunk rebuilt the scrollback's prompt_toolkit Document**: the
  whole text split into lines and joined again to trim it, then a new
  Document, whose cache lookup hashes the whole text. The scrollback is now
  a list of blocks its own window reads row by row (see "Long chats"
  below); the window has no redraw events of its own.
- **Every frame re-parsed the colour escapes of every row it drew**, changed
  or not; now a row is laid out once, when it comes on screen.
- **A hidden window's live answer block was rendered as Markdown ten times a
  second**, and its text looked through for finished blocks as often.
  `Display` now draws once, for the activity mark, and then only collects
  the text (`HIDDEN_TEXT_MAX`) until an interval finds its surface shown or
  the answer ends.
- **The throbber's ten repaints a second ran whenever any subagent ran**,
  though the bar draws a throbber only while the window on screen runs a
  turn. It now ticks for that window alone.
- **The status bar resolved its colours two or three times a frame**, each
  time stat-ing the theme and fset files; it is once a frame now.
- **Token estimates thrashed.** Each model call estimates its whole history
  twice, and the last 256 texts were kept, so with many agents
  nothing hit: 16 agents of 120 messages took 155 ms for one estimate each,
  on the event loop. Estimates are now kept for 65536 texts by hash and
  length, holding no reference to the text: 1 ms once warm.

A render of an unchanged screen still cost about 4 ms on a 60x200
terminal, most of it prompt_toolkit copying every cell of the scrollback
window into its screen and comparing it with the last one; see "Frames"
below for what took that away.

## Long chats

What each interactive action costs on a REPL screen holding a long chat,
at one chat's worth of scrollback and at ten. Window 1 and window 2 each
hold the chat, drawn through the events a live turn emits; an action is
timed from its key or write to the end of the frame that shows it. On a
Ryzen 9 9950X, 2026-11-29, a 60x200 screen; "main" is 90b58261 (the js
on PATH that day), "before" is 13ec5bc0 (the redraw work above), "after" is
the scrollback rewrite described below.

The chat is a real REPL session of about an hour (119 lines typed, 226
replies, 174 tool calls, 5.6 MB of session), replayed; ten times is the same
session ten times over. At the stock SCROLLBACK_LINES_MAX (5000) the 1x chat
fits under the cap (215 KB) and the 10x one fills it (408 KB). Milliseconds.

| action | main 1x | main 10x | before 1x | before 10x | after 1x | after 10x |
|---|---|---|---|---|---|---|
| unfold (Ctrl-O) | 1316 | 4468 | 1019 | 3841 | 5.9 | 5.5 |
| fold back (Ctrl-O) | 1247 | 4493 | 927 | 3713 | 4.6 | 4.4 |
| a typed key | 3.4 | 3.5 | 2.6 | 2.9 | 2.9 | 2.8 |
| page up | 7.6 | 8.2 | 5.7 | 5.6 | 5.6 | 5.6 |
| page down | 6.9 | 8.0 | 5.6 | 5.4 | 5.3 | 5.4 |
| a printed row | 4.8 | 5.2 | 4.1 | 4.2 | 3.8 | 3.7 |
| a reasoning chunk | 5.8 | 6.6 | 4.4 | 5.0 | 4.1 | 4.0 |
| an answer chunk, mean | 6.6 | 7.0 | 8.4 | 4.9 | 5.0 | 4.9 |
| window switch | 6.9 | 7.2 | 8.2 | 6.8 | 6.3 | 6.4 |
| resize | 12.6 | 12.0 | 17.6 | 9.9 | 10.1 | 10.0 |

With SCROLLBACK_LINES_MAX 0, which keeps the whole chat (2.2 MB at 10x):

| action | before 1x | before 10x | after 1x | after 10x |
|---|---|---|---|---|
| unfold | 112 | 25021 | 5.8 | 6.9 |
| fold back | 57 | 14452 | 4.6 | 5.9 |
| a typed key | 2.4 | 3.0 | 2.8 | 2.8 |
| a reasoning chunk | 4.3 | 9.5 | 3.9 | 3.9 |
| an answer chunk, mean | 4.5 | 5.5 | 4.8 | 3.9 |

A made-up chat with the mix of a real hour-long one gives the same
picture: unfold 737 and 5699 ms before at 1x and 10x, 6.9 and 6.6 after.
The 1x and 10x rows after agree within the noise of a run, a few tenths of
a millisecond; what is left of every action is the frame itself.

What it was:

- **A fold was quadratic in the blocks on screen.** Ctrl-O redraws every
  reasoning block and folded tool exchange, and each redraw trimmed the
  scrollback to its cap, which summed the rows every unfolded block adds,
  and a reasoning block's count rendered it again (its heading through
  `messages` and the theme files). One press in the real chat was 86,000
  such counts and 25,000 renders. With no cap the trim was skipped, but
  each block's redraw copied the whole text into a new string, 2.2 MB times
  3,400 blocks at 10x.
- **Each streamed chunk copied the whole scrollback**, a span's new text
  spliced into one string, and **each frame after a change built a
  prompt_toolkit Document of all of it**: split into lines, every line's
  start offset walked in Python, the text hashed for its cache.

What it is now (`js/screen_scrollback.py`):

- The scrollback is a list of blocks: runs of printed text, answers,
  reasoning blocks and tool exchanges. For each block it keeps the newlines in it and
  in all the blocks before it, so a row number finds its block by
  bisection. A change to a block redraws that block and re-indexes the
  blocks after it, which for streamed output is the last one or two.
- Each foldable block keeps the forms it has been drawn in, folded and
  open, with what each was drawn from; a fold shows the kept form when it
  still stands. The rows unfolded blocks add to the cap are a running total.
- `ScrollbackWindow` lays out the rows it shows and no more, and keeps them
  while they are on screen (see "Frames" below).

`tests/test_scrollback_scaling.py` pins it by counting, not timing: a frame
reads the same rows of a scrollback of 20 rounds and of 2000; a streamed
round at the tail draws the same characters and re-indexes the same blocks
in either; a fold draws each block's open form at most once and a fold back
or again draws nothing; and through 600 random changes and trims the text,
the row index and the unfolded rows agree with the blocks.

Still growing with the chat, and left alone:

- **A fold touches every foldable block**, each a kept form looked up, about
  0.4 microseconds a block: 3,400 blocks take 1.4 ms of the 6.9 at 10x with
  no cap. The first unfold of an exchange also draws its open form once
  (a pass over its whole output). With the stock cap the blocks are those
  in the last 5000 rows, so it does not grow at all.
- **Drawing the chat in the first place** is Markdown and tool rendering, once
  per block as it arrives; it is in step with what arrives, not with what is held.
- **Memory.** With SCROLLBACK_LINES_MAX 0 every block and each form it has
  been drawn in is kept; at 10x that is a few MB a window.
- **The rest of a turn**, outside the screen: each model call estimates its
  whole history, and the session file and history grow with the chat. Those
  are per model call, not per key, and are not in this change.

## Frames, 2026-12-23

What one frame costs on a 50x160 screen over a chat of 20 rounds, in millions
of CPU instructions (perf_event, so the load of the machine does not show);
"before" is b4f5c904.

| a frame after | before | after |
|---|---|---|
| nothing changed | 55.6 | 14.2 |
| a typed key | 54.4 | 14.2 |
| a printed row | 59.7 | 40.7 |
| a chunk of a streamed answer | 39.9 | 26.7 |
| a fold of everything and back | 43.1 | 23.2 |

What ten windows of 5,000 lines keep, each shown and paged back 60 pages:
190.9 MB before, 50.1 MB after; the process at its largest 498 and 119 MB.

- **Every frame laid out and compared every cell of the scrollback.**
  `ScrollbackWindow` writes the rows it laid out into prompt_toolkit's screen as
  they are, the same objects in every frame while they stay on screen, and
  `frame._write_changed_rows` takes the rows two frames share out of the
  comparison.
- **An idle screen drew a frame at every tick.** Each line that changes by
  itself (the bars, the prompt, a window's label, the panes) is read at a tick,
  and a frame is asked for only when one reads otherwise (`_watched` and
  `_refresh` in `screen.build_app`).
- **Rows were kept for as long as js ran**: the text of a block, its lines, and
  the parsed colours of the last 4,096 rows drawn in each window. A block now
  keeps its lines alone; rows are laid out when a line comes on screen and
  dropped when it leaves. A finished answer keeps no other copy; a tool row
  that folds keeps its folded form, how to draw the whole one, and the whole one
  once it was unfolded; reasoning keeps its text and the forms it was drawn in.
- **A view scrolled back laid out two more pages** on every key and every chunk
  that arrived below it, the page above its cursor and the last one, and threw
  them away.

## Drawing an answer and a tool call, 2026-12-24

Millions of CPU instructions once warm, 119 columns; "before" is cb1db265.

| | before | after |
|---|---|---|
| a paragraph of prose with links and code in it | 17.1 | 7.0 |
| a table | 43.7 | 9.0 |
| a code block of 1,200 characters | 49.7 | 12.2 |
| a list streamed four characters at a time | 883 | 220 |
| the code block streamed the same way | 1546 | 379 |
| a file `read`, shown whole | 552 | 69 |
| 300 long lines of a command, shown whole | 534 | 66 |
| a page up | 12.5 | 3.5 |

- **rich made a text object of every piece, a style of every span and a
  segment of every word.** Markdown and tool calls are rows of `(codes, text)`
  now, `js/pieces.py`; rich reads only a style setting that is more than
  attributes and hex colours.
- **Pygments tried a lexer's regexes one by one**, a call each, and compiled
  all of them before the first token. `js/code_colours.py` makes one regex of a
  state's rules when the state is met.
- **An open answer was parsed up to three times a redraw.** It is once, and the
  text inside a block that is as it was keeps its tokens (`rich_text.Reading`).
- **The row that counts a run of calls** split every shell command of the run
  each time one more started or returned.

Left alone: an open code block is highlighted whole at every redraw, some 10 M
for each 1,000 characters, as what comes later can change the colour of what
stands (the end of a comment). A finished block is never drawn again.

## The models.dev catalog

A start that found the catalog older than `MODEL_CATALOG_AGE_MAX` downloaded
models.dev and rebuilt the database before the first prompt, and waited out
the failure when offline (0.4 s here for a refused connection, a download and
13,000 rows written otherwise). A lookup now uses the catalog there is and
returns in a millisecond or two; `python -m js.model_catalog` is started
detached, at most once in five minutes across every js process, holds a lock
while it works, and prints nothing. Running processes drop their lookups when
the database file changes. `--refresh-model-catalog` and
`/model refresh` still refresh in the foreground and report.

## Imports

- `js --help` printed its usage after importing all of js. `js.entry`, where
  the command now starts, prints it from `js.command_line` alone.
- `js.cli` imported every mode it can run. The REPL, `js --bench`, `js --commit`,
  `--verify`, `--loop` and the session picker are imported
  by the mode that runs them, which takes about 30 ms off every other start.

## Duplicated code

One pass with pylint's duplicate-code check and a comparison of function
bodies across `js/`. What had two or more copies now has one:

- The session picker and the skill picker each built the same prompt_toolkit
  application, key table and search-key handling: `picker.list_application`
  and `picker.search_key`.
- Logins and the model metadata each walked a served `/models` payload for a
  context window with their own key list and integer check:
  `js/served_limits.py`.
- The MCP client and the MCP host each walked a JSON value redacting its
  strings: only the host does now, with `js/mcp/redaction.py`.
- Four places built the same stamp from a config before a save
  (`memory.config_stamp`); two resolved a path against the jail the same way
  (`jail.real_path`); two split a comma list outside brackets
  (`sampling.split_entries`); three statted a file for a cache key
  (`paths.file_stamp`).
- `load_parameter_description` read and searched its tool's description file
  once for each parameter of the tool. The file is split once, and again when
  it changes; building the registry went from 20 ms to 10 ms.

## Measured and left alone

- The first call to an Anthropic or Responses endpoint imports the provider's
  SDK. The REPL loads that, and the modules of the first turn, on a thread
  while it sits at its prompt (`loading.first_turn`); `-p` pays it, since there
  is no idle moment to hide it in.
- `paths.isolation` and the project chain look through the directories above the
  start directory on each call, about four times a tool round. A stat-stamped
  cache would be faster but can go stale within one timestamp tick, so it
  stays as it is.

- Idle: a REPL at its prompt costs under 4 ms of CPU a second.

## Starting and the rounds of a turn, 2026-12-23

`js -p` against `bench/swarm/fake_llm.py`, the best of 6 to 16 runs on a
Ryzen 9 9950X; "before" is 0d9fbf24.

| what | before | after |
|---|---|---|
| `js -p`, one short reply, CPU | 0.84 s | 0.57 s |
| the same, wall | 0.96 s | 0.61 s |
| `js -p`, 40 tool rounds, CPU | 1.86 s | 1.35 s |
| the same, wall | 3.13 s | 1.72 s |
| REPL to its prompt, wall | 0.82 s | 0.67 s |
| one request with a 122-message history, client side | 6.4 ms | 0.4 ms |

- **Garbage collection ran 137 times while the modules loaded** and freed
  under 900 objects. `loading.start` holds collection back until js is loaded,
  `loading.load` while it imports a large module, and both then freeze what
  was loaded, so no later collection walks it either.
- **The openai client walked every message of the history on each request**,
  checking it against its typed arguments. js writes chat completions requests
  itself (`js/chat_completions.py`).
- **Every session record had an fsync of its own**: eight for one short
  reply. The ones that only keep books (usage, prompt seen, turn mode, tool
  list) and all but the last message of a save leave it to the message after
  them.
- **Every save replayed the session file.** The history of the last save was
  kept only while the file had not grown, and a usage record follows each
  reply. What was appended is now read, and only a message or a mark that
  rewrites the history calls for a replay.
- **Every message, colour and tool text looked for a `.isolate`** by resolving
  each directory above the working one: 90 us, some 260 times a start. The
  paths are found once; whether one exists is still asked each time (11 us).
- **The token count estimated the whole history** before finding that the
  provider's own figure covers all but the last messages.

What was left of a short reply was importing: `ai` 0.20 s, `openai` and its
HTTP client 0.21 s, before the garbage collector was held off. A chat
completions request loads no `openai`.

## Starting, 2026-12-24

User instructions, in millions, against a fake model; "before" is b23f951c:

| what | before | after |
|---|---|---|
| `js -p hi` | 1,711 | 878 |
| `js --list-models` | 1,147 | 827 |
| the REPL until its prompt stands | 2,058 | 1,308 |
| the same, compiling envctx | 5,225 | 2,119 |
| the first start in a new home, which also unpacks the model catalog | 8,526 | 5,398 |
| JS Mark's `start-to-prompt`, compiling envctx | 4,271 | 1,716 |

A home compiles envctx once for each version of it. JS Mark copies its homes
from one without it, so each of its starts compiles.

- `ai` gets `js.plain_models` where it imports pydantic: a run over chat
  completions no longer loads pydantic or builds a schema for each message and
  event class, unless the server sends a value of a wrong type. The Anthropic
  and OpenAI SDKs still load it.
- The imports inside the libraries wait as js's own do, and so do regexes built
  at import (`js.lazy`).
- A dataclass's `__init__` is compiled when its hundredth object is made;
  until then `js.lazy` fills the objects in.
- All clients share one TLS context: made at the first https connection, and
  again at the first one after a CA certificate changed.
- The system prompt's git jail is only made in a directory with a `.git` in it
  or above it.
