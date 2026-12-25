# The `session.jsonl` record format

Precise enough to mine sessions with a script. The writers are
`js/session_store.py` (envelope, append), `js/memory.py` (messages and marks,
replay), `js/session_catalog.py` (start, title, model_switch, branches),
`js/usage.py` (usage), `js/history_record.py` (message shape),
`js/tool_result_messages.py` (tool messages). Nothing else writes the file, and
nothing rewrites it.

## Envelope

One compact JSON object per line (`separators=(",", ":")`, non-ASCII escaped as
`\uXXXX`). Key order is fixed, which makes byte-level `rg` reliable:

| key | meaning |
|---|---|
| `id` | 8 lowercase hex, unique in the file; always the first key |
| `parent` | second key: the id of the last *path* record (`message` or `mark`) before it, or `null`. Start, title, usage and model_switch records get a parent but are never anyone's parent |
| `kind` | `session_metadata`, `message`, `mark`, `usage`, `title`, `model_switch` (`tags` in old files only) |
| `ts` | float epoch seconds |

Replay ignores `id`/`parent`; they exist for branches and the picker. A torn
last line from a crashed writer is closed with `\n` before the next record.

## Kinds

### `session_metadata`: one per launch or resume

`{"id","parent","kind":"session_metadata","version":3,"ts","cwd","home","caller_key","job_id","agent","model", "provider"?, "mode"?, "command"?, "chat"?, "by_hand"?, "parent_session"?, "branched_from"?}`

- `cwd`: resolved start directory. The **first** start record is the chat's
  origin; `js session --json` reports the **last** one's fields.
- `agent`: agent id, `"none"` for `--chat` without `--agent`.
- `model`: bare model id at launch. Not necessarily the model a resume uses (see
  `last stamp` below).
- `mode`: `repl`, `-p`, `pipe`, `commit`, `subagent`, `swarm`, `bench`; absent
  when no mode was set.
- `command`: `["js", *argv]`.
- `by_hand`: whether a person started the run (`--last` goes by it); absent for
  modes nobody types in, and in older files, where a `repl` start counts as one.
- `caller_key`: the `--session-key` value.
- `parent_session`: subagent runs; the parent's path under `var/sessions`.
- `branched_from`: `{"session": <parent link name>, "message": <record id>}`.
- Older files hold versions 1 and 2 and may lack `home`/`mode`.

### `message`: one conversation message

`{"id","parent","kind":"message","ts","version":1,"message":{…},"stamp"?:{"model","provider","reasoning"}}`

- `ts` is when the message happened, not when it was written (a turn's records
  are written at checkpoints and at its end).
- `version` must be 1; replay skips others and prints `SESSION_RECORDS_SKIPPED`.
- A line that holds no record, or a message that cannot be read, is skipped with
  `SESSION_RECORDS_UNREADABLE`; one a kill cut off, which the next run's start
  record follows, without a word.
- `stamp` is on assistant messages written by current turn writers; it is how
  the resume model is found.

### `mark`: control or audit note

`{"id","parent","kind":"mark","ts","version":1,"marker":"<string>"}`

