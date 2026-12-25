# What a request carries

One function builds every model call's parameters:
`request_params.build_request_params(model_id, provider_id, provider_base_url, max_output_tokens, reasoning_effort, thinking_budget, provider_extra, sampling, cache_key, settings, wire)`.
It returns an `ai` `InferenceRequestParams`, and the SDK translates each field
to the wire. `request_params.wire_fields(params)` reads back `max_out`,
`effort`, `thinking` and `DEEPSEEK_REASONING_TOKENS_MAX`, which is what the
run banner and the debug trace show.

## 1. Reasoning effort

**Settings and inputs:**
- `EFFORT` defaults to `medium` (`defaults/settings.json`).
- `-r/--reasoning WORD`; env `JS_EFFORT`, then `JS_REASONING`; `/set EFFORT`.
- agent.yaml `reasoning:` and `models:` profiles `reasoning:`; the login `defaults`/`model_defaults` key `EFFORT`.
- The `task` tool's `reasoning` argument.
- When nothing sets it, none is sent.

**What a value may be.** Any single word is valid (`setting_values.coerce_value`). js does not filter words, on purpose: custom chat templates define their own levels.

### Non-Anthropic wires (chat completions, Responses, DeepSeek, models.dev SDKs)

`ReasoningParams(effort=translate_effort(word, allowed))`. The SDK sends it as
`reasoning_effort` on chat completions and `reasoning.effort` on Responses.

- `allowed = reasoning.supported_efforts(model)` only when the route has a provider (`wire.explicit_provider`). A route with no provider sends the word as typed, even for a known family.
- A ladder word (`none minimal low medium high xhigh max`; `off` is `none`) snaps to the nearest served stop, and a tie goes to the lower one: `max` on kimi → `high`, `minimal` on glm → `none`. Any other word goes out verbatim.

| family substring | served |
| --- | --- |
| `mimo` | low, medium, high |
| `kimi` | minimal, low, medium, high |
| `glm` | none, low, medium, high, xhigh, max |
| `deepseek` | low, medium, high, xhigh, max |
| `minimax-m3.1-flash` | low, medium, high, xhigh, max |

The DeepSeek wire also gets `max_reasoning_tokens = DEEPSEEK_REASONING_TOKENS_MAX` (32000) unless effort is `none`/`off`.

### Anthropic wire (`reasoning.anthropic_thinking`, `minimax_thinking`)

| Model | effort word | Sent |
| --- | --- | --- |
| name contains `claude`, `fable` or `mythos` | ladder word | `thinking={"type":"adaptive","display": ANTHROPIC_THINKING_DISPLAY}` (default `summarized`) + `output_config.effort` snapped to {low, medium, high, xhigh, max}; Claude 4.6: {low, medium, high, max} |
| same | `off` / `none` on Claude ≥ 5.5 except haiku, fable, mythos | no `thinking`; effort `ANTHROPIC_REQUIRED_EFFORT` (`low`), because `disabled` is a 400 there |
| same | `off` / `none` on any other Claude | `thinking={"type":"disabled"}`, no effort |
| any other model on the wire | any | the effort word as typed; `thinking` only if `THINKING_BUDGET` is set |
| provider `minimax` | see `minimax_thinking` | M4 and M3.1-Flash always think (adaptive + snapped effort); M3 thinks only with `{"type":"adaptive"}`, and `off` gives disabled |

**`THINKING_BUDGET N`** makes `thinking={"type":"enabled","budget_tokens":N}`.
- It replaces adaptive thinking, but only when an effort is set and is not `off`.
- While `thinking` is on, budgeted or adaptive, js drops `temperature` and `top_k` (Anthropic rejects them beside it). Claude 4.7 and later get neither, nor `top_p`, thinking or not.
- Claude 4.7 and later reject budgets, per `docs/models-and-providers.md`. js does not check this; the endpoint answers 400.

A `thinking` key you put in `EXTRA_PARAMS` wins over the one js plans (`setdefault`).

### Reasoning in history

