# js-sessions

js's session catalog and picker: the first Rust in js. js (Python) writes the
session index; this binary reads it to list the chats, search them, and draw
the picker on the terminal. It never writes the index or a session file.

Build: `just rust-build` (or `just install`, which runs it) puts it in
`tools/bin` as `js-sessions-<hash of rust/'s sources>`, where js finds it
(`js/session_binary.py`). Without it js starts `js/session_plain.py`, the same
contract in Python: a change of one is a change of both. Checks: `just rust-test`, `just rust-lint` (`cargo fmt --check`,
`cargo clippy -D warnings`).

## The contract with js

Everything goes through the command line, stdout and the exit status:

    js-sessions MODE --home DIR [--cwd DIR] [--user-home DIR] [--query TEXT]
                     [--all] [--sort SORT] [--settings JSON] [--theme JSON] [--now SECONDS]
                     [--catching-up] [--chat PATH --messages N,N]

- `--home` is the js home (`paths.home()`): the sessions are
  `DIR/var/sessions`, rotated ones `DIR/var/archive/sessions`, the index
  `DIR/var/cache/sessions.sqlite`.
- `--cwd` is the directory the picker opened in (rows started there get `•`,
  `dir:` paths are taken from it); `--user-home` is what `~` stands for.
- `--settings` is one JSON object of js settings by name:
  `SESSION_HIDDEN_KINDS`, `SESSION_SCRIPT_MODES`, `SESSION_QUICK_TURNS_MAX`,
  `SESSION_QUICK_TOOL_CALLS_MAX`, `SESSION_QUICK_REPLY_CHARACTERS_MAX`,
  `SESSION_SORT`, `EXIT_ARM_TIMEOUT`. A name left out takes the value `defaults/settings.json` ships; a
  `SESSION_SORT` that is none of `last started name turns` is an error.
- `--theme` is `{"accent", "ok", "dim", "warn"}`: /fset's `COLOR_ACCENT`,
  `COLOR_OK`, `COLOR_DIM`, `COLOR_WARN` as `#rrggbb`, empty for none.
- `--catching-up` is for `pick`: js is still taking chats into the index that
  have grown past their entries. The picker lists and searches what is there,
  and reads the index again when stdin, a pipe, ends.
- `--chat` is for `pick`: it shows that chat's messages alone, those numbered
  in `--messages`, and answers `branch` for the one chosen, `cancel` else. js
  opens it so to take a chat back to an earlier message.
- A failure prints `js-sessions: <why>` on stderr and exits 2.

Modes:

| mode | prints |
|---|---|
| `stale` | `{"stale": [path], "gone": [path]}`: each `session.jsonl` (its live path) whose size or mtime differ from its index entry or that has none, and each index entry whose file is gone. js parses and stores the stale ones and drops the gone ones (`session_index.catch_up`), then runs the other modes (`pick` with `--catching-up`: once every file has an entry). Without an index every file is stale. |
| `list` | `js sessions --json`: an array, newest file first, of `{agent, name, folder, path, mtime, size, user_turns, in_flight, archived, cwd, caller_key, job_id, model, mode, title}`. `agent`, `cwd`, `caller_key`, `job_id`, `model`, `mode` are the last start record's; `user_turns` counts the user message records; `in_flight` is whether a process holds the chat's directory (`flock`). |
| `query` | `js sessions [WORD...]`: the list the picker would show for `--query` (and `--all`, `--sort`, `--now`), without a terminal: `[{path, kind, score?}]` in order. `tests/test_session_query.py` holds what it must list. |
| `pick` | the picker, on `/dev/tty` (raw mode, the alternate screen), then one JSON line on stdout: `{"action": "resume", "path", "cwd", "agent", "jailed"}`, `{"action": "branch", "path", "cwd", "agent", "jailed", "message", "message_id"}` (branch at that message: js makes the branch), or `{"action": "cancel"}`. |

js runs `pick` with stdout to a pipe and the terminal left to the binary.
Under the REPL, prompt_toolkit lets go of the terminal while it runs
(`in_terminal`) and draws the REPL again after (`js/session_picker.py`).

## The index it reads (layout 3, `PRAGMA user_version`)

    sessions(id, path UNIQUE, size, mtime_ns, info, rows)
    docs USING fts5(text, lines UNINDEXED,
                    tokenize='porter unicode61 remove_diacritics 2', prefix='1 2 3')

- `path`: the resolved path of the live `session.jsonl`; `size` and
  `mtime_ns` are what it was stored at (the archive file's for a rotated one).
- `info`: the summary `session_text._Transcript.summary` makes: `agent`,
  `cwd`, `mode`, `command`, `title`, `parent`, `branch_of`, `branch_point`,
  `started`, `last`, `turns`, `messages`, `tool_calls`, `replied`,
  `final_len`, `models`, `model_changes`, `last_stamp`, `preview`
  (`[operator's last text, agent's status line]`, each at most 200
  characters), `start` (the last start record's fields that `list` prints),
  `user_records`.
- `rows`: `[[number, ts, who, heading, record id], ...]`, every message row,
  for the message list (`b`).
- `docs`: rowid = `sessions.id`; one line of `text` per searchable row,
  `lines` = `[[number, who, ts], ...]` for those lines.

Another layout is an error that says to run js once to rebuild it; js
rebuilds an index of another layout when it opens it.

## The picker

Keys: ↑↓/jk, PgUp/PgDn, Home/End/g/G, Enter resume, `/` search (Enter keeps,
Esc clears, Backspace, ^U, ^W), `s` sort, `v` view (flat, by dir, by agent),
`b` messages (Enter branches, `r` resumes, Esc/q/b back), `i` info, `a` all
kinds, Esc clears the query or closes, `q` closes, ^C or ^D pressed twice
within `EXIT_ARM_TIMEOUT` closes. With `--chat`: ↑↓ and Enter; Esc and `q` close.

Order: `SESSION_SORT` at open, then `s` cycles last written to → newest start
→ name (the given name, else the `/name` title, else the chat's name) → most
turns. Words in the query list best match first (BM25) until `s`. The time
column shows the time the order uses.

Speed: the open reads the index's summaries once (about 5 MB on a home of
4,000 sessions) and lists them; a filter is filtered in memory, and words are
an FTS5 query over the prefix indexes. BM25 over a one-letter prefix of
thousands of sessions takes longer than a keystroke, so the 36 one-character
searches run on four threads once the first frame is up (and the index caught
up). Matching rows for
the first 300 hits are read on four threads with their own connections, in
list order, and interrupted when the query changes.

## Layout

- `main.rs` the modes and their arguments
- `index.rs` reading the index: summaries, search, matching rows
- `walk.rs` the chats on disk (`session_store.chats`), `stale` and `list`
- `session.rs` a session from its summary, its kind
- `query.rs` the query grammar, the filters, the orders
- `settings.rs` the settings and theme js passes
- `picker.rs` the picker's state, keys and screen as lines
- `tui.rs` the terminal, the reader threads, the prefetch
- `text.rs` how times, lengths and cells read