| `marker` | written when | effect on replay |
|---|---|---|
| `session_reset` | `js --bench` starts an unfinished setup over; chats from before `/new` also have it from the old `/reset` | **clears** the history |
| `rollback_to:N` | any save whose live list no longer matches the replay (aborted turn, failed unstarted turn, edit of the last message, microcompact rewriting tool results), and `/rewind` | heals tool pairs, then **keeps the first N** messages |
| `rollback_to:N:K` | `/rewind` to a message from before the last K compactions | puts back the messages the first of those K summarized, then **keeps the first N** of them; inert when there were fewer compactions |
| `compaction:{json}` | `/compact`, `js --compact`, auto/in-turn/idle compaction | **replaces** the history (below) |
| `system:{"system":"…"}` | first saved launch (REPL, `-p`, a subagent) | none; the newest one is the system prompt a resume sends byte for byte |
| `prompt_seen:<sha256[:16]>` | a saved launch (REPL, `-p`, a subagent) whose prompt files differ from the last hash; written once the model has the reminder | none; a changed hash adds the `prompt-changed` reminder |
| `tool_list:{"version":1,"agent_id","specs"}` | the chat's first model call (again only when a surface without `tool_discovery` changes) | none; every later call and launch sends these tool specs byte for byte |
| `agent:{"agent","stamp"}` | the chat goes on with another agent (`/agent NAME`, `--agent OTHER` on a saved chat), in one write with that agent's `system:` and `prompt_seen:` (`memory.agent_marks`) | drops signed reasoning; the chat is that agent's, on the stamp's model |
| `turn_mode:repl` / `turn_mode:-p` | when the turn mode changes | none; adds the `mode-switch` reminder |
| `workspace:{"root","cwd","binds"}` | `/cd`, `/jail add`, `/jail drop` | none; newest one restored on resume |
| `tool_surface:{…}` | a lazy tool registry's surface changed | none; restored on resume |
| `session_start` | REPL launch | none |
| `turn_interrupted` | ^C or Esc, the turn kept, or js ended during the turn (work and message kept) | none |
| `turn_aborted` | ^C or Esc before the turn showed anything (user message rolled back) | none |
| `error: <text>` | REPL turn raised | none |
| `event:{"kind":…}` | a call failed or had to be changed to go through (`runtime._RECORDED_EVENTS`: `retriable_error`, `fatal_error`, `tool_exception`…); a compaction attempt ended (`kind` `compaction`, see `compaction-and-context.md`) | none |

Only `session_reset`, `rollback_to:`, `compaction:` and `agent:` change the history.

