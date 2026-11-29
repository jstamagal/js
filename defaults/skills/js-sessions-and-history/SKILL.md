---
name: js-sessions-and-history
description: How js stores, finds, resumes and compacts conversations. Load it before you read or mine a js session (session.jsonl, session.txt, screen.log, debug.log), look for a past conversation or what an agent did in it, resume or name a session (--session, --last, --session-key, the Continue line), explain compaction, the context budget or cache accounting, or touch js/memory.py, session_*.py, conversation.py, compaction*.py, context_budget.py, turn_budget.py, transcript.py, attach.py, pastes.py, clipimage.py, prompt_history.py or messages.py. Also covers @path, -f, pastes and images, <js-reminder> injections, locks, logs and rotation.
paths:
  - session.jsonl
  - session.txt
  - screen.log
  - js/{memory,conversation,transcript,attach,pastes,clipimage,prompt_history,history_record,context_budget,context_window,turn_budget,microcompact}.py
  - js/session_*.py
  - js/compaction*.py
---

# js sessions and history

A js chat is **one directory**. Everything about a conversation is in it, and
its `session.jsonl` is append-only: nothing js does (compaction, `/reset`, undo
of a turn, edits) rewrites or deletes a record. Every change is a new record.

Paths below are relative to the js home: `--home DIR`, else `$JS_HOME`, else
`~/.js`.

## Where a chat lives

```
var/sessions/<project-slug>/<chat>/
  session.jsonl     the record: append-only JSONL (record-format.md)
  session.txt       readable transcript, regenerated from the record; no tool output
  screen.log        what the screen showed (REPL, -p, --bench chats only)
  debug.log         full request trace: system prompt, tool schemas, messages (same)
  undo/ undo.jsonl  file copies before each edit, and their index (beside undo/)
  images/<sha256>   hard links of var/cache/images/<sha256>
  tool-results/     tool output spilled past TOOL_RESULT_INLINE_MAX (51200 bytes)
  compactions/      one flight log per compaction attempt that ran
  workspace         names the chat's $JS_WORK: home/<agent>/<chat>/
  agents/<name>-NN/ each subagent run, the same shape, nesting further agents/
```

- **Project slug**: the project root (nearest `.git` at or above the start
  directory; a linked worktree is its own root; no repo → the start directory)
  as an absolute path with `/` and `_` turned into `-`:
  `/home/me/my_proj` → `-home-me-my-proj`. Under `-C DIR` it is DIR's project.
- **Chat name**: `<kind>-YYYY-MM-DD-HH-MM[-N]` (local time; kinds `prompt repl
  pipe task swarm bench`), or the name given to `--session NAME`.
- Subagent runs and swarm members have **no** `screen.log` and no request
  trace (their `debug.log`, if any, holds only compaction `FLIGHT` lines); read
  their `session.jsonl`/`session.txt`.
- A home that still has top-level `sessions/`, `logs/`, `cache/` … is in the
  previous layout, which current js does not read (it warns
  `HOME_PREVIOUS_LAYOUT` at start). Its old chats stay in
  `<home>/sessions/<slug>/<chat>/` (index `<home>/cache/sessions.sqlite`), while
  chats made since go to `var/sessions/`. **Search both roots**;
  `--list-sessions` and `--session` see only `var/sessions/`.

## Recipe: what the user said and what the agent did in session X

1. Find the chat directory:
   ```bash
   H="${JS_HOME:-$HOME/.js}"
   roots=()
   for r in "$H/var/sessions" "$H/sessions"; do
     [[ -d "$r" ]] && roots+=("$r")
   done
   if (( ${#roots[@]} )); then
     chats=()
     for r in "${roots[@]}"; do
       for chat in "$r"/-home-me-js/*/; do [[ -d "$chat" ]] && chats+=("$chat"); done
     done
     (( ${#chats[@]} )) && ls -td -- "${chats[@]}" 2>/dev/null | head
     for chat in "${chats[@]}"; do
       [[ -f "$chat/session.txt" ]] && head -5 "$chat/session.txt"
     done
     rg -l -i --glob session.txt 'words they used' "${roots[@]}"
   fi
   js --list-sessions --json | jq -r '.[] | "\(.mtime|strflocaltime("%F %R")) \(.agent) \(.mode) \(.user_turns) \(.name)"' | head
   for db in "$H/var/cache/sessions.sqlite" "$H/cache/sessions.sqlite"; do [ -f "$db" ] &&
     sqlite3 -readonly "$db" "SELECT s.path FROM docs JOIN sessions s ON s.id=docs.rowid
       WHERE docs MATCH '\"exact phrase\"' ORDER BY bm25(docs) LIMIT 10;"; done   # the picker's FTS index
   ```
   A `--session` name, a Continue line, or `{"js_session":…}` on a `-p` run's
   stderr gives the display name directly: `<slug>/<name>/` under the sessions root.
