# Compaction, the context budget and cache accounting

Code: `js/compaction.py` (between-turn trigger, `compact_now`, tail choice,
re-attach), `js/compaction_summary.py` (the summary request),
`js/compaction_settings.py` (setting readers, summary model),
`js/compaction_attempt.py` (an attempt's notices and record), `js/microcompact.py` (tool-result
clearing), `js/turn_budget.py` (in-turn budget), `js/context_budget.py`
(token tracking), `js/context_window.py` (window sizes), `js/cache_keepalive.py`,
`js/runtime.py` (prompt cache key). Prompts: `defaults/etc/snippets/compaction-*.md`.

## Truths that correct common assumptions

| assumption | what the code does |
|---|---|
| compaction deletes history | it appends a `compaction:{…}` mark; every earlier record stays in `session.jsonl` and `session.txt`. Only the replayed list changes |
| it keeps a head and a tail and summarizes the middle | **no head is kept.** Everything before `keep_from` (the first user message and earlier summaries included) is summarized. Result: `[<compaction-summary>, <post-compaction-files>?, tail]`. The system prompt is separate and never summarized |
| the last 16k tokens are kept | `COMPACTION_KEEP_RECENT_TOKENS` (16384) is an *estimated* budget (`context_budget.estimate_message_tokens`), widened so a tool call is never split from its results; the newest message is always kept. In-turn compaction keeps everything from the current user message on; overflow rounds halve the tail |
| auto-compaction fires at 80% of the window | 80% of the **effective** window, and only between turns. The in-turn check fires at 100% of the effective window |
| cache reads are extra context | `input_tokens` already includes cache reads |
| `COMPACTION_AUTO off` disables all compaction | it stops between-turn and in-turn budget compaction; overflow recovery after a provider rejection still clears and summarizes, and idle compaction is not gated by it |
| a failed summary half-replaces history | the replacement commits only after a complete, non-empty, shrinking summary |
| the summary is a cold plain-text request | by default it first replays the conversation's last request from the prompt cache, with whole tool results; plain text is the fallback |
| `/compact up to here` drops the tail | it only forces the compaction (skips the minimum-savings check); the tail rule is unchanged |

## Window and budget

**Window** (`context_window.configured_context_window`): `CONTEXT_SIZE` if set →
`CONTEXT_SIZE_PER_MODEL` (`provider/model`, then `model`) → for local runtimes
(ollama, llama.cpp, vllm, custom base URL) a live probe, then cached server limits →
the models.dev catalog → `CONTEXT_SIZE_UNKNOWN` (1000000). Env: `JS_CONTEXT_SIZE`
(older `JS_CONTEXT_WINDOW` is still read).

**Effective window**:
`max(window // 2, window − min(max_out, COMPACTION_REPLY_RESERVE_TOKENS) − COMPACTION_HEADROOM_TOKENS)`.
Example: 200k window, 64k max output → reserve 20000, headroom 4096 → 175904
effective; between-turn compaction starts near 140.7k.

**Current context** (`context_budget.TokenState`): last provider usage
`input_tokens + output_tokens`, plus an estimate of messages added since, plus any
change in system prompt/tool size. With no valid anchor all of it is estimated.
There is one estimator: per text, the larger of chars ÷ `COMPACTION_CHARS_PER_TOKEN`
and a lexical count. The tail, a summary's savings and what a rewrite removed
are counted with it too.

**Attachment room** (`context_window.attachment_room`): `effective − current`,
the current context counted as the turn's budget check counts it (the provider
anchor when there is one, the system prompt and tool specs included). A message
that fills no more never makes the check compact before the model sees it, so
an attachment never sets off a compaction; the between-turn trigger after the
turn reads the chat as usual. The files re-attached after a compaction are held
to the same room, measured on the compacted history.

## Triggers