`compaction:` payload: `summary` (str), `keep_from` (int: where the kept tail
starts, counted in the healed live history; a non-int makes the mark inert),
`forced` (bool), `rehydrated` (optional: the whole `<post-compaction-files>` user
message dict), `trigger` (optional: `phase` ∈ `manual`, `between-turn`,
`preflight`, `midturn`, `idle`…, `context_tokens`, `context_window`,
`effective_input_limit`, `forced_recovery`, `attempt_id`: the `id` of the attempt's `event:` mark).

**Index trap**: `rollback_to:N` and `keep_from` count positions in the *current
live list*, which after a compaction starts with the summary message. They are
not line numbers or message-record numbers.

### `usage`: one per model call charged to the session

`{"kind":"usage","version":1,"ts","call":{"model","provider","input_tokens","output_tokens","cache_read_tokens","cache_write_tokens","reasoning_tokens","cost"},"totals":{"calls","input_tokens",…,"cost","unpriced_calls","partly_priced_calls","by_model":{…}}}`

- `input_tokens` counts every prompt token, cache reads and writes included.
- The **last** usage record holds the running totals.
- A usage record is appended when its call finishes, so it usually precedes the
  same turn's message records.
- Subagent (`task`) calls are charged to the worker **and** every session above
  it: never sum usage across a chat and its `agents/` runs.

### `title`, `model_switch`

- `{"kind":"title","ts","title"}`: `/name <text>`. The newest wins. One js wrote
  (`js/chat_title.py`: AUTO_TITLE, `/name auto`) has `"auto":true`; only such a
  title is ever replaced by js.
- `{"kind":"model_switch","ts","stamp":{model,provider,reasoning},"previous":{…}}`:
  `/model` or `/set MODEL`.

**Last stamp** (`session_catalog.last_stamp`): whichever came last of an
assistant `stamp`, a `model_switch` or `agent:` stamp, or a start record's model.
A resume continues on it.

## The message payload

OpenAI-shaped, plus js's own keys. Roles: `user`, `assistant`, `tool`, `system`.

**user**
- `content`: normally a string; the full text the model got. Pastes are already
  expanded. `@file` blocks are inlined (`Attached file: <path> (<n> bytes)` + a
  fence), images become `VISUAL_FILE <path> mime=<m> size=<n> bytes`, directories
  `[User referred to directory <path>]`. Notes js adds are appended as
  `\n\n<js-reminder>…</js-reminder>`.
- `media`: `[{"type":"media","sha256","mime","size"}]`; bytes in the chat's
  `images/<sha256>`.
- `author`: who wrote it when the user did not: `js`, or an agent's name
  (`history_record.js_message`). Absent on the user's own messages, and on
  everything written before the field existed. Never sent to a provider.
- `typed`: the line the user typed, where `content` says something else (an
  `@file`, a pasted image, a skill or command file); `/rewind` gives it back.
  `null`: not the user's words (a subagent's task, an agent's example message).
  Never sent to a provider.
- `steered: true`: injected into a running turn (typed while it ran,
  background-task completions, swarm messages).
- `resume_nudge: true`: js's "Output token limit hit. Resume directly…" after a
  cut-off reply.
- Whole-message harness text: content **starting** with `<js-reminder>` (e.g.
  prompt-changed, the `/quit` note), or `Continue from this previous assistant
  context…` (signed reasoning that could not be replayed).

`<compaction-summary>` and `<post-compaction-files>` are **never** message
records; replay builds them from the compaction mark.

**assistant**
- `content`: answer text (`""` when it only calls tools).
- `tool_calls`: `[{"id","type":"function","function":{"name","arguments":"<raw JSON string>"}}]`.
- `reasoning_content` (plain reasoning), `reasoning_parts`, `reasoning_layout`,
  `part_metadata`, `reasoning_blocks`, `reasoning_from` (signed reasoning and
  the `phase` of Responses texts, replayed only to the same provider+model), `provider_metadata`.
- `incomplete_reason`: `cancelled`, `max_output_tokens`, `content_filter`.
- The model is in the record's `stamp`, not in the message; tokens are in `usage`
  records.

**tool**
- `tool_call_id` (matches the assistant call), `name`, `content`, optional
  `media`.
- An error is a result whose text starts with `ERROR`. A finished shell
  result is its output (stderr merged in) and a last line `[exit N, X.Xs]`;
  one written before 2026-12 starts `shell=…\nexit=N\n--- stdout ---`.
- A call without a result gets a synthetic one,
  `ERROR: tool result was not recorded (session interrupted)`: in memory when the
  chat is read, in the file at the next save.

## How replay rebuilds the history (`memory.load_replay_messages`)

1. Read lines in file order; skip blank, bad JSON, non-dicts.
2. Keep only `message` and `mark` with `version == 1`.
3. `message` → append (expanding `$JS_CHAT/`).
4. `mark` → `rewrite_history`:
   - `session_reset` → clear.
   - `rollback_to:N` → heal, then cut to N. With `:K`, go back to the messages the
     Kth-last compaction summarized first, and cut those.
   - `compaction:` → heal, clamp `keep_from`, then
     `[{"role":"user","content":"<compaction-summary>\n…\n</compaction-summary>"}, rehydrated?, *history[keep_from:]]`,
     with signed reasoning dropped from the tail.
   - `agent:` → drop signed reasoning.
5. Heal the result: each assistant `tool_calls` is followed by exactly one tool
   message per id.

Two views of one file:
- **Live view** (`load_replay_messages`): what the next turn sends.
- **Everything said** (`memory.retained_messages`): every message record minus
  those a `rollback_to` took out. Compaction and reset remove nothing here.
  `session.txt` and the picker's message screen show the same messages.

Old files written before 2026-08-14 may repeat a tool-call id (runs appended
twice); js repairs those epochs (`memory._Reappends`).

## How saving appends (`memory.persist_messages`)

- If this process knows the file is unchanged since its last save, it appends
  only the new suffix.
- Otherwise it replays the file, finds the first index where the live list
  differs, appends `rollback_to:<index>`, then the live messages from there.
- A call without a result is given one first, in the live list and the file.
- A message written again after a `rollback_to:` keeps the `ts` it had.
- If another writer added history-changing records meanwhile, it refuses with
  `OSError(ESTALE, "session changed; reload before saving")`.
- If the file is gone, or lost its end, and holds no message the live list has
  not, what is missing is written again and `SESSION_WRITTEN_BACK` says so. The
  last start record and the title come back too; the usage records and the times
  of the messages do not.

| operation | what lands in the file |
|---|---|
| REPL turn | user message at turn start; assistant/tool messages at each tool-batch checkpoint and at the end; a usage record per call |
| `-p`, subagent, swarm turn (`Conversation`) | same |
| ^C or Esc, the turn kept | the turn's messages, the `turn-interrupted` note + `turn_interrupted` |
| ^C or Esc before it showed anything / failed unstarted turn | `rollback_to:<user msg index>` + `turn_aborted` or `error: …` |
| `/new` | nothing in this chat; a new chat directory is claimed |
| `/rewind` | pending messages, then the `rollback_to:` mark |
| compaction | pending messages, then the `compaction:` mark |
| microcompact clearing | `rollback_to:k` + every message from the first cleared one on, appended again |
| `/name`, `/model` | `title`, `model_switch` |
| `/cd`, `/jail add`, `/jail drop` | `workspace:` mark |
| branch (picker `b` → Enter) | a **new** chat: the parent's lines up to that message verbatim (minus start/title/usage), images and `$JS_CHAT` files linked, a new start record with `branched_from` |

## `session.txt`

A derived transcript for people and `rg`. Regenerated after each write while
`SESSION_TEXT_AUTO_REFRESH` is on (default); `session_text.parse(path).text()` builds it
from scratch.

```
agent: <agent>   dir: <cwd>   mode: <mode>
models: <m1> → <m2> (#NNNN) …
started: YYYY-MM-DD HH:MM   last: YYYY-MM-DD HH:MM   turns: <n>
branched-from: <parent display name> #NNNN | -

#0001 14:02 you  first line of the user message
            continuation lines indented 12 spaces
#0002 14:02 tool:shell  <first line of the assistant text>  $ ls -la  → exit 0, 812B
#0004 14:03 ape  the answer
```

- `head -5 */session.txt` summarizes a project directory (4 header lines + a
  blank). Old files have a 5-line header with `tags: -`.
- `#NNNN` is the position among **all** message records, rolled-back ones
  included, so numbers have gaps. Use it to talk about a message; it matches the
  picker's numbers.
- Speaker words are fixed: `you`, `ape`, `tool:<name>`, `system`.
- An assistant message that calls tools has no row of its own: its first text
  line labels each call row.
- Call line: `$ <first line of command>`, or `key=value` of scalar arguments, cut
  at 200 characters. Outcome: `exit N, SIZE`, `error, SIZE`, or `SIZE`.
- Left out: tool output, reasoning, usage, marks, rolled-back messages, the
  compaction summary.
- **Not** filtered: `<js-reminder>` user messages (shown as `you` rows), steered
  messages, inlined attachments and expanded pastes. Compaction removes nothing.
- `turns:` counts the messages that opened a turn: not steered ones, resume
  nudges, js's own reminders or any other message with an `author`.

## Real lines (shortened)

```json
{"id":"b362839b","parent":null,"kind":"session_metadata","version":3,"ts":1790982456.736,"cwd":"/home/me/js","caller_key":null,"job_id":null,"agent":"defaultagent","model":"claude-opus-5-6","mode":"repl","command":["js"]}
{"id":"77559072","parent":null,"kind":"mark","ts":1790982456.740,"version":1,"marker":"session_start"}
{"id":"ae9cb04c","parent":"77559072","kind":"mark","ts":1790982456.741,"version":1,"marker":"prompt_seen:32a662598332cfb0"}
{"id":"f01a8445","parent":"ae9cb04c","kind":"mark","ts":1790982456.742,"version":1,"marker":"system:{\"system\":\"…\"}"}
{"id":"3a850ac8","parent":"c55b51ba","kind":"message","ts":1790982510.539,"version":1,"message":{"role":"user","content":"/seet ui.net 1"}}
{"id":"a95f8797","parent":"3a850ac8","kind":"mark","ts":1790982511.122,"version":1,"marker":"rollback_to:0"}
{"id":"65fed8ef","parent":"a95f8797","kind":"mark","ts":1790982511.123,"version":1,"marker":"error: ProviderBadRequestError: …"}
{"id":"bf9d7c69","parent":"7f5775d2","kind":"model_switch","ts":1790982586.885,"stamp":{"model":"hyper/Qwen3.7-Plus","provider":"cpa","reasoning":"high"},"previous":{"model":"claude-opus-5-6","provider":"cpa","reasoning":"high"}}
{"id":"c753b935","parent":"d00b1db3","kind":"usage","version":1,"ts":1790982592.623,"call":{"model":"hyper/Qwen3.7-Plus","provider":"cpa","input_tokens":12503,"output_tokens":45,"cache_read_tokens":0,"cache_write_tokens":0,"reasoning_tokens":17,"cost":null},"totals":{"calls":1,…}}
{"id":"8ac0ccf8","parent":"d00b1db3","kind":"message","ts":1790982592.653,"version":1,"message":{"role":"assistant","content":"","tool_calls":[{"id":"call_b77f…","type":"function","function":{"name":"shell","arguments":"{\"command\":\"date\"}"}}],"reasoning_content":"…"},"stamp":{"model":"hyper/Qwen3.7-Plus","provider":"cpa","reasoning":"high"}}
{"id":"c5d1c514","parent":"8ac0ccf8","kind":"message","ts":1790982592.686,"version":1,"message":{"role":"tool","tool_call_id":"call_b77f…","name":"shell","content":"shell=/usr/bin/bash\nexit=0\n--- stdout ---\nFri Oct  2 …"}}
{"kind":"mark","marker":"compaction:{\"summary\":\"## Goal\\n…\",\"keep_from\":97,\"forced\":false,\"rehydrated\":{\"role\":\"user\",\"content\":\"<post-compaction-files>\\n…\"},\"trigger\":{\"phase\":\"idle\",\"context_tokens\":115131,…}}"}
{"kind":"message","message":{"role":"user","content":"[image #1] see this","media":[{"type":"media","sha256":"77a50d35…","mime":"image/png","size":880361}]}}
{"kind":"message","message":{"role":"user","content":"--- messages ---\n[#4 reply a -> you 08:04:23]\nThanks!","steered":true}}
```

The failed turn above is the pattern: user message → `rollback_to:0` → `error:`
mark. A naive reader that ignores marks shows that user message as if it
happened; `scripts/js-session-mine.py` and `retained_messages` do not.

## jq one-liners

These **do not apply marks**: rolled-back turns and pre-compaction history all
show. Use `scripts/js-session-mine.py` when that matters.

```bash
F=session.jsonl
jq -r '.kind' $F | sort | uniq -c                                   # record kinds
jq -r 'select(.kind=="mark") | .marker[0:60]' $F                    # marks
# what the user typed: harness messages skipped, appended reminders stripped
jq -r 'select(.kind=="message" and .message.role=="user" and (.message.resume_nudge|not)) | .message.content | strings
  | select(test("^<(js-reminder|compaction-summary|post-compaction-files)>")|not)
  | gsub("<js-reminder>[\\s\\S]*?</js-reminder>";"") | gsub("\\s+";" ") | .[0:120]' $F
jq -r 'select(.kind=="message") | .message.tool_calls[]?.function.name' $F | sort | uniq -c | sort -rn   # tool use
jq -r 'select(.kind=="message" and .message.role=="tool" and (.message.content|tostring|startswith("ERROR"))) | "\(.message.name): \(.message.content[0:120])"' $F   # failed calls
jq -r 'select(.stamp) | "\(.kind) \(.stamp.provider)/\(.stamp.model) \(.stamp.reasoning)"' $F | uniq -c      # models in order
jq -sc 'map(select(.kind=="usage")) | last | .totals | {calls,input_tokens,output_tokens,cache_read_tokens,cost}' $F   # cost
jq -c 'select(.kind=="session_metadata") | {ts:(.ts|strflocaltime("%F %R")),agent,model,mode,cwd}' $F             # every launch
```

Byte greps that work because the encoding is compact and key order fixed:

```bash
rg -l '"marker":"compaction:' "$JS_HOME/var/sessions"     # compacted chats
rg -l -F '"steered":true' …;  rg -l -F '"incomplete_reason":"cancelled"' …
```

## Using js itself as the reader

From a js checkout (`uv run python`), with `JS_HOME` pointing at the home:

```python
from pathlib import Path
from js import memory
p = Path("~/.js/var/sessions/-home-me-js/repl-2026-11-29-11-19/session.jsonl").expanduser()
live = memory.load_replay_messages(p)     # what a resume sends
said = memory.retained_messages(p)        # everything said, rollbacks removed
```

This is exact (including the `_Reappends` repair of old files) where the script
is an approximation.
`load_replay_messages` also runs `media.adopt`, which copies the chat's images
into that home's `var/cache/images/`; point `JS_HOME` at a scratch home when the
read must leave the real home untouched.
