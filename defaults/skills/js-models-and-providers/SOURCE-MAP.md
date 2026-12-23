# Source map

## Which file holds what

| File | Holds |
| --- | --- |
| `js/providers.py` | `ProviderDef`, the `_BUILTINS` registry and aliases. Also: models.dev providers (`_dynamic_login_providers`), saved logins as providers (`_saved_login_provider_def`), `parse_model_prefix`, `qualified_model_id`, env lookups (`provider_base_url`/`provider_api_key`/`provider_model`), and `assert_endpoint_configured` |
| `js/routing.py` | `resolve_model_route` (the one route resolver), `ModelRoute`, `Wire` / `resolve_wire` (which wire and protocol), `ProviderNotLoggedInError`, `provider_extra_params` |
| `js/endpoint_uri.py` | the `-u` / `JS_BASE_URL` endpoint-URL grammar: `split`, `parse`, `from_env`, `WIRES`, `shown` (key masking) |
| `js/model_client.py` | the model I/O boundary: `resolve_model` (route → `ai.Model` + protocol), the shared HTTP clients, `stream_model_async` / `_stream_async` (stream, clocks, finish/incomplete reason), `turn_headers`, and `using_model_factory` (the test seam) |
| `js/turn_call.py` | `ModelCaller.call`, one call of a turn: retries, overflow recovery, silent overflow, output-cap escalation, signed-reasoning and image-rejection resends |
| `js/turn_stream.py` | `TurnEvents` (events, usage tally) and `StreamSink` (streamed chunks, kept for cancel) |
| `js/request_params.py` | `build_request_params`: effort per wire, sampling placement, output cap, DeepSeek/CPA/template extras, `prompt_cache_key` gating (`accepts_prompt_cache_key`), opencode session header |
| `js/reasoning.py` | effort ladder, family tables (`_FAMILY_EFFORTS`), `translate_effort`, Anthropic/MiniMax thinking plans, reasoning-replay rules |
| `js/sampling.py` | `SAMPLING_FIELDS`, the typed `Sampling`, `parse_template_kwargs` |
| `js/login_defaults.py` | per-server and per-model inference parameters (`KEYS`), the layer order (`LAYERS`), `login_for`, `resolve`, `for_turn` |
| `js/logins.py` | the `Login` dataclass, the `etc/auth/logins.toml` store (lock, atomic write, quarantine), the model cache, `test_login_with_metadata` |
| `js/auth_cli.py` | `js auth login/logout/models/list` and their short names `js --login` / `--logout` / `--models-edit`: login from flags with no screen, API shapes (`SHAPES`), the default-model pick, `--test`; opens the login screen with no flags |
| `js/login_cli.py` | The login screen's interactive steps: menus, key prompts, model keep-list |
| `js/listings.py` | `--list-providers`, `--list-logins`, `--list-models`, `--list-sessions` printers |
| `js/model_metadata.py` | the models.dev catalog mirror and refresh, `lookup_limits`, `resolve_max_output`, `accepts_image_input`, local context probes, `model_prices`, `--refresh-model-catalog` |
| `js/model_matching.py` | `match_routed`: name normalization, maker-first, window vote, `-latest` family matching |
| `js/catalog_refresh.py` | the detached catalog refresher (`python -m js.catalog_refresh`) |
| `js/served_limits.py` | `SERVED_CONTEXT_KEYS`; finding a window in a server payload |
| `js/context_window.py` | `resolve_context_window` order, effective window for compaction |
| `js/config.py` | `vision_enabled_for_model`, the vision name hints, `mark_text_only`, `apply_route`, `Config` |
| `js/retry.py` | `Budget`, `backoff`, `retry_after_seconds`, `StreamLimits`, `retry.call` |
| `js/provider_errors.py` | error classes (`StreamIdleError`, `FirstByteTimeoutError`...), `retryable`, `RETRY_STATUSES`, overflow, signed-reasoning and image-rejection detectors, `friendly_provider_error`, `incomplete_reason_from_metadata` |
| `js/stream_protocols.py` | `AnthropicThinkingProtocol` (thinking, cache breakpoints), `ResponsesProtocol` (checked stream), `ReasoningContentProtocol` (`reasoning_content` / `reasoning_blocks`) |
| `js/stream_transport.py` | response ownership over httpx2, first-byte wait, the NET_DISPLAY network channel, `FailureHold` |
| `js/network_display.py` | outage wording (`NET_OUTAGE_*`) |
| `js/cache_keepalive.py` | REPL-idle cache refresh for Claude routes |
| `js/usage.py`, `js/usage_display.py` | token and cost accounting, cache reads and writes |
| `js/paranoid.py` | `PARANOID_MODE`, `X-JS-Scrub` header, key masking, tool process environment |
| `js/dotenv.py` | `.env` discovery and parsing |
| `js/model_profiles.py` | agent.yaml `models:` / `TOOL_PROFILES` per-model profiles (tools, prompt, sampling, reasoning); `coerce_reasoning_effort` |
| `js/persona.py` | agent.yaml keys (`model`, `reasoning`, `max_tokens`, `sampling`...), `apply_agent_model` |
| `js/cli.py` | `SETTING_FLAGS` (flags → `--extra`), login dispatch before argparse, `--list-*` validation |
| `js/command_line.py` | the argparse definition (`MODELS & LOGINS`, `SAMPLING` groups) |
| `js/settings.py` | every setting's spec (env aliases such as `JS_MAX_OUTPUT_TOKENS`, `JS_CONTEXT_WINDOW`, `JS_REASONING`) |
| `js/install.py` | `just install` key prompts (`KEYS`), saved to `etc/auth/.env` (`dotenv.set_value`), default-model check |
| `js/rotate.py`, `js/rotate_cli.py` | `js rotate`: archives chats and logs (not credentials) |
| `js/generate_*.py` | `js generate` (cli, route, request, http, files, space, writer) |
| `defaults/settings.json` | every default, with its help (`/help set NAME`) and its tab and section (`MODEL cpa/claude-opus-5-5`, `EFFORT medium`, retry/timeout/cache values) |

