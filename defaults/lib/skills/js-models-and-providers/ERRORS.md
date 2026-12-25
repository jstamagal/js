# Errors, retries and the "no answer" paths

## 1. Who retries

- **Nothing below js retries.** `model_client._open_stream` sets `sdk_client.max_retries = 0`; `js/chat_completions.py` sends once.
- **A turn's model call** is retried by `turn_call.ModelCaller.call`.
- **Other calls** (compaction summary, login test) go through `retry.call(request, budget)`.

**One place decides**: `js/failures.py` `decide(status, words)`, asked by
`provider_errors.judge` on every failed chat, subagent, swarm, title, commit,
compaction and `js generate` request. Its answer is on the error as `verdict`.
The server's words come before the status.

| Answer | When |
| --- | --- |
| retry | overloaded or rate limited by its words; 429, 502, 503, 504, 529 with no words js knows; a connection that broke behind the server (`connection reset by peer`, on a 5xx); `ai.ProviderConnectionError` (refused, `ProviderTimeoutError`, a stream cut mid-reply); `StreamIdleError`, `ConnectTimeoutError` |
| switch: the role's next model, else the run ends | out of money (`credit balance`, `insufficient_quota`, on any status); a limit for hours or days; no such model, a parameter it does not take, a context overflow no compaction cured; `FirstByteTimeoutError` (a resend starts the prefill over); a 500 and every other status |
| stop | the request itself is broken (`invalid tool call arguments`): the next model would be sent the same |

A 429 or rate-limit text on a **subscription login** (Codex, Antigravity,
Claude) is never sent again: retry becomes switch, and no role asks that login
until the user's next message (`model_roles.limited`; to a swarm, what a person sends its bus,
`swarm.Room.by_hand`). Behind a proxy or a server of your own the
model's name says which login (`failures.subscription`). CLIProxyAPI retries a
429 itself with its other logins (`request-retry`) before js sees it; all of
them cooling down is `model_cooldown`, none left is `auth_unavailable`.

**A retry is a full resend.** Partial text from a dropped stream is thrown
away (`sink.clear()`); nothing resumes mid-reply. In the REPL, text already
streamed stays on screen and the fresh reply follows it.

| Setting | Default | Meaning |
| --- | --- | --- |
| `RETRY_COUNT_MAX` | 3 | retries after the first request |
| `RETRY_BACKOFF_START` / `_MULTIPLIER` / `_MAX` / `_JITTER` | 8 / 1 / 8 / 0 | `min(min(start·mult^n, max) + U(0, jitter), max)`: a flat 8 s by default |
| `RETRY_WAIT_MAX` | 120 | stop at once if `Retry-After` / `retry-after-ms` asks for longer (0 means honour any wait) |
| `CONNECT_TIMEOUT` | 15 | TCP + TLS handshake |
| `FIRST_BYTE_TIMEOUT` | 0 (off) | request sent → first byte (prefill) |
| `STREAM_IDLE_TIMEOUT` | 300 | silence between bytes after the first |

What a run prints (real output, dead endpoint, `--extra RETRY_COUNT_MAX=1`):

```
*** openai+http://qwen@127.0.0.1:9/v1 · medium
*** openai/qwen: Connection failed: 127.0.0.1 All connection attempts failed; trying again in 8.0s (1 of 1)
*** openai/qwen: Connection failed: 127.0.0.1 All connection attempts failed; stopped after 1 retries
*** Continue: js -u openai+http://qwen@127.0.0.1:9/v1 -r medium --home ... --session prompt-...
```

Later tries that fail alike print nothing; the session has a `provider_retry` record of each. A role that goes on ends its line with `going on with MODEL` in place of `stopped`.

## 2. Rejections js works around (`turn_call.ModelCaller.call`)