- **Signed reasoning** (Anthropic thinking signatures, Responses encrypted content) is stored with its `{provider, model}` origin, and replayed only to that same provider and model (`reasoning.replays_signed_reasoning`).
- **Responses** requests send `store: false`, ask for `reasoning.encrypted_content` and carry earlier items whole, never by id.
- **Model families that reject replayed reasoning** on chat completions (`reasoning.rejects_reasoning_replay`: `glm`) have it stripped before send.
- **Through CLIProxyAPI on the OpenAI wire** (transport `cliproxyapi`), Claude's thinking blocks travel as `reasoning_blocks`, and js asks for them with `include_reasoning: true` (`CLAUDE_PROXY_INCLUDE_REASONING on`).
- **Other operator-run OpenAI endpoints** replay reasoning as `reasoning_content` (`chat_completions.ChatProvider`, `Wire.reasoning_content`).

**Seeing reasoning.** Hidden; Ctrl-O shows it with the run or the answer it led to, `/debug` and `--debug` stream it.
- No chain of thought from an OpenAI-shaped proxy usually means the endpoint does not stream `reasoning_content`/`reasoning`. Check with `--debug` and the request trace.
- Claude on the direct Anthropic wire only shows summaries (`display: summarized`).
- **Narration.** Newer Claude models send what they say before a tool call, when it is longer than a line or so, as a second `thinking` block that sums it up. Only its signature tells it from reasoning (`reasoning.is_narration`), and that comes at the block's end: js shows a reply's first thinking block as it streams and a later one once it is whole, narration as the agent's own words. The record keeps the block among its reasoning, so it goes back as it came; what reads a record's words asks `history_record.said`.

## 2. Sampling

**Fields** (`sampling.SAMPLING_FIELDS`, each a flag `--<field-with-dashes>`
and a setting `<FIELD>`): `temperature`, `top_p`, `top_k`, `min_p`,
`top_n_sigma`, `repetition_penalty`, `presence_penalty`, `xtc_probability`,
`xtc_threshold`, `dry_multiplier`, `dry_base`, `dry_allowed_length`,
`dry_penalty_last_n`, `dry_sequence_breakers` (a list).

**Where each goes on the wire:**

