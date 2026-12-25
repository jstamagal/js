# Routing, providers and logins

## 1. How a route is resolved

`routing.resolve(asks, env)` is the one function that decides where requests
go. An `Ask` is one thing asked of the route: `source` (who asked), and any of
`model`, `provider_id`, `base_url`, `api_key`, `headers`. `resolve` reads the
asks in order and returns `ModelRoute(model, provider_id, base_url, api_key,
headers, unlogged, sources, pick)`. It keeps nothing: a Config holds the asks its
route came from (`cfg.asks`), the REPL holds those plus the `/set` and `/model`
lines typed since (`ReplState.asked`, `ReplState.typed`), and each turn resolves
them again. So undoing a `/set` is dropping its ask.

A run's asks, in order: what its settings ask (`config.configured_asks`), one
ask for each layer that sets MODEL, PROVIDER, BASE_URL or API_KEY
(`setting_layers.asking`: each settings file, jsrc and preset, each `.env`,
the environment, the command line's `--extra` and `-u`), then agent.yaml's
`model:`, the resumed chat's stamp, `-m`, then `/set` and `/model`. Subagents,
model roles, compaction and `js generate -m` add their own ask.

How one ask moves the route:

1. **A provider** (`PROVIDER`): another provider than the current one leaves the URL, key and headers behind.
2. **A URL** (`BASE_URL`): another URL than the current one leaves the key and headers behind.
3. **A key** (`API_KEY`). While nothing sets a PROVIDER or BASE_URL (`routing.sets_server`) it is the general key: it goes to whichever provider a model id names, in place of that login's key, but for a request beside the chat's own (a role's, a compaction summary's: `Ask.beside`). Once something sets one, a key is for one address and goes to no other: a settings layer's for the PROVIDER or BASE_URL set there or below, else for the server its model leads to, and a typed one for the server in use. The first BASE_URL typed takes along the general key and a key typed before it. Back at an address, its key counts again; a typed one is forgotten when the chat leaves (`repl_state.ask_route`).
4. **A model id.** `providers.parse_model_prefix` splits on the first `/`.
   - The first segment must match `[A-Za-z0-9_.-]+`, else `ValueError: Invalid provider name`.
   - It splits only if the segment names a provider js knows, and the rest is non-empty: builtins (`_BUILTINS` in `providers.py`, aliases, any case), then models.dev providers the `ai` SDK supports (`_catalog_providers`), then a saved login.
   - The prefix of the provider in use is dropped.
   - Another prefix moves the route there when it has a saved login, when there is a general key or one asked for it, or when no PROVIDER is set and its own env key may route it (`env_key_routes_prefix`: only `openrouter`).
   - Otherwise, under a PROVIDER, the **whole** string goes there as the model id (`anthropic/claude-x` on a gateway like `omp`). `/model` and `/set MODEL` also send it whole to a bare BASE_URL (`Ask.here`). A model role, agent.yaml in the catalog check and `js generate` never do (`Ask.strict`).
   - A role's name (`model_roles.is_role`) goes through the role's entries, each read as a model id, and stops at the first that leads somewhere and has not failed in this run. `ModelRoute.pick` says which, and what it passed over.
   - A short name (`model_roles.short_name`: `opus`, `glm flash`) that is no role takes the newest model of that name among the logins' lists (`model_roles.short_models`). Only saved logins count, and the provider in use. With PROVIDER, BASE_URL or `-u` set (`routing._server_named`) it goes to that server as typed. `resolve(..., fetch=True)` asks for a list never read, 5 s at most; without `fetch` the route has `unread`. The ask keeps what it found (`Ask.found`), a family's model too, so a chat stays on it until the name is asked for again, its login is gone, or another PROVIDER or BASE_URL is set; where the default model leads does not count. `ModelRoute.short` keeps the name. With no such model the route is refused; it never falls back on `default`.
   - Otherwise the route is `unlogged`, and `routing.require` raises `ProviderNotLoggedInError`.
   - A model from a `-u` URL or a chat's stamp is the endpoint's own id and is never split (`Ask.whole`).

A layer that empties a setting (`null`, `""`) takes what the layers below asked
of it back out, and with a provider its URL and key, with a URL its key
(`routing.without`).

Last, what nobody asked for is filled in (`routing._filled`):

- the URL: the saved login's, else the provider's (`provider_base_url`: first set `base_url_env`, else `default_base_url`);
- the saved login's key and headers, at the login's own server and at a BASE_URL set together with its PROVIDER, in one layer or in the chat (`_Point.through`);
- the provider's first set `api_key_env`, at such a BASE_URL and at the URL its `base_url_env` or `default_base_url` gives;
- `ENDPOINT_DEFAULT_KEY` where a key stayed behind, and at a `-u` URL that finds none. A BASE_URL with no key anywhere gets none. With the role `default` empty, the `*_MODEL` env var of a pinned PROVIDER names the model.

A request that a server redirects to another origin goes there without the key
and without the login's headers (`stream_transport.stay_home`); the same host's
https in place of its http keeps them. A base URL's `?query` stays at the end of
every request's URL (`providers.sdk_provider`).

Then `model_client.resolve_model` builds the SDK model:

- No provider **and** no base URL → `ProviderNotLoggedInError` (`Model '...' has no provider and no login...`). js refuses to ride the SDK's own env keys (`AI_GATEWAY_API_KEY`, `OPENAI_API_KEY`).
- No provider but a base URL → an anonymous OpenAI-compatible chat-completions endpoint, key `""` when none.
- `providers.assert_endpoint_configured` refuses a borrowed-SDK provider with no base URL (`omp`, `cliproxyapi`, `openai-completions`, `anthropic-custom`, every saved custom login). Otherwise the SDK would send your prompt and `OPENAI_API_KEY` to api.openai.com.

### The wire (`routing.resolve_wire`)

| Wire | When | Spoken by |
| --- | --- | --- |
| Anthropic Messages | sdk `anthropic` (anthropic, anthropic-custom, minimax, opencode-go-anthropic, logins with shape `anthropic-custom`) | `stream_protocols.AnthropicThinkingProtocol(explicit_prompt_cache = provider != "anthropic")` |
| OpenAI Responses | sdk `openai` + transport `custom_responses` (`openai-responses`, `responses+` URLs) | `stream_protocols.ResponsesProtocol` |
| OpenAI chat completions + `reasoning_content` | sdk `openai` and the endpoint is operator-run (`local` or not `established`), transport `custom_openai`, or a non-default base URL | `chat_completions.ChatProvider(reasoning_content=True)` (`reasoning_blocks=True` only on transport `cliproxyapi`) |
| OpenAI chat completions, plain | other sdk `openai` routes (openai direct, xai, openrouter, mimo...) | `chat_completions.ChatProvider` |
| SDK's own | `deepseek` and models.dev providers with their own SDK | the SDK default |

Every sdk `openai` route but the explicit Responses transport is chat
completions, because llama.cpp, ollama, mimo and opencode-go 404 on
`/responses`. js sends those itself over httpx2, with the headers the openai
SDK sends.

`tests/test_provider_routes.py` with `tests/fixtures/provider_routes.json`
pins every builtin's wire. Regenerate it after a registry change with
`UPDATE_SNAPSHOTS=1 uv run --extra test pytest -q tests/test_provider_routes.py`.

## 2. Endpoint URLs: `-u` and `JS_BASE_URL` (`js/endpoint_uri.py`)

```
[wire+]scheme://model[:key]@host[:port]/path
wire:   openai+  (-> provider openai-completions)
        responses+ (-> openai-responses)
        anthropic+ (-> anthropic-custom)
none:   path ends in /v1 -> openai-completions, else -> anthropic-custom
```

Verified with `endpoint_uri.split`:

| Input | model | key | base | provider |
| --- | --- | --- | --- | --- |
| `http://qwen27b@foo:8080/v1` | qwen27b | — | http://foo:8080/v1 | openai-completions |
| `http://qwen27b@foo:8080` | qwen27b | — | http://foo:8080 | **anthropic-custom** |
| `http://qwen27b:sk-no-key@foo/v1` | qwen27b | sk-no-key | http://foo/v1 | openai-completions |
| `http://qwen3:27b@box:11434/v1` | qwen3:27b | — | http://box:11434/v1 | openai-completions |
| `http://m:Q4_K_M@h/v1` | m:Q4_K_M | — | http://h/v1 | openai-completions |
| `http://m:x@h/v1` | **m:x** | — | http://h/v1 | openai-completions |
| `anthropic+http://claude-sonnet-5:sk-foo-bar-baz@localhost:8317` | claude-sonnet-5 | sk-foo-bar-baz | http://localhost:8317 | anthropic-custom |

Rules:

- **Model and key** are everything between `://` and the last `@`. The text after the last `:` is the key only when `secret_patterns.is_secret` says so: a known key prefix (from `defaults/etc/secret-patterns`, or `~/.js/etc/secret-patterns`), or high entropy. 32 hex digits, dashed as a UUID or not, are a key too.
- **Defaults.** No key: one given on the same layer (`--extra API_KEY=…` beside `-u`, `JS_API_KEY` beside `JS_BASE_URL`), for `-u` the `JS_API_KEY` of the shell (`endpoint_uri.typed`), else an `API_KEY` set with no PROVIDER or BASE_URL (`_Point.loose`), else `ENDPOINT_DEFAULT_KEY` (`sk-dummy-key`). A `JS_API_KEY` in a `.env` is not the shell's: with a server set there or below it stays with that one, also in a js that js started. No `@`: the model comes from `JS_MODEL`, and is an error if that is unset.
- **Errors.** `[` in the scheme or userinfo is refused (no bracket syntax); use the `wire+` prefix. An empty text after `:` (`model:@host`) is an error. Only `http` and `https` schemes are allowed.
- **What it sets.** `-u` becomes `--extra MODEL=… PROVIDER=… BASE_URL=…`, and `API_KEY=…` when there is a key (`endpoint_uri.as_extras`), so it beats jsrc and env.
- **`JS_BASE_URL` in this form** (detected by a `+` in the scheme or an `@`) sets the same. A `JS_MODEL`, `JS_API_KEY` or `JS_PROVIDER` that contradicts the URL is an error naming both. The jsrc `BASE_URL` setting is a plain base URL only.
- **Errors print safely.** `shown()` masks the key as `***`.
- **Continue and Resume lines.** They record the `-u` with its resolved wire (`js -u openai+http://...`), also for a base URL that is no provider's or login's own; any other route is `--model provider/model`.

## 3. Pointing js at a local server

| Server | Easiest | Saved |
| --- | --- | --- |
| llama-server (llama.cpp) | `js -u http://<model>@host:8080/v1` | `js --login llama.cpp`: the base URL prompt is seeded with `http://127.0.0.1:8080/v1` (`local=True`, so it is never routed on unasked); key placeholder `x` |
| ollama | `js -u http://qwen3:27b@host:11434/v1` | `js --login ollama` (default key `ollama`) |
| vLLM / SGLang / LM Studio / TabbyAPI / TGI / ... | `-u ...` | `js --login vllm` etc. (builtins with default local ports) |
| Any OpenAI-compatible server | `-u http://m@host/v1` | `js --login` → `<add custom provider>` → shape `openai-completions` |
| Anthropic-compatible proxy (CLIProxyAPI, DeepSeek `/anthropic`) | `JS_API_KEY=x js -u anthropic+http://m@host:8317` | custom provider, shape `anthropic-custom` |
| CLIProxyAPI on the OpenAI wire | — | custom provider, shape `cliproxyapi` (adds the optional headers prompt, `include_reasoning`, `reasoning_blocks`, `prompt_cache_key`) |

Context window on a local server comes from `model_metadata.probe_local_context_window` (3 s cap, `MODEL_CONTEXT_PROBE on`):

- llama.cpp transport: `GET <root>/props?model=<id>`;
- ollama transport: `POST <root>/api/show`;
- OpenAI-ish transports (`-u`, custom logins, vllm...): `GET <base>/models`, then `GET <base>/models/<id>`, read for any of the `served_limits.SERVED_CONTEXT_KEYS`.

So a llama-server reached through `-u` (an OpenAI-ish transport) gets its
window only if `/v1/models` reports one of those keys. Logging in as the
`llama.cpp` provider uses `/props`. When the banner shows `ctx=1000000`, set
`CONTEXT_SIZE` (or `CONTEXT_SIZE_PER_MODEL {"mybox/qwen": 131072}`).

## 4. Builtin providers (`providers._BUILTINS`)

`transport` column: `oa-compat` is `openai_compatible`. "local" means
`local=True`: the default URL only seeds the login prompt. "op" means
`established=False`: operator-run, keyless allowed, and the `reasoning_content` adapter applies.

| id (aliases) | transport / sdk | default base | key env | base env / model env | notes |
| --- | --- | --- | --- | --- | --- |
| `deepseek` | deepseek / deepseek | https://api.deepseek.com | DEEPSEEK_API_KEY | DEEPSEEK_BASE_URL / DEEPSEEK_MODEL | |
| `ollama` (ollama-local) | ollama / openai | http://127.0.0.1:11434/v1 | OLLAMA_API_KEY, OLLAMA_LOCAL_API_KEY | OLLAMA_BASE_URL, OLLAMA_LOCAL_BASE_URL / OLLAMA_MODEL, OLLAMA_LOCAL_MODEL | local, key `ollama`, no key required |
| `ollama-cloud` | ollama / openai | https://ollama.com/v1 | OLLAMA_CLOUD_API_KEY | OLLAMA_CLOUD_BASE_URL / OLLAMA_CLOUD_MODEL | |
| `llama.cpp` (llamacpp, llama-cpp) | llama.cpp / openai | http://127.0.0.1:8080/v1 | LLAMACPP_API_KEY, LLAMA_CPP_API_KEY | LLAMACPP_BASE_URL, LLAMA_CPP_BASE_URL / LLAMACPP_MODEL, LLAMA_CPP_MODEL | local, key `x` |
| `vllm` (vllm-openai) | oa-compat | :8000/v1 | VLLM_API_KEY | VLLM_BASE_URL / VLLM_MODEL | op |
| `lmstudio` (lm-studio) | oa-compat | :1234/v1 | LMSTUDIO_API_KEY, LM_STUDIO_API_KEY | LMSTUDIO_* / LM_STUDIO_* | op |
| `koboldcpp` (kobold-cpp) | oa-compat | :5001/v1 | KOBOLDCPP_API_KEY, KOBOLD_API_KEY | KOBOLDCPP_*, KOBOLD_* | op |
| `text-generation-webui` (oobabooga, textgen-webui, text-generation-ui) | oa-compat | :5000/v1 | TEXT_GENERATION_WEBUI_API_KEY, OOBABOOGA_API_KEY | same pattern | op |
| `localai` (local-ai) | oa-compat | :8080/v1 | LOCALAI_API_KEY, LOCAL_AI_API_KEY | same pattern | op |
| `tabbyapi` (tabby-api) | oa-compat | :5000/v1 | TABBYAPI_API_KEY, TABBY_API_KEY | same pattern | op |
| `tgi` (text-generation-inference) | oa-compat | :8080/v1 | TGI_API_KEY, TEXT_GENERATION_INFERENCE_API_KEY | same pattern | op |
| `sglang` (sgl) | oa-compat | :30000/v1 | SGLANG_API_KEY | SGLANG_BASE_URL / SGLANG_MODEL | op |
| `llamafile` | oa-compat | :8080/v1 | LLAMAFILE_API_KEY | LLAMAFILE_* | op |
| `jan` | oa-compat | :1337/v1 | JAN_API_KEY | JAN_* | op |
| `xinference` (xinference-local) | oa-compat | :9997/v1 | XINFERENCE_API_KEY | XINFERENCE_* | op |
| `openrouter` | oa-compat | https://openrouter.ai/api/v1 | OPENROUTER_API_KEY | OPENROUTER_BASE_URL / OPENROUTER_MODEL | **env key alone routes the prefix** |
| `opencode-go` | oa-compat | https://opencode.ai/zen/go/v1 | OPENCODE_GO_API_KEY | OPENCODE_GO_BASE_URL / OPENCODE_GO_MODEL | `/models` doesn't validate auth; `x-opencode-session` header |
| `opencode-go-anthropic` | anthropic | https://opencode.ai/zen/go | OPENCODE_GO_API_KEY | OPENCODE_GO_ANTHROPIC_BASE_URL / _MODEL | |
| `mimo` (xiaomi, xiaomi-api) | oa-compat | https://api.xiaomimimo.com/v1 | XIAOMI_API_KEY, MIMO_API_KEY | XIAOMI_API_BASE_URL, MIMO_API_BASE_URL / XIAOMI_API_MODEL, MIMO_API_MODEL | |
| `mimo-token-plan` (mimo-tp, xiaomi-token-plan) | oa-compat | https://token-plan-sgp.xiaomimimo.com/v1 | XIAOMI_TP_KEY, MIMO_TP_KEY | XIAOMI_TP_* , MIMO_TP_* | |
| `minimax` | anthropic | https://api.minimax.io/anthropic/v1 | MINIMAX_API_KEY | MINIMAX_BASE_URL / MINIMAX_MODEL | `minimax_thinking` rules |
| `xai` (grok) | openai | https://api.x.ai/v1 | XAI_API_KEY | XAI_BASE_URL / XAI_MODEL | API key only; OAuth is gone |
| `openai` | openai | (SDK default api.openai.com) | OPENAI_API_KEY | OPENAI_BASE_URL, OPENAI_API_BASE / OPENAI_MODEL | |
| `openai-completions` | custom_openai | — | OPENAI_API_KEY | OPENAI_BASE_URL / OPENAI_MODEL | custom shape; base URL required |
| `openai-responses` | custom_responses | — | OPENAI_API_KEY | OPENAI_BASE_URL / OPENAI_MODEL | custom shape; base URL required |
| `anthropic` | anthropic | (SDK default) | ANTHROPIC_API_KEY | ANTHROPIC_BASE_URL / ANTHROPIC_MODEL | automatic prompt caching |
| `anthropic-custom` | custom_anthropic | — | ANTHROPIC_API_KEY | ANTHROPIC_BASE_URL / ANTHROPIC_MODEL | custom shape; base URL required |
| `omp` | oa-compat | — | OMP_API_KEY, OMP_GATEWAY_API_KEY | OMP_BASE_URL, OMP_GATEWAY_BASE_URL / OMP_MODEL, OMP_GATEWAY_MODEL | base URL required |
| `cliproxyapi` | cliproxyapi / openai | — | CLIPROXYAPI_API_KEY, CLIPROXY_API_KEY | CLIPROXYAPI_BASE_URL, CLIPROXY_BASE_URL / CLIPROXYAPI_MODEL, CLIPROXY_MODEL | local; base URL required |

models.dev adds a few hundred more ids at run time (`llama`, `opencode`,
`google`, `groq`, `mistral`...). Each is taken from the catalog when the `ai`
SDK has a client for its id or npm package (`providers._SDK_HANDLES`), and uses
the catalog's env names. `js --list-providers --json` shows them all.

### Every env var js reads for model access

- **Provider keys:** the `key env` column above, plus the env names of models.dev providers.
- **Run-wide:** `JS_MODEL`, `JS_PROVIDER`, `JS_BASE_URL` (plain, or the `-u` form), `JS_API_KEY`, `JS_EFFORT`/`JS_REASONING`, `JS_OUTPUT_TOKENS_MAX`/`JS_MAX_OUTPUT_TOKENS`, `JS_CONTEXT_SIZE`/`JS_CONTEXT_WINDOW`, `JS_VISION`, `JS_THINKING_BUDGET`, `JS_TEMPERATURE` and the other `JS_<SAMPLING_FIELD>`. Every setting `NAME` is env `JS_NAME`; `settings.env_names_for` lists the extra alias, if any.
- **Media (`js generate`):** `ELEVENLABS_API_KEY`, `HF_TOKEN`, `JS_IMAGE_MODEL`, `JS_VIDEO_MODEL`, `JS_TTS_MODEL`, `JS_STT_MODEL`, `JS_MUSIC_MODEL`, `JS_SFX_MODEL`.
- **Tool keys** (`install.KEYS`, which `just install` asks for when unset): `TYPESAFE_API_KEY` (jev), `SERPER_API_KEY`, `CONTEXT7_API_KEY`.

Which builtin keys are set, right now:

```sh
uv run python - <<'EOF'
import os
from js import providers
for p in providers.login_providers():
    hit = next((k for k in p.api_key_env if os.environ.get(k)), None)
    print(f"{p.id:28} {'SET ' + hit if hit else 'unset':34} {' '.join(p.api_key_env)}")
EOF
```

A set key is used only once the provider is routed (by login, pin, or for
`openrouter` the key itself). `js auth login` takes an env key only when
`--api-key-env NAME` names it; when a key it needs is missing it names the
variable that is set.

## 5. Logins (`js/logins.py`, `js/auth_cli.py`, `js/login_cli.py`, `js/login_defaults.py`)

### On disk

- **Logins.** `$JS_HOME/etc/auth/logins.toml` (`paths.auth_dir()` / `login_store_dir()`). One TOML table per id. Written atomically (mkstemp, chmod 600, `os.replace`) under an `flock` on the directory, with a 30 s timeout (`LoginStoreBusyError`).
- **Damaged store.** A store that is not valid TOML reads as empty, and writes are refused (`LoginsCorruptError`) so it is never overwritten. A table with bad value types is quarantined and written back untouched.
- **Model cache.** `$JS_HOME/var/cache/models-cache.json`: `{"<id>": ["m1", ...]}` or `{"<id>": {"models": [...], "metadata": {"m1": {"context_window", "max_output_tokens", "max_input_tokens", "training_context_window"}}}}`. Logout and remove delete the cache entry too.
- **Dotenv.** `$JS_HOME/etc/auth/.env` (see § 7).

```toml
[cpa]
provider_id = "cpa"
sdk_provider_id = "anthropic"
shape_provider_id = "anthropic-custom"
provider_base_url = "http://127.0.0.1:8317"
provider_api_key = "..."
# optional: provider_headers = {...}, defaults = {...}, model_defaults = {"<model>" = {...}}
```

`Login` fields: `provider_id`, `sdk_provider_id`, `shape_provider_id`
(`openai-completions` | `openai-responses` | `anthropic-custom` | `cliproxyapi`),
`provider_base_url`, `provider_api_key`, `provider_headers`, `defaults`,
`model_defaults`. A saved custom login becomes a `ProviderDef` with sdk
`sdk_provider_id or "openai"`. Its transport comes from the shape
(`custom_openai`, `custom_responses`, `custom_anthropic`, `cliproxyapi`). It
has `established=False` and `requires_api_key=False`.

A login that is another key to a known provider is that provider under the
login's name (`go01`, `go02` for two opencode-go keys). It counts as one when
its `shape_provider_id` names the provider, or, with no shape, when its base
URL is exactly one provider's own endpoint (builtins first). It gets the
provider's whole `ProviderDef` with `kind` set to the provider's id, its own
URL and key, and none of the provider's environment variables, so two keys
never borrow each other's. It keeps `established=False`.
`ProviderDef.kind_id` (`kind or id`) is what provider-specific behavior keys
on: the deepseek, minimax and anthropic wire flags, catalog model limits, and
the opencode-go headers. opencode-go also counts by host: any request to
`opencode.ai` under `/zen/go` or `/inference/go` carries `x-opencode-session`
(the session's cache key) and `User-Agent: js/<version>`.

### Commands

| Command | Effect |
| --- | --- |
| `js --login` / `js login` / `js auth login` | The login screen (providers, keys, roles and their choices in order); needs a TTY |
| `js --login <id>` / `js auth login <id>` | The login screen on that login |
| `js auth login [NAME] FLAGS` / `js --login [NAME] FLAGS` | Log in with no screen and no TTY (`js/auth_cli.py`); see below |
| `js auth logout <id>` / `js --logout <id>` | Delete the login **and** its model cache |
| `js auth models <id>` / `js --models-edit <id>` | The screen on its models; with flags, `js auth login <id>` for a saved login |
| `js auth list [--json]` | Saved logins: shape, base URL, key ends, cached model count, which holds the default model |
| `js --list-models [WORD...]` | Cached list, else live fetch, cached for a saved login. Words filter the lines (all must match, case-insensitive, `^` anchors, `*` `?` glob; a provider name lists it). Text, or `--json` → `{"models": [...]}` |
| `js --list-models names` | Each short name, the model it means now and the next two; `--json` → `{"names": [...]}` |
| `js --refresh-model-catalog` | Download the models.dev catalog now |
| REPL `/set PROVIDER <name>`, `/set BASE_URL <url>`, `/set API_KEY <key>` | This session's endpoint; `PROVIDER` takes a saved login's URL, key and headers, else the provider's own |
| REPL `/model [name]`, `/model list [N]` | Switch model (a logged-in prefix also switches provider, URL, key and headers), bare the picker; live list |
| REPL `/save server` | Write this session's `KEYS` values into the login's `model_defaults[<model>]` |

First on the line, `--login`, `--logout`, `--models-edit` run before argparse
and need no valid agent or config; after js options (`--extra ...`) they run
after setup, so those options apply. Every word after one is `js auth`'s.

### `js auth login` with flags

```bash
js auth login cpa-openai --api openai-completions --base-url http://box:8099/v1 \
  --api-key-env CPA_KEY --all-models --default-model deepseek-v4.1-1214 --test --json
```

1. `NAME` (`[A-Za-z0-9_.-]+`) names the login. `--provider ID` selects a known provider and
   defaults `NAME` to `ID`; `--api SHAPE` selects a custom API (openai-completions · openai-responses ·
   anthropic-custom · cliproxyapi). With neither, a saved login keeps its shape; a new login uses the
   provider named by `NAME`. A saved login's URL, key and headers stay unless a flag changes them.
2. Base URL: `--base-url`, else the saved login's, else the provider's own (never for a `local`
   provider, whose default only seeds the prompt). A shape or local provider without one is an error.
3. Key: `--api-key`, `--api-key -` (stdin), `--api-key-env VAR`, else the saved key, else the
   provider's default key. A keyless-allowed provider stores `LOCAL_API_KEY_PLACEHOLDER` (`x`).
   `--api-key` and the login form accept `file:PATH:VAR` (a variable) or `file:PATH` (the whole file).
   js stores the link, reads the key each time it loads logins and never writes to the linked file.
4. `--header K=V` merges into the saved headers; `K=` removes one.
5. Unless `--offline`: `list_models()` and the served limits. **If listing or `--test` fails, the
   login is still saved and the exit is 1.** `--offline` rules out `--all-models` and `--test`.
6. Models cached: `--all-models` every listed one; `--add-model` alone only those; neither: a new
   login caches all, a saved one keeps its list. `--remove-model` drops; unlisted ids are cached
   with a warning.
7. `--default-model ID` sets the main model of the role `default` (bare id → `NAME/ID`; a known
   `provider/` prefix as written). Without it none is set.
8. `--test` sends `1+1=` to the default model if on this login, else to the first cached chat model
   (`auth_cli.is_chat_model`).

On a terminal without `--non-interactive`/`--json`, missing pieces are asked in plain prompts (the
key through `getpass` when `PARANOID_MODE` masks keys); elsewhere they are an error naming the flag,
exit 2.

### Per-server and per-model inference parameters

A login can carry `defaults` (server) and `model_defaults[model]` for
`login_defaults.KEYS`: `CONTEXT_SIZE`, `OUTPUT_TOKENS_MAX`, `VISION`, `EFFORT`,
`THINKING_BUDGET` and every sampling field in upper case. In `js --login`,
open a saved provider and press `p` (Parameters) for the server, or `m`
(Models) then `p` to override them for one model. In the editor, `r` clears
the selected parameter.
In the REPL, `/save server` saves parameters for the current model.

`login_for(provider_id, base_url)` picks the login: the one whose base URL
matches the route, preferring the provider's own, else the provider's own
login when it names no URL. The values apply as the `server` and `model`
layers: above jsrc, below agent.yaml, env and flags.

## 6. Agents and subagents choosing models

- **agent.yaml keys** (`persona._MANIFEST_KEYS`): `model`, `fallback`, `reasoning`, `max_tokens`, `sampling`, `tools`, `models`, `aliases`, `subagents`, `snippets`, `read_only`.
  - `model: cpa/claude-opus-5-6` routes with `prefix_overrides_provider` (unless a provider was pinned explicitly).
  - It applies only when no model was given for this run and the operator pinned none: `-m`, a `JS_*` env var and `--extra` always pin; a jsrc `MODEL` pins for the main agent.
  - `fallback:`, one model or a list, takes over when the agent's model fails for good, as a role's does (`Ask.fallback`): after the entries of the role `model:` names, and without `model:` behind whatever model the agent gets, but not behind one named for the run.
  - `model: inherit` or `reasoning: inherit` is the same as leaving the key out.
  - An unquoted `reasoning: off` (YAML false) is read as `off`.
  - Any word valid for `EFFORT` works, so **yes, an agent can set reasoning**.
- **`models:` profiles** (`model_profiles.py`, also the `TOOL_PROFILES` setting) match the run's model by whole word (`match: [sol, qwen]`). A profile can set `tools`, `prompt`, `sampling` and `reasoning` for that model family. The first match wins.
- **Subagents.** The `task` tool takes `model` and `reasoning` per launch; without them a subagent runs on the role of its name in `MODEL_ROLES` (`look`, `do`, `check`, `custom`), then its agent.yaml, then its parent's model. A child takes its parent's resume-layer effort as agent-level effort, so the child's agent.yaml beats it.

## 7. dotenv (`js/dotenv.py`)

**Files read, nearest wins:**
1. `./.env`, or `DIR/.env` under `-C DIR`;
2. every parent directory **up to `/`** while `DOTENV_WALK_UP on` (the default);
3. `$JS_HOME/etc/auth/.env`, last.

**Precedence.** `os.environ.setdefault`, so the real environment always wins.
Each file is a settings layer of its own under the environment
(`setting_layers.FROM_DOTENV`): where a PROVIDER or BASE_URL is set, a
`JS_API_KEY` in it is for the server that the file, or the settings below it,
name, also when a nearer file or the environment names another. Then it is not
put into the environment, so that no js a program starts elsewhere sends it
there (`setting_layers.hand_on_key`).

**What it accepts.** Any `NAME=value`; there is no allow-list.
- `export ` prefix allowed. Double quotes take JSON escapes; single quotes are literal. An unquoted value ends at ` #`.
- Malformed lines are skipped silently.

**When it loads.** Before commands, before login/logout, and before normal runs (after `-C`, before the jail). `just install` appends keys it asks for to `etc/auth/.env` (mode 600).

## 8. Adding a provider

**No code** (almost always enough): `js --login` → `<add custom provider>`
with the right shape, or a `-u` URL, or `PROVIDER`/`BASE_URL`/`API_KEY` in jsrc.

**A builtin** (a vendor that deserves a first-class id):

1. Add a `ProviderDef(...)` row to `_BUILTINS` in `js/providers.py`:
   - `id` and `display_name`;
   - `transport`: `openai` / `openai_compatible` / `anthropic` / `custom_*` / `ollama` / `llama.cpp` / `cliproxyapi` / an SDK id;
   - `sdk_provider_id` (`openai` or `anthropic` for borrowed shapes), `default_base_url`, `api_key_env`, `base_url_env`, `model_env`, `aliases`;
   - `local=True` for a self-hosted server whose address varies by box;
   - `established=False` for operator-run endpoints;
   - `requires_api_key=False` when keyless; `models_list_validates_auth=False` if `/models` answers without auth;
   - `env_key_routes_prefix=True` only for a gateway whose env key alone should route its prefix.
2. If the vendor needs request quirks, add them in `js/request_params.py` (gate on `wire.provider_name`, never the model name alone; see `Wire.deepseek`). Effort families go in `reasoning._FAMILY_EFFORTS`.
3. Regenerate `tests/fixtures/provider_routes.json` (`UPDATE_SNAPSHOTS=1 ... tests/test_provider_routes.py`) and run `just test-file tests/test_provider_routes.py`, `tests/test_custom_login_routing.py`, `tests/test_provider_params.py`.
4. If it is a models.dev provider the `ai` SDK already supports, nothing is needed: it appears in `--list-providers` on its own.
