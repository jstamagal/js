---
name: js-models-and-providers
description: js model routing and providers: the model string, `-m` `-u` `-r`, `--login` and saved logins, endpoint URLs for llama-server, vLLM or OpenRouter, API keys, reasoning effort, sampling, max tokens, context window, retries and provider errors (401, 404, 429, empty answer), and `js generate` for images, audio and video. Load when a model will not answer, routes to the wrong place, or must be pointed at an endpoint.
paths:
  - js/{providers,routing,model_client,model_matching,model_metadata,model_profiles,logins,login_cli,auth_cli,login_defaults,reasoning,sampling,request_params,retry,provider_errors,served_limits,endpoint_uri,stream_transport,stream_protocols,chat_completions,media}.py
  - js/generate*.py
  - js/toolkit/generate.py
---

# js models, providers and logins

js talks to models through the Vercel AI Python SDK (`ai`); OpenAI chat
completions it speaks itself (`js/chat_completions.py`). A **route** is
five things: model id, js provider id, base URL, API key, headers. Everything
in this skill is about how js builds that route and what it sends on it.

The code is the authority; `docs/models-and-providers.md` is the long page.

Reference files beside this one:

| File | What it holds |
| --- | --- |
| `ROUTING-AND-LOGINS.md` | Model strings, prefix rules, `-u` grammar, logins on disk, the `--login` flow, `--list-*` JSON shapes, every API-key env var, dotenv, adding a provider |
| `REQUESTS.md` | Effort/reasoning per wire, sampling precedence and wire names, output cap, context window, models.dev matching and fallbacks, vision, prompt caching, parallel tool calls, headers |
| `ERRORS.md` | Retry budget, error classes and what js does for each, the "no answer" paths, the full troubleshooting table |
| `GENERATE.md` | `js generate` in brief: operations, `*_MODEL` settings, endpoints, `--enhance` |
| `SOURCE-MAP.md` | Which file holds what |

## The model string, in one screen

```
cpa/claude-opus-5-6          prefix "cpa" + model "claude-opus-5-6"
openrouter/google/gemma-4    prefix "openrouter" + model "google/gemma-4"  (split on the FIRST slash)
meta-llama/Llama-4-70B       unknown first segment: the whole string is the model id
opus, sol, glm-flash         a short name: the newest model of that name your logins list
claude-sonnet-5              bare id: goes to the pinned PROVIDER (or BASE_URL); else an error
```

`providers.parse_model_prefix` splits only when the first segment is a known
provider: a builtin id or alias, a models.dev provider, or a saved login id.

A known prefix **routes only when it is authorized** (`routing.resolve`):

1. a saved login exists for it (`js --login <id>`). This beats a pinned `PROVIDER`;
2. or it equals the pinned `PROVIDER` / `JS_PROVIDER`;
3. or an `API_KEY` is set with no `PROVIDER` or `BASE_URL`: that general key goes to the provider the id names;
4. or no `PROVIDER` is pinned, it is `openrouter` and `OPENROUTER_API_KEY` is set (the only provider with `env_key_routes_prefix`).

An unauthorized known prefix gives a login error when no provider is pinned. Otherwise the pinned gateway receives the whole model ID, including the prefix.
A provider's own API key in the environment alone does **not** make `anthropic/...` or
`deepseek/...` route. Log in, or pin the provider.

## Short names

`opus`, `sonnet`, `haiku`, `fable`, `astra`, `sol`, `terra`, `luna`, `gemini`, `gemini-flash`, `argon`,
`hydrogen`, `carbon`, `grok`, `deepseek`, `glm`, `glm-flash` (`"glm flash"`), `kimi`, `minimax`, `qwen`
(`SHORT_NAMES` in `js/model_roles.py`) work wherever a model's name does, inside `MODEL_ROLES` too.
Write these, not an exact version from memory.

- Each is the newest plain model of its line in the logins' cached lists: the provider in use first,
  then the other logins, a maker's own API last. js goes to a maker's own API (billed by the token)
  only for `anthropic/…` written out, a name typed for this run (`-m`, `/model`, `/set`), a chat that runs
  there already, or when it is the only login. Settings, `JS_MODEL`, an agent.yaml, a role and the task tool
  are not typed.