| Wire | Sent as SDK params | Everything else |
| --- | --- | --- |
| Chat completions | temperature, top_p, presence_penalty | top-level body via `extra_body` (`top_k`, `min_p`, DRY, XTC... as llama.cpp/vLLM read them) |
| Responses | temperature, top_p | `extra_body` |
| Anthropic | none (the SDK's `messages.stream()` takes no sampling args) | all set fields in `extra_body` |

**Precedence** (`login_defaults.LAYERS`, merged by `login_defaults.resolve` each time):

```
agent default < jsrc < server < model < role < agent < chat < asked < env < flag < resume < set
```

- **server / model:** a login's `defaults` / `model_defaults[model]`.
- **agent:** agent.yaml `sampling:` and `reasoning:` (and a matched `models:` profile).
- **env:** `JS_TEMPERATURE` and the other `JS_<FIELD>`.
- **flag:** `--extra KEY=V` entries, then the sampling flags, which `cli._setting_flag_extras` appends after them. So `--temperature 0.2` beats `--extra TEMPERATURE=0.9`, and within the flag layer the later argument wins.
- **resume:** a resumed session's stamped effort.
- **set:** `/set` in the REPL.

Other request fields:
- `EXTRA_PARAMS {}` is raw body passthrough. A nested `extra_body` key is folded up. Its keys win over sampling fields that went to `extra_body`.
- `TEMPLATE_KWARGS` / `--template-kwargs KEY=VALUE[,...]` becomes `chat_template_kwargs` (llama.cpp, vLLM). Example: `--template-kwargs enable_thinking=false`.
- `EXTRA_HEADERS` is laid over the login's headers.

## 3. Output cap

- **The setting.** `OUTPUT_TOKENS_MAX`, unset by default. Set it with `--max-out N`, env `JS_OUTPUT_TOKENS_MAX` or `JS_MAX_OUTPUT_TOKENS`, or agent.yaml `max_tokens` (the lowest layer, used only if nothing else sets it).
- **Unset, on a non-Anthropic wire:** no cap is sent; the server default applies. The banner shows `max_out=provider-default`.
- **Unset, on the Anthropic wire** (`max_tokens` is required), the first of:
  1. the login model cache's `max_output_tokens`;
  2. the models.dev output limit, ignored when it is ≥ the context window (a placeholder; kimi-k3 lists 1048576);
  3. `ANTHROPIC_OUTPUT_TOKENS_MAX` (131072).

**When a reply hits the cap** (`finish_reason` `length`, which becomes `incomplete:max_output_tokens`):
1. **Escalation, once per turn, if nothing has been shown yet.** The new cap is min(`OUTPUT_TOKENS_RETRY_MAX` 64000, the model's ceiling, window − prompt).
2. **Up to `OUTPUT_RESUMES_MAX` (3) resume nudges.** A user message from the snippet `output-limit-resume`.
3. **Then** `Response incomplete: max_output_tokens`.

Truncated tool calls are dropped and replaced with a notice. See `ERRORS.md` § No answer.

## 4. Context window (`context_window.resolve_context_window`)

The first of these that answers:

1. **`CONTEXT_SIZE`.** Env `JS_CONTEXT_SIZE`/`JS_CONTEXT_WINDOW`, or a parameter on the saved login.
2. **`CONTEXT_SIZE_PER_MODEL`.** A map keyed `provider/model`, then `model`: `set CONTEXT_SIZE_PER_MODEL {"mybox/qwen3.8-27b": 131072}`.
3. **A local probe.** For transports `ollama`, `llama.cpp`, provider `vllm`, or any custom base URL, `model_metadata.probe_local_context_window` (`MODEL_CONTEXT_PROBE on`, 3 s cap; only successful answers are cached):
   - llama.cpp: `GET <root>/props?model=<id>`;
   - ollama: `POST <root>/api/show`;
   - OpenAI-ish: `GET <base>/models`, then `GET <base>/models/<id>`.

   It reads any of `context_length`, `context_window`, `max_context_length`, `max_context_window`, `max_model_len`, `max_model_length`, `max_position_embeddings`, `max_seq_len`, `max_sequence_length`, `max_input_tokens`, `n_ctx`, `num_ctx`, at any depth. OpenAI's own endpoint is never probed.
4. **The login model cache's limits.**
5. **models.dev.** For local runtimes it is capped by the cache's `training_context_window`.
6. **Nothing.** `CONTEXT_SIZE_UNKNOWN` (1000000), and the banner shows `ctx=1000000`.

Compaction fires at fractions of the effective window: warn 0.5, start 0.8, force 0.9. The window is reduced by `min(max_out, COMPACTION_REPLY_RESERVE_TOKENS)` and `COMPACTION_HEADROOM_TOKENS`.

## 5. models.dev metadata and matching

**The catalog.**
- js keeps a writable SQLite mirror under `$JS_HOME/var/cache/` (`paths.model_catalog_db_path`, plus a status file). The `modelsdotdev` package's bundled DB is only the seed.
- When the mirror is older than `MODEL_CATALOG_AGE_MAX` (28800 s = 8 h), or lacks the `model_release_dates` table, and `MODEL_CATALOG_AUTO_REFRESH on`: a detached `python -m js.model_catalog` refreshes it. At most one starts per 300 s (a `refresh.claim` file), and lookups use the old catalog meanwhile.
- To force it: `js --refresh-model-catalog`, or `/model refresh` in the REPL.

**`model_metadata.lookup_limits(model_id, provider_id)`** tries in order:
1. **Exact `<provider>:<model>` catalog ids**, for the route's SDK id, then its js id. Explicit catalog providers keep their own limits.
2. **`model_matching.match_routed`:**
   - The names are normalized (`name_key`: prefix dropped, lower case, `_` and `.` → `-`, `:latest` → `-latest`). `spellings` gives the names to look for, in order: the name itself; ollama's `family:size` with a dash; without a trailing effort suffix (`-high`, `-xhigh`...); then the same without each thing a route puts behind the name (`:cloud`, `[1m]`, `@date`). So `deepseek-v4-pro:cloud` is `deepseek-v4-pro`, but `gpt-5-mini` never matches `gpt-5`.
   - An effort suffix stays when other rows go on from the whole name: with only `qwen3-max-preview` listed, `qwen3-max` takes that row's limits, not `qwen3`'s, and has no price.
   - When the **maker's** row (`issuer_rank`: claude→anthropic, gpt/o3/o4→openai, qwen→alibaba, glm→zhipuai/zai, kimi→moonshotai, ...) exists with a window, it answers alone.
   - Otherwise the rows vote on the window. The top issuer present votes alone; the most common window wins, and a tie goes to the **smaller** one.
   - A `-latest` request also draws the newest-released row of the family, with no extra variant words (`mini`, `flash`, `coder`...).
3. **`None`.** "No definition".

Image input (`accepts_image_input`) and prices (`price_rows`) look a name up by the same `spellings`.

Check a model yourself (verified output, fresh home):

```sh
uv run python -c "from js import model_metadata as m; print(m.lookup_limits('deepseek-v4-pro:cloud','ollama'))"
# ModelLimits(provider_id='deepseek', model_id='deepseek-v4-pro', context_window=1000000, max_output_tokens=384000, max_input_tokens=None)
uv run python -c "from js import model_metadata as m; print(m.lookup_limits('totally-made-up-7b'))"
# None
```

The row's `provider_id` and `model_id` say what matched. There is no CLI listing that marks each `js --list-models` entry as
matched or unmatched. Loop over `js --list-models --json` with `lookup_limits`:

```sh
js --list-models --json | uv run python -c "
import json, sys
from js import model_metadata as m
for q in json.load(sys.stdin)['models']:
    lim = m.lookup_limits(q)
    print(f\"{q:50} {'NO DEFINITION' if lim is None else f'{lim.context_window} ctx / {lim.max_output_tokens} out via {lim.provider_id}:{lim.model_id}'}\")"
```

### No definition: what js does

| Need | Fallback |
| --- | --- |
| Context window | local probe → login cache → `CONTEXT_SIZE_UNKNOWN` 1000000 (set `CONTEXT_SIZE`) |
| Output cap | none sent (non-Anthropic), or `ANTHROPIC_OUTPUT_TOKENS_MAX` 131072 (Anthropic) |
| Vision | name hints (below) |
| Price | `model_prices` returns None: the call has no catalog price |
| Effort | the word as typed (the family tables in `reasoning.py` match by substring, not catalog) |

The model still runs. js never refuses a model for lacking a definition, and
there is no client-side allow-list.

## 6. Vision (`config.vision_enabled_for_model`)

The first of these that answers:

1. **`VISION`** (setting, saved login parameter, or env `JS_VISION`): on or off.
2. **A refusal this run.** A model whose endpoint refused images (`mark_text_only`, after an image-rejection error) gets none for the rest of the run.
3. **The route's own server**, when it is one of the user's: what it reports of the model (`model_metadata.served_model`).
4. **models.dev input modalities** for the matched row (`accepts_image_input`, keyed by model, not provider), then for each other name that server gives the model.
5. **Name hints** (`_VISION_NAME_HINTS`):
   - It counts as vision if the name contains `-vl`, `vision`, `llava`, `pixtral`, `internvl`, `minicpm-v`, `gemma3`/`gemma-4`, `qwen3-vl`, `glm-4.5v`, `claude`, `gemini`, `gpt-`, `grok-` or `muse-`;
   - unless it also contains one of the anti hints: `coder`, `codex`, `-code`, `embed`, `rerank`, `guard`, `tts`, `whisper`, `-image`, `gpt-oss`, `realtime`, `transcribe`, `composer`, `imagine`.

With vision off, images are not sent. The banner shows `vision=off`.

## 7. Prompt caching

**Anthropic wire, `ANTHROPIC_PROMPT_CACHE on`:**
- On the direct `anthropic` provider, `cache_control: {"type":"ephemeral"}` goes at the top of the body (automatic caching).
- On every other Anthropic-SDK route (CLIProxyAPI, compatible proxies), an explicit breakpoint goes on the last non-thinking block of the last message, covering tools, system and history.

**OpenAI-shaped wires: `prompt_cache_key`.**
- **The key:** `"js-" + sha256(agent_id + session path)`. Session-less runs send none.
- **Sent only when** the endpoint takes it (`accepts_prompt_cache_key`): transport `cliproxyapi`; or base-URL host `api.openai.com` / `api.deepseek.com`; or, with no base URL, provider `openai`, `openai-completions`, `openai-responses` or `deepseek`.
- **Never sent elsewhere,** because validating servers 400 on unknown keys.
- `prompt_cache_retention` is never sent.
- **INFERRED, not verified:** on the Anthropic wire with `ANTHROPIC_PROMPT_CACHE off` and a host that takes the key (e.g. `api.deepseek.com/anthropic`), js would hand the Anthropic SDK a cache key, which the SDK rejects.

**opencode-go:** the `x-opencode-session` header carries the cache key, or a one-off id.

**Cache keepalive** (`cache_keepalive.py`, REPL idle only, Claude routes only):
- **What it does.** It replays the last request with a 1-token output cap at `min(ttl × 0.9, ttl − 10)`, which is 270 s at the defaults.
- **Settings:** `CACHE_KEEPALIVE on`, `COMPACTION_CACHE_TTL 300`, `CACHE_KEEPALIVE_IDLE_MAX 3600`, `CACHE_KEEPALIVE_COMPACTION on`, `CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN 50000`.
- **When it stops:** a refresh that reads less than 50 % from cache, a failure, a route change, a history rewrite, or idle past the maximum. It skips requests carrying `THINKING_BUDGET`.

**Accounting** (`usage.py`):
- `input_tokens` includes cache reads and writes (`context_budget.usage_from_provider`): Anthropic's writes are added back, OpenAI's are read from the raw usage.
- Cost prices reads at `cache_read` and writes at `cache_write` when models.dev gives those rates; a write kept for hours costs 2 (Anthropic, 1 h) or 2.5 (OpenAI, 12 h) times the input.
- A read drop over 5 % and ≥ 2000 tokens prints a cache-break line (`NET_CACHE_BREAK`).

## 8. Parallel tool calls

- **On the wire.** Neither js nor the `ai` SDK sends `parallel_tool_calls` or `disable_parallel_tool_use`; the provider's default applies. To force it: `set EXTRA_PARAMS {"parallel_tool_calls": false}`.
- **What js controls** is execution:
  - `PARALLEL_TOOLS_MAX 8`: how many calls from one reply run at once.
  - Every distinct call of a reply runs; exact duplicates in one reply run once.
  - `PARALLEL_RESULTS_MAX 200000`: what it clips is spilled to a file the model is pointed to.
- **Why a model makes fewer calls per reply** under js than under another harness: the difference lies in the request (prompt and tool descriptions, provider default), not in a js limit below 8.

## 9. Headers

`model_client.turn_headers` builds the headers in this order:
1. the login's `provider_headers`;
2. `EXTRA_HEADERS`;
3. `X-JS-Scrub: on`, always.

Later entries win, compared case-insensitively. `X-JS-Scrub` (`paranoid.SCRUB_HEADER`) is the "paranoid wire header": a CLIProxyAPI secret-scrub plugin reads it and swaps secrets for placeholders at the wire. It is sent whatever `PARANOID_MODE` is.

`PARANOID_MODE` (`off` | `on`) controls what the screen shows and what the tools' processes get; with `on`:
- key prompts without echo;
- `/set` shows `<set>` for secrets;
- `--list-logins --json` and `js auth list --json` null keys (a key link still shows as the link);
- shell commands get only `SHELL_ENV_KEEP` and their `env` names, and under `-C` the kernel and terminal sessions only `SHELL_ENV_KEEP` (with `off` they all get js's whole environment).

Framing headers (`content-type`, `content-length`, `transfer-encoding`,
`host`) in a configured set are dropped. The SDK's auth header from the
route's key replaces any configured one.