| Case | Detected by | What js does |
| --- | --- | --- |
| Context overflow | `provider_errors.is_context_overflow_error`: 413, `context_length_exceeded`, "prompt is too long", "maximum context", llama.cpp `exceed_context_size`, Gemini "exceeds the maximum number of tokens", ... (rate-limit text is excluded) | up to `COMPACTION_OVERFLOW_ROUNDS_MAX` (3) rounds: clear old tool results (microcompact), else summarize with half the tail each round, then resend |
| Silent overflow | prompt tokens over the window, or 0 output cut by the cap with the prompt ≥ 99 % of the window | `SILENT_OVERFLOW_RECOVERY on`: shed history; resend only if nothing was shown |
| Signed reasoning refused | "invalid `signature` in `thinking` block", "cannot be modified", `invalid_encrypted_content`, ... | `SIGNED_REASONING_RECOVERY on`: once per call, restart the thinking turn or drop signed reasoning, then resend |
| Images refused | "does not support vision", "image_url is only supported", "accepts text only", ... | mark the model text-only for the run, drop images, resend |
| Output cap cut the reply | finish `length` | escalate the cap once (up to `OUTPUT_TOKENS_RETRY_MAX` 64000) if nothing was shown, then up to `OUTPUT_RESUMES_MAX` (3) resume nudges |
| Escalated cap refused | any error on the larger cap that its retries do not cure | keep the reply the configured cap cut; resume nudges go on from it |
| Auth failure | `ai.ProviderAuthenticationError` | the role's next model, else `x/m: 401 ...; run `js --login x` or `set API_KEY <value>`` |
| Content policy / safety refusal (e.g. an upstream `cyber_policy`) | no special handling | a 400 goes on to the role's next model, or ends the run; `finish_reason content_filter` gives `Response incomplete: content_filter` and goes nowhere |

## 3. "The model returned no answer."

A `-p` run prints `The model returned no answer.` and exits 1 when
the last assistant message after the last user record has no text. A reply
the output cap cut short counts with the replies that resumed it. The causes in the code:

| Cause | How you can tell | Fix |
| --- | --- | --- |
| Reasoning used the whole output budget, every attempt | finish `incomplete:max_output_tokens`, reasoning tokens high, text empty | raise `--max-out`; lower `-r`; on Anthropic set `THINKING_BUDGET`; on DeepSeek lower `DEEPSEEK_REASONING_TOKENS_MAX`; raise `OUTPUT_RESUMES_MAX` |
| Content filter | `Response incomplete: content_filter` | rephrase or change model; js does not retry it |
| Model ended cleanly with empty text (finish `stop`) | no notice at all | no recovery path exists. Usually a chat-template or proxy issue (reasoning in the wrong field, `enable_thinking` template). Try `--template-kwargs enable_thinking=false`, check with `--debug` |
| Retry loop ran out | `Turn stopped: the model call failed on every retry.` | see § 1 |

The model-output-limit nudge text is the snippet `output-limit-resume` ("Output token limit hit. Resume directly...").