Tests worth knowing:
- `test_provider_routes.py` with `fixtures/provider_routes.json` (`UPDATE_SNAPSHOTS=1` to regenerate)
- `test_custom_login_routing.py`, `test_agent_model_selection.py`, `test_endpoint_uri.py`
- `test_reasoning_wire.py`, `test_thinking_wire.py`, `test_reasoning_replay.py`
- `test_provider_params.py`, `test_cli_sampling_wire.py`, `test_prompt_cache_key_endpoint_gate.py`
- `test_model_metadata.py`, `test_model_matching.py`
- `test_retry.py`, `test_provider_boundary_recovery.py`, `test_provider_outages.py`
- `test_logins*.py`, `test_login_cli.py`

## Old names, and where the code is now

| Old path | Now |
| --- | --- |
| `js/codex_provider.py`, `js/codex_auth.py`, `js/xai_auth.py`, `js/oauth_loopback.py` | **Removed** in 74d43ddd (2026-11-16, "Remove Codex and xAI OAuth logins"). Gone with them: the `openai-codex`, `openai-codex-device`, `codex` and `xai-oauth` providers, token refresh and its locks, the six `CODEX_*` settings, `tests/test_codex_oauth.py`, `tests/test_xai_oauth.py` and `tests/test_codex_refresh_lock.py`. The Responses wire lives on as `custom_responses` (`stream_protocols.ResponsesProtocol`); plain `xai` uses `XAI_API_KEY` |
| `js/codex_models.py` | Removed in 551ff905 (js-jwc.5) |
| `js/model_caller.py` | Not in this repository's history. The model-call loop is `js/turn_call.py` `ModelCaller` |
| `js/model_activity.py` | Not in this repository's history. First-byte wait and network activity are in `js/stream_transport.py` |
| `js/login.py`, `js/login_helpers.py`, `tests/test_login.py` | Not in this repository's history. Today: `js/login_cli.py` (the interactive flow), `js/logins.py` (the store), `tests/test_login_cli.py`, `tests/test_logins.py` |
| `js/stream_transport.py` retry logic | `js/retry.py` + `js/turn_call.py` (`stream_transport` keeps HTTP ownership and the network channel) |
| `docs/user/providers-*.md` | not present; `docs/models-and-providers.md` is the page |
| `~/.js/auth/logins.toml`, `~/.js/auth/.env`, `~/.config/js/...` | `~/.js/etc/auth/logins.toml`, `~/.js/etc/auth/.env` |