- At a server that was named (`-u`, `BASE_URL`, `PROVIDER`) the word goes out as typed.
- `"MODEL_ROLES": {"opus": "cpa/claude-opus-5-6"}` pins one.
- With no such model js refuses and names the short name. It never runs on `default` instead.
- Looked up when asked for (chat start, `/model opus`, a changed setting); the chat then stays on that model.
- "Newest" is the newest of the saved list: `js auth login <id> --all-models` fetches that again.

## Roles

js ships no model. Stock `MODEL` is `default`, a **role** (`js/model_roles.py`):
a main model, fallbacks in order and an effort, in `MODEL_ROLES`, which is empty
until the user fills it (`js --login`, Roles). A fresh home says
`model: none is set; run js --login`; with a login, `pick one with /model or -m`.

```json
"MODEL_ROLES": {"tiny": {"model": "cpa/gpt-6-luna", "fallback": ["claude-haiku >= 5.5"], "effort": "low"},
                "default": "cpa/claude-opus-5-6"}
```

- A role's name works wherever a model's does (`-m tiny`, `/model tiny`, `JS_MODEL`, agent.yaml
  `model:`, the task tool) and wins over a model of the same bare name. It brings its effort unless
  `-r`, `JS_EFFORT` or the agent.yaml's own `reasoning:` gives one.
- An entry is `provider/model` or a family from a version up: the newest one the cached lists have.
- The next entry is used when the one before has no login, and when its request fails for good: at
  once for an error no retry cures, else after `RETRY_COUNT_MAX`. One line says so, and the role
  stays there for the rest of the run. A plain `provider/model` has
  no fallback but the `fallback:` of the agent.yaml it runs for.