## 4. Full troubleshooting table

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Provider 'x' is not logged in. Run `js --login x`.` | known prefix, no saved login, no pin (env key alone routes only `openrouter`) | `js --login x`; or `JS_PROVIDER=x` and a bare id |
| `model: none is set; run js --login` | fresh home: js ships no model | `js --login`, Roles, Enter on DEFAULT |
| `model: none is set; pick one with /model or -m` | there is a login, and the role `default` is empty | the same, or `js auth login NAME --default-model ID` |
| `Model 'box/m' has no provider and no login.` | `MODEL` names a login that is not here | `js auth login box ...`, or name another model |
| `NAME: no login lists a model of that name` | a short name (`opus`) none of the lists js read has a model for; a paid API it did not ask is named with the `anthropic/…` that goes there | `js --list-models names`; `js auth login`; or pin the name in `MODEL_ROLES` |
| `NAME: you have no login yet.` | a short name with no saved login; a key in the environment is none | `js auth login` |
| `Invalid provider name: '...'` | first slash segment has characters outside `[A-Za-z0-9_.-]` | quote or fix the model id |
| `provider 'omp' has no base URL configured; refusing to fall back to the 'openai' SDK default endpoint and credentials.` | borrowed-SDK provider (`omp`, `cliproxyapi`, `openai-completions`, custom login) without a base URL | set its `*_BASE_URL`, `BASE_URL`, or the login URL |
| Requests go to `/v1/messages` and 404 | `-u` URL without `/v1` → Anthropic wire | add `/v1` or the `openai+` prefix |
| `-u http://m:x@h/v1` sends model `m:x` | `x` is not a secret, so it stays in the model | real key, or `JS_API_KEY=x` |
| `ProviderNotFound` / "Could not list the models" at `js auth login` | wrong shape or URL; the login is saved anyway, exit 1 | `js auth login <id> --base-url URL --all-models` |
| `The login screen needs a terminal` | `js --login` with no flags and no TTY | log in with flags: `js auth login --help` |
| `--base-url is needed: ...` / `--api-key or --api-key-env is needed: ...` | `js auth login` could not ask: no TTY, `--non-interactive` or `--json` | give that flag |
| `--list-logins requires --json` | text mode not supported | add `--json` |
| Key visible in `--list-logins --json`, `js auth list --json` / while typing | `PARANOID_MODE off` (default) | `set PARANOID_MODE on` |
| `LoginsCorruptError` on save | `logins.toml` is not valid TOML | fix the file by hand; js will not overwrite it |
| `HOME_PREVIOUS_LAYOUT` and "Not starting" | home still in the layout before `etc/` and `var/` (`~/.js/auth/logins.toml`); the code reads only `~/.js/etc/auth/` | js does not read that home; `js init -b` starts a new one, whose logins go in `etc/auth/` |
| 400 on the effort word | endpoint does not serve it; the word went out as typed (unknown family, or no provider) | `-r` with a served level; add the family to `reasoning._FAMILY_EFFORTS` |
| `off` on Claude 5.5+ still thinks | `disabled` is a 400 there; js sends effort `low` | expected; use `low` |
| 400 with `THINKING_BUDGET` on Claude 4.7+ | budgets are rejected there | unset `THINKING_BUDGET`, use `-r` |
| 400 `Unsupported parameter(s): prompt_cache_key` | should not happen (host-gated); a custom fork sending it | check `accepts_prompt_cache_key` |
| 400 `Extra inputs are not permitted` on replayed `reasoning` | backend rejects replayed reasoning (glm) | handled for `glm`; add the family to `reasoning.rejects_reasoning_replay` |
| 400 `MissingSessionID` from opencode-go | header missing | js adds `x-opencode-session`; check `EXTRA_HEADERS` doesn't clobber it |
| No chain of thought from a local / proxy model | endpoint streams no `reasoning_content`, or the template puts thinking in the text | check with `--debug`; `--template-kwargs`; through CPA keep `CLAUDE_PROXY_INCLUDE_REASONING on` |
| `...peer closed connection...; trying again in 8.0s (1 of 3)` | the stream was cut (proxy restart, server OOM) | retried from scratch; fix the server, or raise `RETRY_COUNT_MAX` |
| Long silence, then `no response bytes for 300s after the first (STREAM_IDLE_TIMEOUT)` | stalled stream | raise `STREAM_IDLE_TIMEOUT` for slow local models |
| `no response byte Ns after the request was sent (FIRST_BYTE_TIMEOUT)` | huge prefill on a slow box (only when set) | raise it or set `0` (it is not retried) |
| `stopped: it asks for a wait of Ns` | `Retry-After` > `RETRY_WAIT_MAX` | raise `RETRY_WAIT_MAX` or set 0 |
| `not sent again: Claude limits this login` (or Codex, Antigravity) | a rate limit on a subscription login | wait; give the role a model on another login |
| `The model returned no answer.` | see § 3 | see § 3 |
| `Reply hit its output cap of N; sending again with M.` | cap hit before anything showed | informational; set `--max-out` higher to avoid the resend |
| Images not sent / model says it can't see | `vision=off` in the banner | `set VISION on` / `JS_VISION=1` |
| `{model} takes no images; dropped them, sending again` | endpoint refused images | expected; text-only for the rest of the run |
| `ctx=1000000` in the banner; late compaction; overflow errors | no context window found | `set CONTEXT_SIZE N`, or `CONTEXT_SIZE_PER_MODEL`; for llama-server log in as `llama.cpp` (uses `/props`) |
| Wrong context window for a model | models.dev match picked another row | `lookup_limits(...)` to see the row; override with `CONTEXT_SIZE_PER_MODEL` |
| Catalog seems old | refresh is background-only and throttled | `js --refresh-model-catalog` |
| Model does fewer parallel tool calls than in another harness | js sends no `parallel_tool_calls`; the provider default applies | `EXTRA_PARAMS {"parallel_tool_calls": true}` if the endpoint honours it |
| Upstream content-policy refusal ends the run | no special handling | give the role a next model, or switch with `-m` |
| Agent's `model:` ignored | the run pinned a model (`-m`, `JS_MODEL`, `--extra`, or jsrc `MODEL` for the main agent) | drop the pin, or pass `-a agent` without `-m` |