2. Read it (`scripts/` is relative to this skill's directory):
   ```bash
   python3 scripts/js-session-mine.py "$H/var/sessions/-home-me-js/repl-2026-11-29-11-19" --marks   # everything said
   python3 scripts/js-session-mine.py CHAT --agents        # also each subagent run, indented
   python3 scripts/js-session-mine.py CHAT --live          # what a resume sends the model (after compaction)
   ```
   For an old record with repeated tool-call IDs, use js’s replay reader for the live history: `js.memory.load_replay_messages(path)` on the uncompressed session file.
   Output: `you` (user text, reminders stripped; `you*` = steered in mid-turn),
   `ape` (assistant text), `->  tool(args)` per call, `<-  tool: exit N, SIZE |
   ERROR … | ok, SIZE`, `--` lines for model changes, compactions, `/reset`,
   interrupts and errors. Stdlib only; reads `.xz`/`.gz` rotated files.
3. Detail when needed: `session.txt` for a quick skim (`#NNNN` numbers match the
   picker), the record itself for full tool output (see the jq lines in
   `reference/record-format.md`), spilled outputs in `tool-results/`, the exact
   requests in `debug.log`, the screen in `screen.log`.

A naive `jq` over `session.jsonl` that ignores marks shows rolled-back turns
(user message → `rollback_to:N` → `error:` mark) as if they happened. The script
applies marks the way js does.

## The record in one screen

Every line: `{"id":<8 hex>,"parent":<id|null>,"kind":…,"ts":<epoch float>,…}`.

| kind | holds |
|---|---|
| `session_metadata` | one per launch/resume: `version` 3, `cwd`, `home`, `agent`, `model`, `provider`, `mode` (`repl -p pipe commit subagent swarm bench`), `command`, `caller_key`, `parent_session`, `branched_from` |
| `message` | `version` 1, `message` (OpenAI-shaped: `role`, `content`, `tool_calls[].function.arguments` as a JSON string, `tool_call_id`, `name`, `media`, `steered`, `resume_nudge`, reasoning keys), `stamp` `{model,provider,reasoning}` on assistant messages |
| `mark` | `version` 1, `marker`: `session_reset`, `rollback_to:N`, `compaction:{json}` change history; `system:{…}`, `prompt_seen:…`, `turn_mode:…`, `workspace:{…}`, `tool_surface:{…}`, `session_start`, `turn_interrupted`, `turn_aborted`, `error: …` are notes |
| `usage` | per model call: `call` tokens/cost, `totals` running (the last one is the session total; subagent calls are also charged to every parent) |
| `title`, `model_switch` | `/name`, `/model` |

A tool error is a result whose text starts with `ERROR`. Shell results start
`shell=…\nexit=N`. Full schema, replay algorithm, `session.txt` format and real
lines: `reference/record-format.md`.

## Resuming and naming

- `js --session NAME` resumes NAME (this project first, then the start
  directory's, then every project; also takes a pasted chat path). **Not found →
  it is created**, so `js --session my-build -p …` in a script gives a resumable
  named chat. A generated-looking name that misses is an error.
- Bare `js --session` (or `/session [query]` in the REPL) opens the picker:
  search, browse messages, branch, resume.
- `js --last` / `-lp "…"`: the agent's most recently used session, which can
  be a subagent run of that agent (every worker run writes its agent's
  `latest.json`). Check the path it names before trusting it.
  `--session-key KEY`: a stable `derived-<sha256>` name per agent + cwd + key.
- No `--continue`, `--resume`, `--new` or `--fork` flags exist. No lookup by hash.
- `-p` prints `Continue: js … --session NAME` on stderr at exit (it carries
  agent, model, effort, sampling, run options; **not** `-C`, `--extra`, `-f`).
  It omits `--agent` when the agent is the stock `defaultagent`, so where jsrc
  sets another `DEFAULT_AGENT`, add `--agent defaultagent` yourself.
- A resume continues on **the model it last ran on** (the last stamp or
  `/model` switch), its effort, its recorded system prompt byte for byte, and its
  `/cd`/`/add` workspace. `--session NAME` does **not** restore the agent or `-C`:
  pass `--agent` and `-C` yourself (the picker restores both). `/set` changes are
  not restored (`/save` writes them to jsrc), except `/set MODEL`, which records
  a `model_switch` like `/model`.
- `-n`/`--no-save`: nothing is written; with `--session` it reads the history
  only.

There is no "diverged session" in js. A **branch** is a fork made from the
picker (`branched_from` in its start record). `[Errno 116] session changed;
reload before saving` means another process wrote to the same chat; the REPL
reloads. Details: `reference/finding-and-resuming.md`.

## Compaction in one screen

- It **appends** a `compaction:{"summary","keep_from","forced","rehydrated"?,"trigger"?}`
  mark. History stays in the file and in `session.txt`; only what replay sends
  changes: `[<compaction-summary> user message, <post-compaction-files>?, tail]`.
- **No head is kept**: everything before `keep_from` is summarized. The tail is
  about `COMPACTION_KEEP_RECENT_TOKENS` (16384, estimated), never splitting a tool
  call from its results. In-turn compaction first tries keeping everything from
  the current user message on, and only if that does not fit summarizes the
  current turn down to the same tail. The system prompt is never summarized. Up
  to 5 recently read files are re-attached.
- Fires between turns at `COMPACTION_START_AT` (0.8) of the **effective** window
  (`max(window // 2, window − min(max_out, 20000) − 4096)`); in-turn when a request
  would exceed it; on provider overflow; and in an idle REPL when the cache
  keepalive gives up. `/compact [-m MODEL] [focus]`, `js --compact SESSION`
  (offline; uses `--agent`/`DEFAULT_AGENT`'s configured model, not the session's,
  so pass `-m`). Summary model: `-m`, else `COMPACTION_EXTERNAL_MODEL` (`same`).
- Every attempt that runs leaves a flight log (`COMPACTION_LOG_DIR` if set, else
  `<chat>/compactions/`) with the exact before and after; silent automatic skips
  leave none.

Details, all settings, cache keys, keepalive: `reference/compaction-and-context.md`.

## What js puts into user messages

- `@path` in a prompt inlines a file as `Attached file: /abs (N bytes)` + a
  fence; a directory becomes `[User referred to directory /abs]`; an image
  becomes `VISUAL_FILE … mime=… size=…` + media. No globs. `\@x` and `'@x'` are
  still attached; `(@x)`, `a@x`, or `@@word` (word without `/ . ~`, naming no
  file) stay text.
- `-f PATH` (repeatable) attaches to `-p`/piped runs; with no `-p` the files are
  the prompt. In the REPL use `@path`.
- Pastes collapse to `[paste #N +X lines]` / `[paste #N X chars]` and are expanded
  before sending; clipboard images are `[image #N]` (`PASTE_IMAGE_KEY` c-v;
  wl-paste, xclip, or kitty over ssh; `PASTE_IMAGE_COMMAND` overrides). Both live
  in process memory; the record holds the full text and the image sha256.
- Harness notes are `<js-reminder>…</js-reminder>` (never `<system-reminder>`),
  appended to the next user message, sent as a standalone user message
  (prompt-changed), or prepended to a tool result (skill offers). They are stored
  and shown in `session.txt`. Messages starting with `<js-reminder>`,
  `<compaction-summary>` or `<post-compaction-files>` are harness text.

Details: `reference/attachments-and-reminders.md`.

## Mistakes to avoid

- Opening `js/memory.py` for "memory": it is the session journal. js has no
  cross-session memory; Hy-Memory was removed.
- Looking for chats in `var/sessions/<project>/<id>.jsonl` (an older layout) or
  only in `var/sessions/` on a previous-layout home.
- Editing or truncating `session.jsonl` to "fix" history. Use `/reset`, `/wipe`,
  `/compact`, or a branch; js appends marks. An edited record breaks replay of
  every later mark index.
- Summing `usage` across a chat and its `agents/` runs (double counts).
- Expecting `session.txt` to hold tool output, or `screen.log` in a subagent run.
- Trusting `docs/` over code for this area; several pages lag (the code is what
  runs).
- Running two js processes on one chat: allowed, but turns interleave and one of
  them hits `session changed; reload before saving`.

## Locks and logs

Locks are `flock` on the chat directory (shared per run), `session.jsonl`
(exclusive per append) and `undo.jsonl`; a chat has no lock files. A chat is
"in flight" while any process holds its directory. Logs of a saved chat live in
the chat (`debug.log` gated by `REQUEST_LOG`, `screen.log` by `TRANSCRIPT_LOG`,
`events.jsonl` by `DEBUG_LOG`); `var/log/` is only for unsaved runs and js itself.
`js rotate [AGE]` compresses old chats to `var/archive/`; they are restored
automatically when opened. Details: `reference/disk-layout.md`.

## Files here

- `reference/disk-layout.md`: the home, every file in a chat, slug and name
  rules, subagent and swarm directories, locks, logs, tool-result spills, rotation.
- `reference/record-format.md`: every record kind and field, the message payload,
  replay and save algorithms, `session.txt`, real lines, jq one-liners, using
  `js.memory` as the reader.
- `reference/finding-and-resuming.md`: session flags and lookup, the picker and
  its search grammar, the SQLite index, `--list-sessions` fields, what a resume
  restores, slash commands, prompt history, branches, old module names.
- `reference/compaction-and-context.md`: triggers, window math, what is kept, the
  summary request, breakers, flight logs, cache keys and keepalive, all settings.
- `reference/attachments-and-reminders.md`: `@path`, `-f`, pastes, images, every
  `<js-reminder>` kind, "memory", `js/messages.py`.
- `scripts/js-session-mine.py`: the session reader used in the recipe.

## Source map

| file | holds |
|---|---|
| `js/paths.py` | home layout, `project_namespace`, `project_slug`, `chat_name`, `subagent_dir`, file-name constants |
| `js/session_store.py` | chat directories: claim, named, `find`, display names, `latest.json`, append with flock + fsync, `$JS_WORK` |
| `js/session_catalog.py` | start records, titles, model switches, `last_stamp`, branches, `--list-sessions`, leases / in-flight |
| `js/memory.py` | the journal: message and mark records, `load_replay_messages`, `retained_messages`, `persist_messages`, marks, `HARNESS_USER_TAGS` |
| `js/history_record.py` | message shape: assistant records, reasoning, media parts, how records become SDK messages |
| `js/tool_result_messages.py` | tool result records |
| `js/conversation.py` | `Conversation`: replay → turn → save, used by `-p`, subagents, swarm and library callers (`ask()` adds between-turn compaction; swarm and `-p` use it, subagent runs do not); mode/model-switch notes; idle compaction |
| `js/session_text.py` | `session.txt` rendering and refresh; the index summary |
| `js/session_index.py` | `var/cache/sessions.sqlite` (summaries + FTS5) |
| `js/session_query.py` | search grammar, hidden kinds, picker rows and last lines |
| `js/session_picker.py` | the picker UI |
| `js/resume_view.py`, `js/message_times.py` | redraw on resume; message timestamps |
| `js/repl_session_commands.py`, `js/repl_workspace_commands.py` | `/session /name /reset /wipe /compact /turns /cost /copy /quit`, `/cd /add /drop` |
| `js/run_assembly.py` | what a resume restores (model, effort, prompt, chat mode) |
| `js/prompt_run.py`, `js/repl.py`, `js/cli.py`, `js/config.py`, `js/command_line.py` | `-p` run and Continue line; REPL resume; picker launch; `locate_session_file`; flags |
| `js/compaction.py`, `compaction_summary.py`, `compaction_settings.py`, `compaction_flight.py`, `microcompact.py` | compaction |
| `js/turn_budget.py`, `context_budget.py`, `context_window.py`, `cache_keepalive.py`, `usage.py` | in-turn budget, token tracking, window sizes, keepalive, usage records |
| `js/attach.py`, `pastes.py`, `clipimage.py`, `imagefit.py`, `media.py` | `@path`/`-f`, pastes, clipboard images, image fitting, image store |
| `js/transcript.py`, `debug_trace.py` | `screen.log`, `debug.log` |
| `js/oslock.py`, `agent_lock.py` | flock helpers; `--lock` |
| `js/prompt_history.py` | `history.jsonl` |
| `js/archive.py`, `rotate.py`, `rotate_cli.py`, `home.py` | rotation, restore, tmp sweep, old-layout detection |
| `js/messages.py` | every operator-facing string, by name |
| `defaults/snippets/*.md` | reminder and compaction prompt text |
