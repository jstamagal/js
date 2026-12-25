# Source map

## Which file holds what

| File | Holds |
| --- | --- |
| `js/providers.py` | `ProviderDef`, the `_BUILTINS` registry and aliases. Also: models.dev providers (`_catalog_providers`), saved logins as providers (`_saved_login_provider_def`), `parse_model_prefix`, `qualified_model_id`, env lookups (`provider_base_url`/`provider_api_key`), and `assert_endpoint_configured` |
| `js/model_roles.py` | `MODEL_ROLES`: the roles js knows, `lookup`, the short names (`SHORT_NAMES`, `short_models`), families (`model_of`), what failed in this run, `run` and `ask` |
| `js/routing.py` | `resolve` (the one route resolver: a list of `Ask`s to a `ModelRoute`; reads role names), `after_failure`, `require`, `Wire` / `resolve_wire` (which wire and protocol), `ProviderNotLoggedInError`, `provider_extra_params` |
| `js/endpoint_uri.py` | the `-u` / `JS_BASE_URL` endpoint-URL grammar: `split`, `parse`, `from_env`, `WIRES`, `shown` (key masking) |
| `js/model_client.py` | the model I/O boundary: `resolve_model` (route → `ai.Model` + protocol), the shared HTTP clients, `stream_model_async` / `_stream_async` (stream, clocks, finish/incomplete reason), `turn_headers`, and `using_model_factory` (the test seam) |
| `js/turn_call.py` | `ModelCaller.call`, one call of a turn: retries, overflow recovery, silent overflow, output-cap escalation, signed-reasoning and image-rejection resends |
| `js/turn_stream.py` | `TurnEvents` (events, usage tally) and `StreamSink` (streamed chunks, kept for cancel) |
| `js/request_params.py` | `build_request_params`: effort per wire, sampling placement, output cap, DeepSeek/CPA/template extras, `prompt_cache_key` gating (`accepts_prompt_cache_key`), opencode session header |
| `js/reasoning.py` | effort ladder, family tables (`_FAMILY_EFFORTS`), `translate_effort`, Anthropic/MiniMax thinking plans, reasoning-replay rules |
| `js/sampling.py` | `SAMPLING_FIELDS`, the typed `Sampling`, `parse_template_kwargs` |
| `js/login_defaults.py` | per-server and per-model inference parameters (`KEYS`), the layer order (`LAYERS`), `login_for`, `resolve`, `for_turn` |
| `js/logins.py` | the `Login` dataclass, the `etc/auth/logins.toml` store (lock, atomic write, quarantine), the model cache, `test_login_with_metadata` |
| `js/auth_cli.py` | `js auth login/logout/models/list`: login from flags with no screen, the default-model pick, `--test`; opens the login screen with no flags |
| `js/login_cli.py` | What the login screen and `js auth` share besides the store: the providers to log in to, a gateway's wire dialects, the test request |
| `js/providers_cli.py` | `js providers`: every provider js knows and where its key comes from |
| `js/models_cli.py` | `js models` and `js models names` |
| `js/listings.py` | the printers of `js models`, and one JSON object as js prints it |
| `js/model_metadata.py` | catalog lookups: `lookup_limits`, `resolve_max_output`, `accepts_image_input`, local context probes, `model_prices`, `--refresh-model-catalog` |
| `js/model_matching.py` | `match_routed`: name normalization, maker-first, window vote, `-latest` family matching |
| `js/model_catalog.py` | the models.dev catalog file: status, staleness, download, `rows`; run as `python -m js.model_catalog`, the detached refresher |
| `js/served_limits.py` | `SERVED_CONTEXT_KEYS`; finding a window in a server payload |
| `js/context_window.py` | `resolve_context_window` order, effective window for compaction |
| `js/config.py` | `vision_enabled_for_model`, the vision name hints, `mark_text_only`, `apply_route`, `Config` |
| `js/retry.py` | `Budget`, `backoff`, `retry_after_seconds`, `StreamLimits`, `retry.call` |
| `js/provider_errors.py` | error classes (`StreamIdleError`, `FirstByteTimeoutError`...), `judge` and its `Verdict`, overflow, signed-reasoning and image-rejection detectors, `friendly_provider_error`, `incomplete_reason_from_metadata` |
| `js/stream_protocols.py` | `AnthropicThinkingProtocol` (thinking, cache breakpoints), `ResponsesProtocol` (checked stream) |
| `js/chat_completions.py` | OpenAI chat completions without the SDK: `ChatProvider` (headers, body, errors, `reasoning_content` / `reasoning_blocks`), the reply's events |
| `js/stream_transport.py` | response ownership over httpx2, first-byte wait, the network channel |
| `js/network_display.py` | how a failure reads: `describe_failure`, `error_text` |
| `js/failures.py` | `decide`: retry, switch or stop by the server's words; `subscription` |
| `js/cache_keepalive.py` | REPL-idle cache refresh for Claude routes |
| `js/usage.py`, `js/usage_display.py` | token and cost accounting, cache reads and writes |
| `js/paranoid.py` | `PARANOID_MODE`, `X-JS-Scrub` header, key masking, tool process environment |
| `js/dotenv.py` | `.env` discovery and parsing |
| `js/model_profiles.py` | agent.yaml `models:` / `TOOL_PROFILES` per-model profiles (tools, prompt, sampling, reasoning); `coerce_reasoning_effort` |
| `js/persona.py` | agent.yaml keys (`model`, `reasoning`, `max_tokens`, `sampling`...), `agent_ask` |
| `js/cli.py` | `SETTING_FLAGS` (flags → `--extra`), login dispatch before argparse, `--list-*` validation |
| `js/command_line.py` | the argparse definition (`MODELS & LOGINS`, `SAMPLING` groups) |
| `js/settings.py` | every setting's spec (env aliases such as `JS_MAX_OUTPUT_TOKENS`, `JS_CONTEXT_WINDOW`, `JS_REASONING`) |
| `js/install.py` | `just install` key prompts (`KEYS`), saved to `etc/auth/.env` (`dotenv.set_value`), default-model check |
| `js/rotate.py`, `js/rotate_cli.py` | `js rotate`: archives chats and logs (not credentials) |
| `js/generate_*.py` | `js generate` (cli, route, request, http, files, space, writer) |
| `defaults/settings.json` | every default, with its help (`/help set NAME`) and its tab and section (`MODEL default`, `EFFORT medium`, retry/timeout/cache values) |

Tests worth knowing:
- `test_provider_routes.py` with `fixtures/provider_routes.json` (`UPDATE_SNAPSHOTS=1` to regenerate)
- `test_custom_login_routing.py`, `test_agent_model_selection.py`, `test_endpoint_uri.py`
- `test_reasoning_wire.py`, `test_thinking_wire.py`, `test_reasoning_replay.py`
- `test_provider_params.py`, `test_cli_sampling_wire.py`, `test_prompt_cache_key_endpoint_gate.py`
- `test_model_metadata.py`, `test_model_matching.py`
- `test_retry.py`, `test_provider_boundary_recovery.py`, `test_failures.py`
- `test_logins*.py`, `test_login_cli.py`