1. **Between turns** (after each REPL turn, after a saved `-p` run, in
   `Conversation`), gated by `COMPACTION_AUTO`. `fullness = prompt / effective`:
   - ≥ `COMPACTION_WARN_AT` (0.5): one "Context N% full. Auto-compaction armed."
     notice when history has a prefix eligible for summary and the check leaves
     history in place. The check stays silent when there is no eligible prefix
     or when a pause skips the compaction attempt.
   - ≥ `COMPACTION_START_AT` (0.8): compact;
   - ≥ `COMPACTION_FORCE_AT` (0.9): forced (skips the minimum-savings check).
   Paused after `COMPACTION_CONSECUTIVE_MAX` (2) in a row until fullness drops below
   START_AT. Thresholds not ordered WARN ≤ START ≤ FORCE fall back to defaults.
2. **In-turn budget** (`TurnBudget.fit`, before every model call, phases
   `preflight`/`midturn`), when the request exceeds the effective window. In order,
   stopping at the first step that fits:
   1. clear old tool results (microcompact), only if the cache is cold
      (`now − last request ≥ COMPACTION_CACHE_TTL`) or the provider already refused;
   2. summarize everything before the current user message (the current turn
      stays verbatim);
   3. clear now if step 1 waited;
   4. summarize the current turn itself, keeping a `COMPACTION_KEEP_RECENT_TOKENS`
      tail (halved per overflow round under force).
3. **Overflow recovery**: a provider context-overflow error or a silent overflow
   (`SILENT_OVERFLOW_RECOVERY`) spends one of `COMPACTION_OVERFLOW_ROUNDS_MAX` (3)
   rounds: clear tool results keeping `COMPACTION_OVERFLOW_KEEP_TOOL_RESULTS // round`,
   else `fit(force=True)`. Only the rejected request is resent; tools do not rerun.
4. **Idle** (REPL only): when a running cache keepalive (Claude route,
   `CACHE_KEEPALIVE` on, no `THINKING_BUDGET`) stops at
   `CACHE_KEEPALIVE_IDLE_MAX` (3600 s), with `CACHE_KEEPALIVE_COMPACTION` on and
   context ≥ `CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN` (50000), an unforced idle
   compaction. `COMPACTION_AUTO` does not gate it. Only its failure is printed.
5. **Manual**: `/compact [-m MODEL] [focus]` (unforced; may be skipped for low
   savings) or `/compact up to here` (forced, empty focus) targets the focused
   chat while it is idle. A worker uses its own config and saved journal;
   input waits for compaction before continuing there. Offline,
   `js --compact SESSION [-p FOCUS | -p -] [-m MODEL]` forces it on an existing
   session file. The offline command builds the config without resuming the
   session, so `same` means the configured model of the chat's agent (or
   `--agent`'s), not the session's last model: pass `-m`. `/compact auto on|off` sets
   `COMPACTION_AUTO`.
   Between-turn compaction runs after REPL turns, after a saved `-p` run that
   printed an answer, and in `Conversation.ask()` (swarm); subagent runs do not
   get it.

## What a summary keeps

- **Tail**: `tail_start` walks back from the end within the token budget,
  then backs up so an assistant `tool_calls` message keeps its results.
- **Re-attached files**: files in the read ledger, newest mtime first, re-read from
  disk: up to `COMPACTION_REATTACH_FILES_MAX` (5), ≤
  `COMPACTION_REATTACH_FILE_TOKENS_MAX` (5000) each, ≤
  `COMPACTION_REATTACH_TOKENS_MAX` (50000) total, as one `<post-compaction-files>`
  user message stored in the mark's `rehydrated`. Dropped if they would eat the
  savings.
- **Previous summary**: pulled out and passed as `<previous-summary>` to update.
- **Skips**: nothing to summarize, savings below `COMPACTION_MIN_SAVINGS_TOKENS`
  (400) when unforced, or a summary that does not shrink the history. Automatic
  skips are silent.

## How the summary is produced

- Model: `/compact -m MODEL` → `COMPACTION_EXTERNAL_MODEL` (`same` = the active
  model).