## Where docs/ contradicts the code

All checked against the code at the time of writing. The code is right.

**docs/models-and-providers.md:**

| Line(s) | Doc says | Code |
| --- | --- | --- |
| 116–118 | custom shapes are `openai-completions`, `openai-responses` or `anthropic` | the shapes are `openai-completions`, `openai-responses`, `anthropic-custom`, `cliproxyapi` (`login_cli._API_SHAPES`) |
| 233–235 | `THINKING_BUDGET` makes `thinking` a budget "on any model" | only when an effort is set and is not `off`. With `off` on Claude, `disabled` or the required effort wins (`reasoning.anthropic_thinking`) |
| 238–240 | Anthropic `max_tokens` = the known output limit when unset | a known limit ≥ the context window is discarded as a placeholder (`request_params.py`) |
| 197–201 | effort is snapped "where js recognizes the model by name" | off the Anthropic wire, only when the route has a provider. A provider-less route sends the word as typed |
| 426–448 | `llama` and `opencode` are js "shortcuts"; the table is the builtin list | `llama` and `opencode` come from models.dev at run time. The table omits builtins `xai`/`grok`, `vllm`, `lmstudio`, `koboldcpp`, `text-generation-webui`, `localai`, `tabbyapi`, `tgi`, `sglang`, `llamafile`, `jan`, `xinference`, `openai-completions`, `openai-responses`, `anthropic-custom` |
| 4, 24 | "built-in default model is `cpa/claude-opus-5-5`" | true, but `cpa` is no builtin. A home without a `cpa` login fails: `Model 'cpa/claude-opus-5-5' has no provider and no login` |
| 14 | "platform `jsrc`" | it is the home jsrc (`~/.js/jsrc`) |
| 87 | "`provider.*` config" | settings are flat: `PROVIDER`, `BASE_URL`, `API_KEY` |
| 101–102 | ollama / llama.cpp defaults are used | both are `local=True`: the default URL only seeds the login prompt. llama.cpp's default key is `x` |
| 412–413 | a stale catalog is refreshed after 8 h | only with `MODEL_CATALOG_AUTO_REFRESH on`; also when the `model_release_dates` table is missing |
| 511 | keys nulled "with `PARANOID_MODE on`" | nulled for any value other than `off` |

**docs/generate-media.md** is a design page that the build diverged from:
- **Flags that do not exist:** `--force`, `-q`/`--json` for generate, `--inpaint`/`--outpaint`/`--upscale`, `--extra IMAGE_MODEL=`, `--param` (the real flag is `--param-json`), `--enhance-profile`/`--enhance-only`/`--save-prompt`, `--async`/`--wait`/`--status`/`--cancel`, `--output-dir`, `--compare`/`--storyboard`/`--workflow`.
- **Plans the code does not follow:** it says the `ai` SDK is the transport (generate uses httpx directly); that Imagen is dropped (`imagen-*` is supported through `:predict`); that writers are picked "per exact model and operation" (it is a regex on the model name per kind).

**Outside docs/:** the `justfile` comment near line 70 says `~/.js/.env`. The code uses `~/.js/etc/auth/.env`.

## Observed while writing this (code behaviour, not docs)

- **A failed `-m` prints the wrong Continue line.** A run with `-m anthropic/claude-sonnet-5` that fails with "not logged in" prints `Continue: js --model cpa/claude-opus-5-5 ...`: the default model, not the one requested.