- js asks for `default`, `tiny` (titles; else `smol`; else no title), `commit`, and `look`, `do`,
  `check`, `custom` (subagents; unset: the parent's model). A list as a role's value is refused.
- `js --verify` names each entry nothing here can run.

## Point js at an endpoint: pick one

```sh
# 1. One-off, nothing saved. -u sets MODEL, PROVIDER, BASE_URL and API_KEY.
js -u http://qwen3.8-27b@gpubox:8080/v1 -p "hi"             # path ends /v1 -> OpenAI chat completions
js -u anthropic+http://claude-sonnet-5:sk-xxxx@localhost:8317 -p "hi"
js -u responses+https://gpt-6:sk-proj-xxxx@api.openai.com/v1 -p "hi"

# 2. Saved login (prefix routing, cached model list, per-server parameters).
js auth login mybox --api openai-completions --base-url http://gpubox:8080/v1 \
  --api-key-env BOX_KEY --all-models --non-interactive   # no screen; js --login alone opens one
js -m mybox/qwen3.8-27b -p "hi"

# 3. Pin a builtin provider through settings or env.
JS_PROVIDER=llama.cpp JS_BASE_URL=http://gpubox:8080/v1 JS_MODEL=qwen3.8-27b js -p "hi"
```

`-u` grammar: `[wire+]scheme://model[:key]@host[:port]/path`. **With no wire
prefix, a path ending in `/v1` is OpenAI chat completions and anything else is
the Anthropic wire.** So `http://m@box:8080` (no `/v1`) is sent as Anthropic
Messages. Text after the last `:` counts as a key only when the secret
detector calls it a secret: `qwen3:27b`, `:free` and `:Q4_K_M` stay in the
model id. With no key, js uses `JS_API_KEY`, then an
`API_KEY` set with no PROVIDER or BASE_URL, then `ENDPOINT_DEFAULT_KEY`
(`sk-dummy-key`): a key set for another server does not go to the URL. `JS_BASE_URL` accepts the same form. Details are in `ROUTING-AND-LOGINS.md`.

## Logins: where and what

- Store: `$JS_HOME/etc/auth/logins.toml` (TOML, one table per id, mode 600,
  key in plain text). Model list cache: `$JS_HOME/var/cache/models-cache.json`.
- `js auth login [NAME] FLAGS` needs no screen or TTY. Use `--provider ID` for a known provider
  or `NAME --api SHAPE` for your own server. Other flags: `--base-url`,
  `--api-key`/`--api-key-env VAR`/`--api-key -`, `--header K=V`, `--all-models`, `--add-model ID`,
  `--remove-model ID`, `--default-model ID`, `--offline`, `--test`, `--non-interactive`,
  `--json`. Exit 0 ok, 1 something asked for failed (the login may still be saved), 2 usage.
  `js auth login --help` is the full manual. `js auth logout <id>`, `js auth list [--json]`.
- `js --login`, `js --logout`, `js --models-edit` are the same commands under short names and take the
  same flags; with no flags `js --login [id]` opens the login screen, which needs a TTY.
- Custom API shapes: `openai-completions`, `openai-responses`, `anthropic-custom`, `cliproxyapi`.
- **There is no OAuth login of any kind.** `xai` takes `XAI_API_KEY`.
- **`js rotate` does not rotate keys.** It archives old chats and logs into
  `var/archive/`. To change a key: `js auth login <id> --api-key-env VAR --offline`.
- The REPL has no login or logout command. Deleting a saved login takes `js auth logout <id>`.

## Listing

```sh
js --list-models                        # text: one provider/model per line (cache first, live fetch if no cache, then cached)
js --list-models mybox --json           # {"models": ["mybox/...", ...]}
js --list-models ^cpa sub               # only lines containing every word, case-insensitive; ^ anchors, * ? glob
js --list-models flash '<1.00'          # and blended price (3 x input + output) / 4 per M tokens under $1; < <= > >=
js --list-models names                  # each short name, the model it means now, the next two; --json too
js --list-providers --json              # [{"id","name","source": login|env|registry|custom}]  (--json required)
js --list-logins --json          # [{provider_id, sdk_provider_id, shape_provider_id, provider_base_url,
                                 #   provider_api_key, api_key_link, provider_headers, defaults, model_defaults,
                                 #   has_api_key, cached_models, default}]
```

`--list-logins --json` and `js auth list --json` print **raw API keys** unless `PARANOID_MODE` is not
`off` (the default is `off`); a login with a key link shows the link instead. Never paste that output into a file or chat.
`js auth list` without `--json` shows a key by its ends.

## Effort (`-r`)

`EFFORT` (default `medium`; `-r`, `JS_EFFORT`/`JS_REASONING`, `/set EFFORT`,
agent.yaml `reasoning:`) is **one free word**. The ladder is
`none < minimal < low < medium < high < xhigh < max`, and `off` means `none`.
js snaps a ladder word to the nearest stop the model serves (ties go lower)
only where it knows the family:

| Family (substring of model id) | Served stops | Applies on |
| --- | --- | --- |
| Claude / fable / mythos | low medium high xhigh max (Claude 4.6: no xhigh) | Anthropic wire, always |
| `mimo` | low medium high | non-Anthropic wires, when a provider is set |
| `kimi` | minimal low medium high | same |
| `glm` | none low medium high xhigh max | same |
| `deepseek` | low medium high xhigh max | same |
| `minimax-m4`, `minimax-m3.1-flash` | low medium high xhigh max | same, and the minimax provider |

Any other model gets the word **as typed**. A 400 for `max` on an unknown
model is the endpoint's answer. Pick a level it serves. `off` on Claude ≥ 5.5
(not haiku), fable or mythos sends effort `low` (`ANTHROPIC_REQUIRED_EFFORT`), because
`disabled` is a 400 there. The run banner shows what was sent (`effort=...`).

## Precedence of per-run values

For `EFFORT`, `OUTPUT_TOKENS_MAX`, `CONTEXT_SIZE`, `VISION`, `THINKING_BUDGET`
and every sampling field (`login_defaults.LAYERS`):

```
agent default (agent.yaml max_tokens) < jsrc < server (login parameters) < model (per-model parameters)
  < role (the effort of a role MODEL or agent.yaml names) < agent (agent.yaml reasoning:/sampling:)
  < asked (the effort of a role -m, JS_MODEL, /model or a task call names) < env (JS_*) < flag (--extra, then -r/--temperature/...) < resume < /set
```

A sampling flag beats an `--extra` naming the same setting, because flags are
appended after the `--extra` entries. Settings in general:
`defaults/settings.json < ~/.js/settings.json < ~/.js/jsrc < .js/settings.json < .js/jsrc < .js/settings.local.json < .js/jsrc.local < presets < env < --extra`.

## Under `--debug` the run banner tells you the route

```
*** run  host=gpubox  model=qwen  key=none  wire=anthropic
         provider=anthropic-custom  base=http://127.0.0.1:9  ctx=1000000
         max_out=64000  effort=xhigh  connect_timeout=15s
         first_byte_timeout=off  vision=off  tools=13
```

- `key=none`: no key, or the `ENDPOINT_DEFAULT_KEY` stand-in (`runtime.py`); `key=set` means a real key goes out.
- `wire=anthropic` on something you meant as OpenAI: the `-u` URL lacked `/v1`.
- `ctx=1000000`: no context window was found. That is `CONTEXT_SIZE_UNKNOWN`, so compaction fires far too late. Set `CONTEXT_SIZE`.
- `max_out=provider-default`: no cap is sent (non-Anthropic wire with `OUTPUT_TOKENS_MAX` unset).

## Mistakes agents make

| Wrong | Right |
| --- | --- |
| Expecting `ANTHROPIC_API_KEY` in env to make `anthropic/claude-...` work | `js auth login anthropic --api-key-env ANTHROPIC_API_KEY`, or `JS_PROVIDER=anthropic` with a bare id |
| `-u http://model@box:8080` for llama-server | `-u http://model@box:8080/v1`, or `openai+http://...` |
| `-u http://model:x@box/v1` expecting key `x` | `x` is not a secret, so it stays in the model (`model:x`). Use a real-looking key, or `JS_API_KEY=x` |
| Looking for an OAuth login or token refresh | There is none. Codex-style models come through CLIProxyAPI (`cpa` login, `cliproxyapi` shape) |
| `js rotate` to rotate a key | `js auth login <id> --api-key-env VAR` |
| `js --list-logins` / `--list-providers` without `--json` | Both require `--json` |
| Setting `parallel_tool_calls` somewhere in js | js never sends it. Add `EXTRA_PARAMS {"parallel_tool_calls": false}`. `PARALLEL_TOOLS_MAX` (8) is how many js *runs* at once |
| `MAX_OUTPUT_TOKENS` | The setting is `OUTPUT_TOKENS_MAX` (`--max-out`, env `JS_OUTPUT_TOKENS_MAX` or `JS_MAX_OUTPUT_TOKENS`) |
| Assuming a model with no models.dev row is broken | It runs. Context falls back to the probe/cache/`CONTEXT_SIZE_UNKNOWN`, vision to name hints |
| Editing `~/.js/auth/...` | The code reads only `~/.js/etc/auth/`. A home still in the layout before `etc/` and `var/` gets `HOME_PREVIOUS_LAYOUT` and js does not start in it |

## Quick troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `model: none is set; run js --login` | The role `default` is empty and nothing else names a model | `js --login`, Roles, Enter on DEFAULT; or `-m provider/model` |
| `ROLE: no model to run on: ...` | No entry of the role has a login, or its family is on no list | Add the login, or an entry that is here |
| `Provider 'x' is not logged in` | Known prefix with no login and no pin | `js auth login x --api-key-env VAR`, or pin `PROVIDER x` |
| `Model '...' has no provider and no login` | Bare or unknown-prefix id with no `PROVIDER` and no `BASE_URL` | Prefix a logged-in provider, use `-u`, or set `PROVIDER` |
| 404 on `/v1/messages` from an OpenAI server | `-u` path lacked `/v1` → Anthropic wire | Add `/v1` or `openai+` |
| `The model returned no answer.` (exit 1) | Last assistant text empty: reasoning ate the cap, content filter, an empty `stop`, or the retry limit | Read `ERRORS.md` § No answer; raise `--max-out` or lower `-r` |
| `Retry n/3 in 8.0s: ... RemoteProtocolError` then give-up | Mid-stream drop. Retried from scratch, never resumed | Check the server or proxy; raise `RETRY_COUNT_MAX` |
| 400 naming effort/`reasoning_effort` | Endpoint does not serve that word | `-r` with a level it serves |
| Images silently not sent | `vision=off`: catalog says text-only, or the name gives no hint | `set VISION on` (or `JS_VISION=1`) |
| Compaction never fires, then overflow errors | `ctx=1000000` (unknown window) | `set CONTEXT_SIZE 131072` or `CONTEXT_SIZE_PER_MODEL` |

The full table is in `ERRORS.md`.

## Check things yourself

```sh
js --home "$(mktemp -d)" --list-providers --json      # clean home: registry + models.dev only
uv run python -c "from js import model_metadata as m; print(m.lookup_limits('qwen3.8-27b', None))"
uv run python -c "from js import endpoint_uri as e; print(e.parse('http://qwen3:27b@box:11434/v1'))"
uv run python -c "from js import config; print(config.vision_enabled_for_model('qwen3-vl-32b'))"
```

`lookup_limits` returning `None` means models.dev has no definition. See
`REQUESTS.md` § No definition for what js does then.
