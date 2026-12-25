# Models And Providers

`js` uses the Vercel AI Python SDK (`ai`) as the provider adapter, and speaks
OpenAI chat completions itself (`js/chat_completions.py`). js ships no
model: `MODEL` is the name of the role `default` (see [Model Roles](#model-roles)),
which is empty until you set it on `js --login`'s Roles tab, and until then a
prompt says `model: none is set; run js --login`. Stock `EFFORT` is `medium`. A
model id follows two patterns: a slash prefix (`provider/model-id`) routes directly to the named provider
when it has a saved login or is the pinned `PROVIDER`; an unprefixed id goes to
`PROVIDER`, or with none set, to `BASE_URL` as an OpenAI-compatible endpoint.

## Provider Routing

Configuration precedence is:

1. `defaults/settings.json`, shipped in the package: the built-in defaults
2. the home's `settings.json`, then its `jsrc`
3. each project `.js/`'s `settings.json`, `jsrc`, `settings.local.json`,
   `jsrc.local`, from the repository root down to the working directory
4. presets
5. env vars
6. `--extra` CLI flags (may be repeated)

Model env vars:

```bash
export JS_MODEL=cpa/claude-opus-5-6
```

Optional explicit provider config in `settings.json`:

```json
{
  "model": {
    "provider": {
      "PROVIDER": "openai",
      "BASE_URL": "http://127.0.0.1:8317/v1",
      "API_KEY": "sk-local"
    }
  }
}
```

When `PROVIDER` is set, the provider is constructed explicitly with the given
base URL and API key. When unset, js routes the model id as follows: a slash prefix
(e.g. `cpa/claude-opus-5-6`) naming a saved login goes directly to that
provider. OpenRouter also routes by prefix when `OPENROUTER_API_KEY` is set.
Other known providers without a login require an explicit provider. An unprefixed
id with a `BASE_URL` goes there as an OpenAI-compatible endpoint, and with
neither it is an error. Direct
providers use their default endpoint and official SDK env vars (`OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`, etc.).

With no `PROVIDER` and no `BASE_URL` set, an `API_KEY` (also `JS_API_KEY` or
`--extra API_KEY=x`) goes along with the model, whichever `-m`, `JS_MODEL`,
agent.yaml, a role or `/model` names, in place of that login's key. With one of
them set, a key goes to the server it was given for and to no other: the
`PROVIDER` or `BASE_URL` set beside it or in the files below it, or, for
`/set API_KEY`, the one the chat is on. Naming another server leaves it behind,
whether a project file, a nearer `.env`, `JS_BASE_URL`, `-u`, `-m`, `/set` or
`/model` does it. A key set with no server goes to a `-u` URL without one and
along to the first `/set BASE_URL` of a chat, as does one typed before it. `/save`
writes a typed key alone: save the server it is for with it.

A saved login's key and headers go to that login's server, whatever the path.
To send them through a proxy, set `PROVIDER` and `BASE_URL` in one place: one
file, the environment, the command line or the chat. `OPENAI_API_KEY` and its
like go to their provider's own address or through such a proxy. Where a key
stays behind, js sends `ENDPOINT_DEFAULT_KEY` instead.

Provider env overrides (always win over the config files):

| Variable | Effect |
| --- | --- |
| `JS_PROVIDER` | Overrides `PROVIDER` |
| `JS_BASE_URL` | Overrides `BASE_URL` |
| `JS_API_KEY` | Overrides `API_KEY` |

### Endpoint URLs: `-u` and `JS_BASE_URL`

`js -u` takes an endpoint with no saved login in one string, and
`JS_BASE_URL` takes the same form:

    [wire+]scheme://model[:key]@host[:port]/path

    js -u http://qwen3:27b@box:11434/v1
    js -u http://qwen3.8-27b:sk-foo-bar@box/v1
    js -u https://nex-agi/nex-n2.5-pro:free:sk-or-xxxx@openrouter.ai/api/v1
    js -u anthropic+https://deepseek-v4-pro:sk-xxxx@api.deepseek.com/anthropic

- Wire: `openai+` (chat-completions), `responses+` or `anthropic+`. An unknown
  prefix is an error. With no prefix, a path ending in `/v1` is OpenAI
  chat-completions and anything else is Anthropic. The prefix is stripped from
  the base URL.
- Model and key: everything between `://` and the last `@`. The text after the
  last colon is the key when `secret-patterns` (`defaults/etc/secret-patterns`, or
  `~/.js/etc/secret-patterns`) calls it a secret or it is 32 hex
  digits, dashed as a UUID or not; otherwise it stays in the model,
  so `:free`, `:27b` and `:Q4_K_M` survive. A key it misses goes in
  `JS_API_KEY`. No key: `JS_API_KEY`, else an `API_KEY` set with no `PROVIDER`
  or `BASE_URL`, else `ENDPOINT_DEFAULT_KEY`. A `JS_API_KEY` in a `.env` counts
  as such an `API_KEY`: where a server is set too, it is for that one.
- No `@`: the model is `JS_MODEL`; with no `JS_MODEL` it is an error.
- A `[` is an error: the wire goes in the scheme and effort goes in `-r`.
- `-u` beats `JS_MODEL`, `JS_API_KEY` and `JS_PROVIDER`. In `JS_BASE_URL`, a
  model or key that differs from `JS_MODEL` / `JS_API_KEY`, or a wire prefix
  that contradicts `JS_PROVIDER`, stops the run (exit 2) naming both. A plain
  `JS_BASE_URL` with no model and no prefix is a base URL, as before.
- An explicit `-m provider/model` for a provider with a login beats an exported
  `JS_BASE_URL`: the run uses that login's URL and key.
- The run line shows `model=`, `key=set` or `key=none`, and `wire=`; never the
  key.

Official env vars (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`)
are used for their own provider and do not need to be copied into `API_KEY` or
`BASE_URL`.

### Login store and REPL model picker

`js --login` with no provider opens a full-screen app with four tabs:
Providers (saved logins; add, update, test, rename, remove, curate models and
their defaults), Keys (the tool API keys in `~/.js/etc/auth/.env`), Roles (a
model and effort per model role; DEFAULT is `MODEL` and `EFFORT`) and
Settings (every `/set` setting, described, saved to `~/.js/settings.json`).
Its `+ Add provider…` row opens a type-to-filter picker of saved,
env-configured and known providers. `js --login <provider>` opens that
provider's form filled in with its established defaults: a key its env var
holds is offered, never taken unasked; Fetch models lists the models (which
validates the credential for most providers), and `t` in the checklist sends
a one-turn test before saving. It needs a terminal; `js auth login` logs in
with flags and no screen.

#### Logging in from the command line: `js auth`

`js auth login` with any flag never opens a screen (`js/auth_cli.py`). It saves
the login the flags describe exactly as the screen does (`logins.save_login`,
then `logins.cache_models` with the per-model limits `test_login_with_metadata`
read from the endpoint), so an agent with no terminal can log in.

```bash
js --login                 # providers, keys, model roles and settings on one screen
js --login deepseek        # the DeepSeek form; offers DEEPSEEK_API_KEY if set
js --login openrouter      # offers OPENROUTER_API_KEY if set
js --login ollama          # local Ollama defaults (http://127.0.0.1:11434/v1, key "ollama")
js --login llama.cpp       # local llama.cpp defaults (http://127.0.0.1:8080/v1)
js --login mimo            # Xiaomi MiMo API endpoint
js --login mimo-token-plan # Xiaomi MiMo Token Plan endpoint (SGP)
js --models-edit deepseek      # curate only DeepSeek's already-cached model list
js --logout deepseek           # remove saved DeepSeek login and cached models
js auth login cpa-openai --api openai-completions --base-url http://box:8099/v1 \
  --api-key-env CPA_KEY --default-model opencode-go/deepseek-v4.1-flash-fast --add-model claude-opus-5-6
js auth login cpa-openai --api openai-completions --base-url http://box:8099/v1 \
  --api-key-env CPA_KEY --all-models --default-model deepseek-v4.1-1214
js auth login cpa-openai --api openai-completions --base-url http://box:8099/v1 \
  --api-key-env CPA_KEY --all-models --non-interactive
js auth login deepseek --api-key-env DEEPSEEK_API_KEY --test   # one 1+1= request proves the key
js auth login cpa-openai --offline --add-model gpt-6.2-sol    # edit a saved login offline
js auth list                                                   # saved logins, keys by their ends
js auth logout cpa-openai                                      # the login and its cached models
```

- `NAME` is the login's id, the provider part of `NAME/model`. A saved login
  keeps its API shape, URL, key and headers unless a flag changes them.
  For a new login, use a provider's id as `NAME` or give it a different name
  with `NAME --provider ID`. With `--provider ID` alone the name is `ID`.
  For your own server use `NAME --api SHAPE`: `openai-completions`,
  `openai-responses`, `anthropic-custom` or `cliproxyapi`.
- The key comes from `--api-key KEY`, `--api-key -` (stdin) or
  `--api-key-env VAR` (the environment and the `.env` files js loads), so it
  can stay out of shell history. An environment key is never taken without
  `--api-key-env`. A keyless local endpoint gets `LOCAL_API_KEY_PLACEHOLDER`.
- With `--api-key` or in the login form, enter `file:PATH:VAR` for the last
  assignment to `VAR` or `file:PATH` for the whole file. js saves only the
  link, reads the key each time it loads logins and never writes to the file.
- Models: `--all-models` caches every model the endpoint lists;
  `--add-model ID` alone caches only the named ones (listed or not);
  `--remove-model ID` drops one; with neither, a new login caches the whole
  list and a saved one keeps its own. `--offline` never contacts the endpoint
  and cannot be combined with `--all-models` or `--test`.
- `--default-model ID` makes it the main model of the role `default` in
  `~/.js/settings.json`: a bare id is `NAME/ID`, an id led by a provider js
  knows is used as written. Without it js sets none, and says so while there is
  none; on a terminal it asks.
- On a terminal, a missing piece is asked for in plain prompts; with
  `--non-interactive`, `--json` or no terminal it is an error naming the flag.
- If listing models or `--test` fails, the login is still saved and the
  command exits 1. Exit 0 is success, 2 a command line that cannot run.
- `--json` prints one object: `ok`, `name`, `provider`, `base_url`, `api_key`
  (masked under PARANOID_MODE), `fetch`, `models` (`cached`, `count`,
  `chosen`), `default_model`, `test`, `warnings`, `exit`.

Successful logins are saved in `~/.js/etc/auth/logins.toml`, and the fetched
model ids are cached in `~/.js/var/cache/models-cache.json`. Multiple providers
can be logged in at the same time. `--models-edit <provider>` opens the
cached model checklist with every current entry kept and allows adding model
ids without logging in, fetching, or making a model call (`r` there
re-fetches when you ask). `--logout <provider>`
removes that provider and its cache.

`+ Custom endpoint…` on that screen, or its row at the top of the provider
picker, lets you save arbitrary provider names backed by an API shape
(`openai-completions`, `openai-responses`, `anthropic-custom` or
`cliproxyapi`) plus a base URL, API key and headers; a saved one's Update form
can change its shape.

Inside the REPL, bare `/model` opens the model picker for the focused chat.
The picker shows only saved provider logins
and the cached models from those logins. Use `js --login` or
`js auth login` to add providers, and use the picker `f` binding to refresh the selected saved
provider's model cache.

For quick one-off REPL changes without saving a provider, set its parts for
this session:

```text
/set PROVIDER ollama
/set BASE_URL http://127.0.0.1:11434/v1
/set API_KEY ollama
/model model/id
/model list 50
```

## Short Names

`opus`, `sonnet`, `haiku`, `fable`, `astra`, `sol`, `terra`, `luna`, `gemini`,
`gemini-flash`, `argon`, `hydrogen`, `carbon`, `grok`, `deepseek`, `glm`,
`glm-flash`, `kimi`, `minimax` and `qwen` each stand for the newest model of
that line. `glm flash` is `glm-flash`. They need no setup beyond a login:

```bash
js -m opus -p "say hi"
js --list-models names            # each name, the model it means now and the next two
js --list-models names --json
```

A short name works wherever a model's name does: `-m`, `/model opus`,
`JS_MODEL`, `MODEL`, `model:` in an agent.yaml, the task tool's `model`, and as
an entry in `MODEL_ROLES`: `"default": "opus"`.

**Which model it takes.** js compares the versions in the names of the plain chat
model, so `gpt-6.2-sol` goes before `gpt-6-sol` and neither
`-fast` nor a dated twin is taken while the plain one is there. `SHORT_NAMES` in
`js/model_roles.py` says what each name covers. The provider your chat runs on
comes first, then your other logins. A maker's own API (api.anthropic.com,
api.openai.com) bills by the token, so js goes there only for a name that says so
(`anthropic/…`), for one you typed for this run (`-m`, `/model`, `/set`), when your
chat runs there already, or when it is the only login you have, also while your
other logins cannot be reached. js reads the saved lists that `js --list-models`
prints, and asks for one it has never read, for 5 seconds at most;
`js auth login NAME --all-models` fetches a list again when a new model is out.
A provider that lists a model called exactly `opus` gets that one.

**At a server you named** (`-u`, `BASE_URL` or `PROVIDER`) a short name is no
short name: with `"BASE_URL": "http://box:8080/v1"` set, `js -m qwen` asks that
server for `qwen`.

**When it is looked up.** When you ask for it: at the start of a chat, with
`/model opus`, or when a setting that names it changes. The chat then stays on that
model, whatever a list gains or your default becomes meanwhile, and so do the
subagents it starts; only when you log out of its provider does js look again. A
family in `MODEL_ROLES` (`gpt-luna >= 6`) works the same.

**To pin one**, give a role its name: `"MODEL_ROLES": {"opus": "cpa/claude-opus-5-6"}`.
A role always wins over a short name, and `glm flash`, `glm-flash` and `GLM Flash`
are one name there too.

**With no such model** js says which name it could not find and stops. It never
runs on your default model instead. With no saved login it says to run
`js auth login`; an API key in the environment alone is no login.

The run line of `--debug` and `/model opus` show both, `opus → cpa/claude-opus-5-6`;
the status bar and the chat's records have the model itself, and a resumed chat
stays on it. A model name js never heard of goes to the provider as you typed it;
when the provider does not know it either, the error lists the short names.

## Model Roles

A role is a name for a main model, the models that take over from it, in order,
and an effort. `MODEL_ROLES` holds them, empty in stock:

```json
"MODEL_ROLES": {
  "default": {"model": "cpa/claude-opus-5-6", "fallback": ["cpa/gpt-6.1-terra"], "effort": "high"},
  "tiny": {"model": "cpa/gpt-6-luna", "fallback": ["cpa/claude-haiku-5-5", "gpt-luna >= 6"], "effort": "low"},
  "look": "gpt-astra >= 6.3"
}
```

`fallback`, as long as you like, and `effort` may be left out; a string alone is
the main model. The roles js asks for:

| Role | Asked for by | With nothing set |
| --- | --- | --- |
| `default` | the main chat, through the stock `MODEL` | a prompt is refused |
| `tiny` | chat titles (`AUTO_TITLE`) | `smol`; with that unset too, no title |
| `commit` | `js --commit` | `smol`, then `default` |
| `look`, `do`, `check`, `custom` | the subagents of those names, and any `subagents/NAME` of yours by its own name | the model and effort of the agent that starts it |

`smol`, `vision`, `fast`, `slow`, `visual-design` and any name of your own are
there for you to name; unset, `visual-design` takes `vision`'s models, and all
but `smol` take `default`'s. One that takes `default`'s leaves out its effort.

**A role's name works wherever a model's does**: `-m`, `/model`, `JS_MODEL`,
`MODEL`, `model:` in an agent.yaml, the task tool's `model`, and the settings that
name a model. It wins over a model of the same bare name. It brings its effort,
unless one is given with it: `-r`, `JS_EFFORT`, or `reasoning:` in the agent.yaml
that names the role. `routing.resolve` is the one place that reads it.

**An entry** is `provider/model`, a short name, or a family with its lowest version. A family is
the model's name without its version and date: `gpt-6.1-terra` is `gpt-terra`,
`claude-haiku-4-5-20251001` is `claude-haiku` 4.5. It stands for the newest one
among the models `js --list-models` prints, read from the cached lists: nothing is
fetched for it. The login your chat runs on comes first, then your other logins.
A role never goes to a maker's own paid API by itself, by the rule under **Which
model it takes** above, not even when you typed the role's name. Of one version
the fewest `/` in the name goes first, `free` routes last, then by name.

**The next entry is used** when the one before has no login here or is on no
login's list, and when its request fails for good: at once for an error a retry
cannot cure (no credit, a bad key, no such model), else after the usual retries.
After a rate limit on a Codex, Antigravity or Claude login the role's entries on
that login are passed over too. A request that is broken itself goes to no other
model.
The turn goes on from where it stood and says so in one line, and the role stays
on that entry for the rest of the run:

```text
*** cpa/claude-opus-5-6: 400 Your credit balance is too low; going on with cpa/gpt-6.1-terra
```

When the last entry fails its error ends the turn, and the next message starts at
the main model again, as does `/model ROLE`. A resumed chat comes back on the
model it last ran on, with its role's other entries behind it. A title goes on
without a line; when none answers, the top bar says so. A plain model has no
fallback of its own.

**An agent's own fallback** is `fallback:` in its agent.yaml, one model or a list:
what the agent goes on with when its model fails, by the rules above.

```yaml
model: cpa/claude-opus-5-6
fallback: cpa/gpt-6.1-terra
```

An entry is what `model:` takes, a role's name too. When `model:` names a role, the
role's entries come first. Without `model:` it is behind whatever model the agent
gets. A model you name for the run (`-m`, `/model`, `JS_MODEL`) goes without it.

`js --login`'s Roles tab edits the roles in `~/.js/settings.json`: Enter sets a
role's main model, `f` opens its fallbacks, `e` its effort. Setting `default`
there takes a plain `MODEL` out of that file. `js --verify` names each entry
nothing here can run.

In code, `routing.resolve` gives the route of a role with `ModelRoute.pick`, the
entry it is on and those it passed over; `model_roles.run(asks, request)` makes a
request that goes on to the next entry; `await model_roles.ask(role, prompt, cfg)`
is one plain text request, charged to the chat: `js/chat_title.py` names untitled
chats with `tiny` so. A turn does it itself (`runtime.run_turn_async`).

`AUTO_TITLE_CHECK` is for chats that change direction: after that many messages
of yours `tiny` gets the title and your last 20 messages with the agent's
answers (no tools, no reasoning, nothing js wrote; one huge paste is cut in the
middle) and says whether the title still fits. It renames the chat when another
subject has clearly taken over; when it is unsure, the next check is told what
it suspected and settles it, so a side trip keeps the title. 0, the stock value,
titles a chat once. A title you set with `/name TEXT` is never replaced;
`/name auto` writes one and hands it back to js.

## Model Override

CLI:

```bash
js -m "model/id" -p "prompt"
```

`-m` / `--model` overrides the effective configured/env model for that run:
layered config and `JS_MODEL`. It takes a short name and a role's name too: `js -m opus`, `js -m tiny`.

Agent manifests may also declare `model:` and `reasoning:` in `agent.yaml`.
Either may be `inherit`, which means the same as leaving the key out: the
run's settings for a main agent, the parent's for a subagent.
A one-shot `js --agent <id> -p` applies both over the config files; only what the
run itself names wins over them: `-m` / `--model`, `--reasoning`, a `JS_*` env
var, or `--extra`. A resumed session stays on the model and effort of its last
stamp. The REPL, `--bench` and `--commit` apply the manifest `model:` unless
the operator has pinned one with `-m` / `--model`, `JS_MODEL`, or a `MODEL` in
the settings files other than `default`, and do not apply `reasoning:`. Subagent-specific
precedence and lock behavior live in [subagents.md](subagents.md).

REPL:

```text
/model                     # open the picker for the focused chat
/model model/id            # set the focused chat's model directly
/model opus                # or by a short name
/model tiny                # or move it to a role, at the role's effort
/window 2 model model/id   # select window 2 and set its model
/window 2 model            # select window 2 and show its model
```

Model selection and the picker's provider, endpoint and key apply to the
chosen chat. The route is used for its first prompt or resumed turn, and a
switch in an existing saved chat is recorded in that chat's history.
`/set MODEL` is still the main/default setting and does not change existing workers.

## Reasoning Effort

Environment:

```bash
export JS_EFFORT=high
```

CLI:
Reasoning is a separate setting. Use `JS_EFFORT=xhigh` or `--reasoning xhigh`;
do **not** suffix the model id as `gpt-5.5:xhigh`.

```bash
js --reasoning off -p "prompt"
js --reasoning max -p "prompt"
```

REPL:

```text
/set EFFORT off
/set EFFORT high
/set EFFORT xhigh   # deepseek-native models
```

`EFFORT` takes any one word and sends it as typed; `/set -EFFORT` restores
the provider default. Where js recognizes the model by name (the family tables
in `js/reasoning.py`, adaptive Claude) a word on the ladder
`off|minimal|low|medium|high|xhigh|max` is snapped to the nearest effort that
model serves (`off` is the ladder's `none`). Any other word, and every word
for a model js does not recognize, goes out verbatim, `off` and `spoon`
included; the endpoint answers for it. The run line shows the effort the
request carries, read back from the built request.

Sending the word as typed is deliberate, not a bug. Custom chat templates
define their own levels, so js never filters an unknown word, and an HTTP 400
from an endpoint that rejects it (`off`, `default`, ...) is the expected result.

DeepSeek's own endpoint gets `max_reasoning_tokens` from
`DEEPSEEK_REASONING_TOKENS_MAX` (default 32000) unless the effort is off. It is
sent through `extra_body`, and the run line shows it under the setting's name.
The `minimax` provider follows MiniMax's own documentation
(<https://platform.minimax.io/docs/api-reference/text-anthropic-api>,
<https://platform.minimax.io/docs/guides/text-generation>): MiniMax-M3.1-Flash
always thinks and gets `thinking: {"type": "adaptive"}` with
`output_config.effort` snapped to `low|medium|high|xhigh|max` (`off` becomes
`low`, since `none` is a 400). MiniMax-M3 gets `thinking: {"type": "adaptive"}`
and the effort word as typed, or `thinking: {"type": "disabled"}` for `off`.
On an OpenAI-compatible endpoint MiniMax-M3.1-Flash takes `reasoning_effort`
with the same snapping.

Every provider on the Anthropic Messages wire (`anthropic`, `anthropic-custom`,
`opencode-go-anthropic`, `minimax`, and any saved login with sdk `anthropic`)
carries the effort as `output_config.effort` (`js/reasoning.py`):

- Every Claude model (any id containing `claude`, `fable` or `mythos`) gets
  `thinking: {"type": "adaptive", "display": "summarized"}` with the effort
  snapped to the stops the model serves (no `xhigh` on 4.6). `off` sends
  `thinking: {"type": "disabled"}`; on the models that always think (Fable,
  Mythos, Claude 5.5 and later except Haiku) it sends `ANTHROPIC_REQUIRED_EFFORT` (`low`)
  instead, and the run line shows `low`.
- Every other model gets the effort word as typed and no `thinking`.
- `THINKING_BUDGET`, when set beside an effort, makes `thinking`
  `{"type": "enabled", "budget_tokens": N}` on any model; on Claude an effort of
  `off` still turns thinking off. js never picks a
  budget itself; Claude 4.7 and later answer a budget with a 400. While a
  budget is in force js sends no `TEMPERATURE` or
  `TOP_K`: Anthropic rejects either alongside budget thinking.
- `max_tokens` is required on this wire: `OUTPUT_TOKENS_MAX` when set, else
  the model's known output limit (server cache, then models.dev) when it is
  below the context window, else `ANTHROPIC_OUTPUT_TOKENS_MAX` (default 131072).

A `thinking` object in `EXTRA_PARAMS` replaces the one js builds.

`CLAUDE_PROXY_INCLUDE_REASONING` (on by default) adds
`include_reasoning: true` to requests on the `cliproxyapi` transport, which
CLIProxyAPI needs to return Claude's thinking. No other endpoint gets it.

A saved session's requests carry `prompt_cache_key` on api.openai.com,
api.deepseek.com, and the `cliproxyapi` transport at any address. CLIProxyAPI
reads it as the conversation's session: toward Codex it is the upstream
`prompt_cache_key` and keeps the conversation on one account, and toward
Claude it seeds `metadata.user_id` and the same account pinning. Every other
endpoint gets no key, since one that validates its inputs rejects the whole
request over it.

`TEMPLATE_KWARGS` (`--template-kwargs k=v,...`) is sent as
`chat_template_kwargs`, for example `enable_thinking=false`, llama.cpp's
per-request thinking switch. A value is read as JSON; one that is not JSON is
a string. An entry that is not `key=value`, or a key given twice, is an error
naming it, and a `-p` run exits 2.

Session replay retains archived reasoning. OpenAI chat-completions transports
(including llama.cpp) replay reasoning on every assistant message, including
final answers, to preserve the generated prompt prefix. Local/custom endpoints
receive `reasoning_content`, which llama.cpp recognizes before applying its chat
template; named vendor endpoints retain their SDK wire format. Models known to
reject replayed reasoning (GLM) still have it stripped at the provider boundary.
Other transports retain the tool-call-only replay policy; some providers require
reasoning on those messages.

Signed reasoning replays whole. An Anthropic thinking block's signature and an
OpenAI Responses reasoning item's encrypted content are stored on the assistant record as
`reasoning_parts`, with the provider and model they came from in
`reasoning_from`. They are sent back, on every later turn and after resume, only
to that same provider and model; after a model switch the record falls back to
its plain `reasoning_content` and the rules above.

A signature is bound to the history before it (Anthropic's preserved-thinking
check), so js drops the signed parts that follow any edit it makes to earlier
history: after the first tool result that clearing blanks, on the tail a
keep-tail compaction keeps (in memory and on resume), and after a user message
whose attached files are left out of the history. Parts before the edit keep
replaying. If the provider still refuses a replayed signature ("Invalid
`signature` in `thinking` block", OpenAI's `invalid_encrypted_content` for an
item another account produced, or its 404 for an item it does not hold), the request is retried once with no signed
reasoning in the history, and the history keeps none from then on, on disk too.
An Anthropic tool continuation requires its original thinking blocks. If the
provider refuses those blocks, or says the latest assistant message's blocks
"cannot be modified", js recasts that assistant turn's visible replies, calls
and completed results as fresh user context and retries once. Earlier turns
keep their signed blocks, except after a refused signature, which can belong to
any of them; completed tools are not dispatched again. The
rewritten context is persisted.
This also recovers an older tool continuation with no stored blocks when
Anthropic reports that it expected `thinking` or `redacted_thinking` first.

Every request is built from the history records, in the turn that received a
reply as in a resumed session. A reply's text, thinking blocks and tool calls
replay in the order the response held them: the record's `reasoning_layout`
keeps text block lengths and part kinds, so adjacent and empty text blocks
retain their positions too, and `part_metadata` the `phase` (commentary or final
answer) of each text of an OpenAI Responses reply. A record whose layout is
missing or no longer matches it replays as plain text and calls.

A request on the Responses API asks for `store: false` and
`reasoning.encrypted_content` (not of GPT-3, GPT-4 and `chat-latest` models,
which do not reason), and sends every earlier item whole, never by its id: an
endpoint that stores nothing, as a ChatGPT login behind a proxy, answers an id
with a 404, and a proxy that masks keys can take a long id for one. A reasoning
item that came without encrypted content or text is left out.

The `ai` SDK (0.9.0) omits Anthropic `redacted_thinking` in its parser and
serializer. js's Anthropic protocol adapter emits an empty reasoning part
carrying the whole opaque block in provider metadata, stores it in
`reasoning_parts`, and serializes it back as `redacted_thinking` in its original
position. This applies to live tool continuations and resumed sessions
(`tests/test_thinking_wire.py`).

### Reasoning display

The reasoning is hidden, whatever `EFFORT` is. **Ctrl-O** on the row of the tool calls
or the answer it led to shows it; `/debug`, or `--debug` at the start, streams it as it
comes, under a heading with the provider's token count when it gives one. Under
`js -p --debug` it goes to stderr. **Alt-O** unfolds or folds every block in the window.

`session.txt` leaves reasoning out, but its original text stays in the append-only
session JSONL, including partial reasoning received before cancellation. What shows
does not change next-turn or resumed provider replay.

## Sampling

Sampling overrides are typed per turn and are never exported back into
`os.environ`. Leave a value unset to let the provider/model default win.

Config/script and REPL:

```text
set TEMPERATURE 0.6
set TOP_P 0.95
set TOP_K 64
set MIN_P 0.05
set REPETITION_PENALTY 1.05
set PRESENCE_PENALTY 1.2
set DRY_MULTIPLIER 0.8
set DRY_SEQUENCE_BREAKERS ["\n", ":"]
```

The sampling settings are `TEMPERATURE TOP_P TOP_K MIN_P TOP_N_SIGMA
XTC_PROBABILITY XTC_THRESHOLD DRY_MULTIPLIER DRY_BASE DRY_ALLOWED_LENGTH
DRY_PENALTY_LAST_N DRY_SEQUENCE_BREAKERS REPETITION_PENALTY PRESENCE_PENALTY`.
Each is also a flag (`--temperature`, `--min-p`, `--dry-sequence-breakers`,
...), an env var (`JS_MIN_P`, ...) and an agent.yaml `sampling:` key in lower
case. A value that is not one the setting takes is an error naming it.

Agent manifests (`agent.yaml`) may set the same keys:

```yaml
sampling:
  temperature: 0.6
  min_p: 0.05
  dry_sequence_breakers: ["\n", ":"]
```

Precedence for a turn is:

1. sampling in the config files (`settings.json`, jsrc)
2. a saved login's server defaults, then its per-model defaults
3. agent manifest `sampling:`
4. `JS_*` sampling env vars
5. flags (`--temperature ...`, `--extra TEMPERATURE=...`), REPL `/set ...`

Every set field is sent, but for those Claude refuses; an unset one never is. The fields a wire's SDK takes
as its own parameters go there, every other one goes in `extra_body` under its
lower-case name, which puts it at the top of the request body all the same:

- OpenAI chat wires: `temperature`, `top_p`, `presence_penalty` as parameters.
- Responses wires (`custom_responses`): `temperature`, `top_p`.
- Anthropic wires: none (the anthropic SDK's stream call takes no sampling
  parameter), so every field rides `extra_body`. While the model thinks,
  `temperature` and `top_k` are left out; Claude 4.7 and later get neither, nor
  `top_p`, thinking or not.

A server that rejects a field answers with its own error.

## Max Output Tokens

Order:

1. `--max-out` or `/set OUTPUT_TOKENS_MAX <tokens>`
2. `JS_OUTPUT_TOKENS_MAX` (or the older `JS_MAX_OUTPUT_TOKENS`)
3. `OUTPUT_TOKENS_MAX` in the config files
4. agent manifest `max_tokens:` in `agent.yaml`
5. unset: no cap is sent, except on the Anthropic wire, which requires one and
   gets the model's known output limit, else `ANTHROPIC_OUTPUT_TOKENS_MAX`

A reply cut off by this cap is sent again once with
`OUTPUT_TOKENS_RETRY_MAX` tokens (default 64000, never above the model's
known limit or the room the window leaves), unless its text is already
printed, then gets up to `OUTPUT_RESUMES_MAX` resume nudges
(default 3). See the runtime loop in `technical-guide.md`.

For custom providers js first tries the active provider mapped to its underlying
models.dev provider id; if that misses, it pattern-matches the model id against
the models.dev catalog so wrappers like `deepseek-v4-pro:cloud` can still pick
up the underlying model limits.

js keeps a local writable mirror of the models.dev catalog in
`~/.js/var/cache/modelsdotdev/`. Lookups use the catalog that is there and never
wait on models.dev. When it is more than 8 hours old (`MODEL_CATALOG_AGE_MAX`)
and `MODEL_CATALOG_AUTO_REFRESH` is on (default), a detached process downloads a new one and says nothing; lookups read it once
it is in place. To refresh it now and see the result:

```bash
js --refresh-model-catalog
```

Inside the REPL:

```text
/model refresh
```

## Built-in Provider Support

`js` uses `ai-python`/models.dev when available and adds local/custom shortcuts
for providers that need a friendlier first-class login name:

| Provider id | Notes |
| --- | --- |
| `deepseek` | DeepSeek direct API (`sdk=deepseek`). `max_reasoning_tokens` from `DEEPSEEK_REASONING_TOKENS_MAX` (default 32000) for reasoning. |
| `llama.cpp` / `llamacpp` | Local llama.cpp OpenAI-compatible shortcut at `http://127.0.0.1:8080/v1`. |
| `opencode-go` | opencode.ai Zen "go" plan over the **OpenAI-compatible** transport (`sdk=openai`, base `https://opencode.ai/zen/go/v1`, key env `OPENCODE_GO_API_KEY`, base env `OPENCODE_GO_BASE_URL`). |
| `opencode-go-anthropic` | Same Zen "go" plan and API key over the **Anthropic-compatible** transport (`sdk=anthropic`, base `https://opencode.ai/zen/go`, base env `OPENCODE_GO_ANTHROPIC_BASE_URL`). |
| `ollama` | Local Ollama shortcut; user-facing first-class provider backed by the OpenAI-compatible SDK shape at `http://127.0.0.1:11434/v1`. Key env `OLLAMA_API_KEY` / `OLLAMA_LOCAL_API_KEY`, base env `OLLAMA_BASE_URL` / `OLLAMA_LOCAL_BASE_URL`, model env `OLLAMA_MODEL` / `OLLAMA_LOCAL_MODEL`. No API key required. |
| `ollama-cloud` | Hosted Ollama route on the `ollama` transport over the OpenAI SDK shape (`sdk=openai`, base `https://ollama.com/v1`). Key env `OLLAMA_CLOUD_API_KEY`, base env `OLLAMA_CLOUD_BASE_URL`, model env `OLLAMA_CLOUD_MODEL`. |
| `minimax` | MiniMax direct API over the **Anthropic-compatible** transport (`sdk=anthropic`, base `https://api.minimax.io/anthropic/v1`). Key env `MINIMAX_API_KEY`, base env `MINIMAX_BASE_URL`, model env `MINIMAX_MODEL`. |
| `mimo` / `xiaomi` | Xiaomi MiMo API endpoint at `https://api.xiaomimimo.com/v1`. |
| `mimo-token-plan` / `mimo-tp` / `xiaomi-token-plan` | Xiaomi MiMo Token Plan endpoint at `https://token-plan-sgp.xiaomimimo.com/v1`. |
| `openai` | Generic OpenAI-compatible endpoint for OpenAI, proxies, and custom compatible servers. |
| `openrouter` | OpenAI-compatible gateway (`sdk=openai`, base `https://openrouter.ai/api/v1`). Key env `OPENROUTER_API_KEY`, base env `OPENROUTER_BASE_URL`, model env `OPENROUTER_MODEL`. |
| `anthropic` | Anthropic direct API. |
| `xai` / `grok` | xAI API (`https://api.x.ai/v1`). Key env `XAI_API_KEY`. |
| `vllm`, `lmstudio`, `koboldcpp`, `text-generation-webui`, `localai`, `tabbyapi`, `tgi`, `sglang`, `llamafile`, `jan`, `xinference` | Local OpenAI-compatible servers, each at its own default port on `127.0.0.1`. |
| `openai-completions`, `openai-responses`, `anthropic-custom` | The shapes of a custom login for a server of your own. |
| `omp` | Oh My Pi gateway over the **OpenAI-compatible** transport (`sdk=openai`, no built-in base URL). Key env `OMP_API_KEY` / `OMP_GATEWAY_API_KEY`, base env `OMP_BASE_URL` / `OMP_GATEWAY_BASE_URL`, model env `OMP_MODEL` / `OMP_GATEWAY_MODEL`. No API key required, but a base URL must be set (see below). |
| `cliproxyapi` | CLIProxyAPI local proxy on its own `cliproxyapi` transport over the OpenAI SDK shape (`sdk=openai`, no built-in base URL, custom login shape). Key env `CLIPROXYAPI_API_KEY` / `CLIPROXY_API_KEY`, base env `CLIPROXYAPI_BASE_URL` / `CLIPROXY_BASE_URL`, model env `CLIPROXYAPI_MODEL` / `CLIPROXY_MODEL`. A base URL must be set (see below). |

Every models.dev provider, such as `opencode` (OpenCode Zen, distinct
from the `opencode-go` plan), works under its own id too.

With `OPENROUTER_API_KEY` set, run `js -m openrouter/google/gemini-4-neon`.
The provider prefix is stripped once, preserving the model ID's slashes and
any variant suffix, such as `:free`. An existing `[openrouter]` login supplies
its saved key, and js uses the built-in OpenRouter transport. Saved endpoint
and header overrides follow the same rules as for other built-in providers.

The `omp` and `cliproxyapi` provider ids are surfaced through the login store:
the listed key/base/model environment variables are read in order, first
non-empty wins. There is no `omp-gateway` provider id — `OMP_GATEWAY_*` is just
the second-priority env-var family for the single `omp` provider.

Because `omp` and `cliproxyapi` ride another vendor's SDK (`sdk=openai`) under
their own provider id, js refuses to route them with no base URL. With
`base_url` unset a request would go to OpenAI's own endpoint
(`api.openai.com`) with `OPENAI_API_KEY`, sending the prompt and key to
the wrong service, so the runtime raises instead and tells you to run
`js --login <provider>` or set the provider's base-url env var.

`openai-responses` custom logins route through the OpenAI Responses API
(`stream_protocols.ResponsesProtocol`); every other `sdk=openai` provider is
pinned to chat-completions.

### opencode-go transport split and filtered model sets

opencode.ai's Zen "go" plan is exposed as two first-class logins that share one
API key (`OPENCODE_GO_API_KEY`) but route over different transports:

- `opencode-go` uses the OpenAI-compatible adapter (`sdk=openai`) at
  `https://opencode.ai/zen/go/v1`.
- `opencode-go-anthropic` uses the Anthropic-compatible adapter
  (`sdk=anthropic`) at `https://opencode.ai/zen/go`.

Every request to either one carries an `x-opencode-session` header: the
session's cache key (`js-` and a hash of the agent and session file), or a one-off id for a request
with no session. opencode routes and caches by that header, and the Anthropic
endpoint answers a request without it with 400 `MissingSessionID`.

Both endpoints advertise their live catalog through the API. js does not apply a
client-side allow-list. The model listing uses saved cached models when available,
and the live endpoint on a cache miss. Use `js --models-edit PROVIDER`, or
`js auth login PROVIDER --all-models`, to update a saved catalog. A word naming a provider brings it into the listing, and every
word must appear in a line, so `^opencode-go/` keeps only opencode-go's models
(a bare `opencode-go` also matches `opencode-go-anthropic/...`):

```bash
js --list-models ^opencode-go/ --json
# {"models": ["opencode-go/model-name", ...]}
js --list-models ^opencode-go/ '<1.00'
# opencode-go's models whose blended price is under $1 per million tokens
```

There is no model gate: a model id is passed straight through to the provider,
which is the one authority on whether it serves it (and 400s with its own message
if it does not).

### JSON bridge commands

Three read-only commands expose the provider/login state as JSON for external
pickers (e.g. the Go picker), all printing a single line to stdout:

- `python -m js --list-providers --json` — every known provider as
  `{"id", "name", "source"}`, where `source` is `login` (saved), `env`
  (configured via env vars), `registry` (known but unconfigured), or `custom`
  (saved login with no built-in def).
- `python -m js --list-logins --json` — only saved logins, with a `has_api_key`
  boolean. A login with a key link shows the link (`file:PATH:VAR`) as its
  key. With `PARANOID_MODE on`, other API keys are nulled and
  provider headers are empty. With it off, other providers'
  credentials remain available for a picker to reconnect.
  `js auth list --json` prints the same logins the same way.
- `python -m js --list-models [WORD...] --json` — `{"models": [...]}`, one
  `provider/model` id per model (the exact `--model` value) of every saved
  login and the active provider, cached models when available, else the live
  list. The words narrow it: each kept line contains every word, ignoring
  case; `^word` anchors a word to the line's start; `*`, `?` and `[...]` glob;
  a word naming a provider brings that provider in; `<1.00`, `<=`, `>`, `>=`
  keep models by blended price, (3 x input + output) / 4 dollars per million
  tokens, and an unpriced model drops out. A search that matches nothing exits
  1. Text and JSON listings use the same selection.

## Tool Name Aliases

`TOOL_ALIASES` (unset by default) renames tools in the provider-facing schemas
for matching models. It is a list of profiles; each has a `match` string or
list of case-insensitive substrings tested against the model id and provider
id, and an `aliases` table from canonical tool names to the names the model
sees. The first matching profile wins (`tool_calls.resolve_alias_profile`):

```text
set TOOL_ALIASES [{"match": "claude", "aliases": {"read": "Read", "write": "Write", "task": "Task"}}]
```

With no profile, every tool keeps its canonical name.

Internally:

- registry names stay canonical lowercase
- dispatch resolves provider-facing names through aliases
- persisted session history stores canonical lowercase tool names

## Vision

`vision_enabled_for_model(model, settings, provider_id=, base_url=)` chooses
whether `read` should send image bytes for image files.

Order:

1. the resolved `VISION` setting: config < `JS_VISION` < `--extra`, followed
   by live `/set VISION on|off` changes. `/set -VISION` restores detection.
2. an endpoint that refused images earlier in the run gets none for the rest of
   it (`config.mark_text_only`)
3. what the route's own server reports (`model_metadata.served_model`), when
   it is the user's: a local server provider, a `-u`/`BASE_URL` endpoint, or a
   loopback, private or bare host name. Its `GET /models` is read once per
   process (shared with the context-window probe): Radiance
   `capabilities.image`, llama.cpp `architecture.input_modalities`, LM Studio
   `capabilities.vision`. When the listing does not say, the server's own
   endpoint, picked by provider or by the listing's `owned_by`: llama.cpp
   `/props` `modalities.vision`, ollama `/api/show` `capabilities`, SGLang
   `/model_info` `has_image_understanding`, LM Studio `/api/v1/models` then
   `/api/v0/models` `type: vlm`. A server that does not answer says nothing
   and is asked again after a minute.
4. models.dev input modalities, keyed on the model rather than the provider:
   for the model id, then for each other name the server gives it (vLLM's,
   SGLang's and Radiance's `root`/`parent`, a model path). A name the catalog
   lacks answers as the model it derives from or the one family it is short
   for (`model_matching.match_family`: `qwen4-35b-unbound` and `qwen4-35b` as
   `qwen4-35b-a3b`; `llama-4`, scout or maverick, gets no answer). A
   reseller's row is outvoted by any row of the same model that takes image.
5. curated model-name hints, minus anti-hints for code/embed/rerank/audio/
   image-generation names

There is no public `ai-python` model-capability registry — when models.dev has
never heard of the id, the harness falls back to the name-based check.

`read` behavior:

- vision disabled: returns a `VISUAL_FILE ... vision disabled` text stub
- vision enabled: returns an internal image marker
- the history record keeps the text and a reference to the bytes, stored once
  by content in the media store (`js/media.py`); every later request, resumed
  or not, sends the same bytes

## Shell And Terminal Tools

The `shell` tool runs commands with the `SHELL_PROGRAM` setting (default
`bash`). `"SHELL_PROGRAM": "zsh"` in `settings.json` makes it zsh.

Current behavior:

- `fs_search` invokes `tools/bin/rg`, which `install.sh` installs, falling
  back to PATH only when that binary is absent.
- `browse` likewise prefers `tools/bin/obscura`.
- Large downloads of `fetch` resolve `aria2c` through the same
  managed-path-then-PATH resolver, but not to `save=` under `-C`. Ordinary API calls
  and rendered browsing do not spawn it.
- `shell` can run `rg`, `fzf`, `bat`, or anything else on PATH when installed.