- **Cache replay** (when `COMPACTION_REUSE_CACHE` is on and the route matches the
  cached request): resend the conversation's last request plus the new messages and
  one instruction message (`compaction-replay.md` / `compaction-replay-update.md`),
  same model, tools, effort and cache key, so the prefix is read from cache. A
  reply that is cut short, a tool call, or has nothing under any heading asked for (the
  agent going on with its work) falls through to the plain-text path.
- **Plain-text fallback**: the prefix serialized as `[User]`, `[Assistant]`,
  `[Assistant tool calls]`, `[Tool result name]` … paragraphs, long parts clipped
  to `COMPACTION_SUMMARY_RESULT_CHARS_MAX` (2000; 0 = whole), sent with no tools
  (`compaction-summary.md` + `compaction-start.md`/`compaction-update.md` +
  `compaction-clipping.md`).
- Headings asked for: Goal; What the user asked for and said; Decisions and rationale; Files and code; Commands and
  outcomes; Errors and fixes; Pending and next step.
- An overflowing summary request is split in halves recursively (depth ≤ 3).
- Output cap: `min(COMPACTION_SUMMARY_TOKENS_MAX, COMPACTION_SUMMARY_REQUEST_TOKENS_MAX, model max output)`
  (32000 each by default).
- Hook: `COMPACTION_HINT_COMMAND` runs (under `COMPACTION_HINT_SHELL_PROGRAM`,
  timeout `COMPACTION_HINT_TIMEOUT` 30 s) in the project directory; its stdout is
  guidance for the summarizer; failure only warns. Events `pre_compact` and
  `post_compact` reach `on pre_compact …` / `on post_compact …` handlers.

## Breakers

- `COMPACTION_FAILURES_MAX` (3) failed automatic summaries in a row: "Auto-compaction
  paused after N failed summaries in a row. /compact retries it." Clearing still
  runs. Any successful compaction, a manual `/compact` included, resets it.
- No automatic retry of a failed summary beyond the transport's normal retries.

## In the record

Commit order: pending messages are persisted, then
`{"kind":"mark","marker":"compaction:{\"summary\":…,\"keep_from\":N,\"forced\":…,\"rehydrated\"?:…,\"trigger\"?:{…}}"}`
is appended, then the live list is replaced. Resume replays the mark the same way.
Microcompact clearing is recorded as `rollback_to:k` followed by every message from
the first cleared one onward, appended again (the cleared ones with content
`[old tool result cleared]`); the originals remain earlier in the file.

## Microcompact (no model call)

Replaces an old tool result's content with `[old tool result cleared]` and drops its
media. Eligible: string content ≥ 400 chars or carrying media, not already cleared,
not a loaded skill. The newest `COMPACTION_KEEP_TOOL_RESULTS` (20, halving each
round) are left. Runs only in-turn and in overflow recovery, never between turns.

## The attempt's record

Each attempt that runs in a saved chat appends one mark when it ends
(`compaction_attempt.CompactionAttempt.finish`; automatic attempts that skip
silently write none): `event:{"kind":"compaction","stage","detail","elapsed_s","id","operation","model","trigger",…}`.

- `stage`: `success`, `skipped`, `failure`, `cancelled`; `detail` is the result
  line or the error.
- `operation`: `summary` or `tool-result-clearing`.
- A summary adds `forced`, `focus`, `messages` (how many there were),
  `keep_from`, `tail_tokens`, `min_savings`, `original_estimate`,
  `tail_estimate`, then, as far as it got, `guidance`, `replayed_messages`,
  `replay_refused`, `split_depth`, `split_error`, `reply`, `finish_reason`,
  `incomplete_reason`.

**To debug a bad compaction**, read its mark, then the `compaction:` mark whose
`trigger.attempt_id` is its `id`; the messages it summarized are still in the
file:

```bash
jq -c 'select(.kind=="mark") | .marker | select(startswith("event:")) | .[6:] | fromjson | select(.kind=="compaction")' session.jsonl
```

## Cache accounting

- Prompt cache key per session: `"js-" + sha256(agent_id + "\0" + session file path)`,
  cut to 64 chars; none for unsaved runs. Sent as `prompt_cache_key` to endpoints
  that accept it (api.openai.com, api.deepseek.com, cliproxyapi transports). The
  Anthropic wire gets cache breakpoints instead (`ANTHROPIC_PROMPT_CACHE`).
- Status bar `cache N%` = last call's `cache_read_tokens / input_tokens` (last
  call only, not a session total). `ctx N` = context tokens at the last budget
  check. There is no `/context` command; `/stats` shows spend.
- Cache-break notice: a cache read that drops > 5% and ≥ 2000 tokens against the
  previous response of the same model prints "Prompt cache break: …".
- Byte-stable resume: the system prompt is the recorded `system:` mark and history
  is replayed exactly, so a resumed session hits the same cache prefix.
- **Keepalive** (`CACHE_KEEPALIVE` on): while the REPL is idle, resend the last
  request with `max_output_tokens=1` at `min(0.9×TTL, TTL−10 s)` after the last
  read, TTL = `COMPACTION_CACHE_TTL` (300). Claude routes only; never with
  `THINKING_BUDGET`. Stops at the idle limit, on a < 50% cache read, on failure, or
  on a route change. Prints nothing, but one line when it fails
  for want of a login, access or credit; the status bar shows
  `warm HH:MM`, the trace each refresh and why it stopped.

## Settings (all `/set`-able; env `JS_<NAME>`)

| setting | default |
|---|---|
| `COMPACTION_AUTO` | on |
| `COMPACTION_WARN_AT` / `COMPACTION_START_AT` / `COMPACTION_FORCE_AT` | 0.5 / 0.8 / 0.9 |
| `COMPACTION_HEADROOM_TOKENS` / `COMPACTION_REPLY_RESERVE_TOKENS` | 4096 / 20000 |
| `COMPACTION_KEEP_RECENT_TOKENS` / `COMPACTION_MIN_SAVINGS_TOKENS` | 16384 / 400 |
| `COMPACTION_KEEP_TOOL_RESULTS` / `COMPACTION_OVERFLOW_KEEP_TOOL_RESULTS` | 20 / 20 |
| `COMPACTION_REATTACH_FILES_MAX` / `_TOKENS_MAX` / `_FILE_TOKENS_MAX` | 5 / 50000 / 5000 |
| `COMPACTION_CHARS_PER_TOKEN` | 4.0 |
| `COMPACTION_EXTERNAL_MODEL` | same |
| `COMPACTION_SUMMARY_TOKENS_MAX` / `COMPACTION_SUMMARY_REQUEST_TOKENS_MAX` | 32000 / 32000 |
| `COMPACTION_SUMMARY_RESULT_CHARS_MAX` | 2000 |
| `COMPACTION_REUSE_CACHE` | on |
| `COMPACTION_FAILURES_MAX` / `COMPACTION_CONSECUTIVE_MAX` / `COMPACTION_OVERFLOW_ROUNDS_MAX` | 3 / 2 / 3 |
| `COMPACTION_CACHE_TTL` | 300 |
| `COMPACTION_HINT_COMMAND` / `COMPACTION_HINT_SHELL_PROGRAM` / `COMPACTION_HINT_TIMEOUT` | unset / "" / 30 |
| `CONTEXT_SIZE` / `CONTEXT_SIZE_PER_MODEL` / `CONTEXT_SIZE_UNKNOWN` | unset / {} / 1000000 |
| `ATTACHMENT_INLINE_MAX` | 65536 (REPL, steered lines, ACP) |
| `CACHE_KEEPALIVE` / `CACHE_KEEPALIVE_IDLE_MAX` / `CACHE_KEEPALIVE_COMPACTION` / `CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN` | on / 3600 / on / 50000 |
| `SILENT_OVERFLOW_RECOVERY`, `ANTHROPIC_PROMPT_CACHE` | on, on |

`/set compaction` lists the group. Integer readers fall back to the default for
≤ 0 or garbage (a few, like `COMPACTION_KEEP_TOOL_RESULTS`, accept 0).
