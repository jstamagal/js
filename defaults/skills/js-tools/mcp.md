# MCP in js

Code: `js/mcp_config.py` (settings parse, normalization, agent policy), `js/mcp/host.py` (catalog, naming, controls, redaction, events), `js/mcp/client.py` (session, retries, paging), `js/mcp/transports.py` (stdio, streamable HTTP), `js/mcp/protocol.py` (JSON-RPC peer), `js/mcp/types.py`, `js/mcp/redaction.py`. Contracts: `defaults/tool_descriptions/mcp_*.md`.

## Configuration

Three jsrc settings control MCP. There is no `.mcp.json`.

```
set MCP_SERVERS {"files": {"command": "uvx", "args": ["mcp-server-filesystem", "/tmp"], "env": {"TOKEN": "abc"}}, "remote": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer xyz"}}}
set MCP_TIMEOUT 20
set MCP_AGENT_POLICY {"reviewer": {"servers": {"deny": ["remote"]}, "tools": {"allow": ["files__*", "mcp_resource_*"]}}}
```

**`MCP_SERVERS`** is one secret JSON object of the form `{name: entry}`.
- An entry may contain only `enabled`, `command`, `args`, `env`, `url` and `headers`.
- `command` (with `args` and `env`) means stdio. `url` (with `headers`) means streamable HTTP. Give exactly one of `command` and `url`.
- There is no `type`, `cwd` or `tools` field. An unknown field invalidates the setting.
- `enabled: false` drops the server.

**Layering.** The setting follows the normal jsrc chain: home `jsrc` < each project `.js/jsrc` < `.js/jsrc.local` < env `JS_MCP_SERVERS` < `--extra`. A higher layer **replaces the whole object**; servers are not merged across layers.

**`MCP_TIMEOUT`** (default 10 s) bounds initialize and every request. Each tool call carries a progress token, and every progress report from the server restarts the clock. A request that goes that long with neither a response nor a progress report is cancelled; its error names MCP_TIMEOUT and carries the server's last output.

**`MCP_AGENT_POLICY`** holds per-agent-id `servers` and `tools` allow/deny globs.
- Matching is case-sensitive, and deny wins.
- A missing `allow` allows everything not denied. `allow: []` allows nothing.
- Tool rules match the public `server__tool` names *and* the control names.

**A bad value is silently ignored at run time.** Check it with `js --verify`, which prints the error. The field name in that message may be masked as `<set>`.

**Every agent has them; a ban takes them away.** Every agent with a tool list (`agent.yaml` `tools:`, `--tools`, a `models:` profile, a tag) can load every configured server's tools through `tool_discovery`, whether or not the list names MCP. An entry turns them off with `ban`:
- `mcp:ban`: every server and the 7 controls. `ptyd:ban`: the whole of server `ptyd` (its normalized name). `ptyd__term_start:ban`: one tool. `ptyd__*:ban`: a glob.
- The most specific name decides (tool, then server, then `mcp`), then the first matching glob: `[mcp:ban, ptyd:lazy]` is `ptyd` alone, and `"*:ban"` bans MCP too, so `js --tools "*:ban, jev"` is `jev` alone while `js --tools jev` is `jev` plus every server.
- `eager` and `lazy` mean the same for an MCP tool: loadable through `tool_discovery`.
- js connects only to the servers the list does not ban, and a control works only on those.
- An empty list (`tools: []`) is an agent with no tools: no MCP either.
- `MCP_AGENT_POLICY` narrows what the list leaves; it never adds.

**Where MCP is off:** `--no-mcp` (the run and its subagents), `--no-tools`/`--chat`/`--you-are` without `--tools`, `--pi-strict` and `--bare`, plus workers with a tool ceiling. A swarm member has a ceiling when its spec sets `tools`.

**Under `js -C DIR`** a stdio server is started inside the jail like every other tool process. One that does not start there (it needs files the jail hides; `JAIL_BIND` shows them) is off for the run: `tool_discovery` lists the server with one line, `off in this jailed run (js -C DIR): …`. An HTTP server is not started by js, so it is not in the jail: a jailed agent whose list does not ban it reaches it over the shared network.

**ACP clients** can pass `mcpServers`. They are converted and laid over `MCP_SERVERS` for that session.

## Transports

**stdio**
- The server is spawned directly, with no shell, in its own session. Its environment is js's environment plus `env`.
- Messages are newline-delimited JSON. stderr is drained; its last 4 KiB is kept, redacted, and put in every error the server causes (exit, start failure, timeout).
- Lines on stdout that are not JSON-RPC (banners, log lines) are skipped and kept the same way.
- On close: stdin is closed, then SIGTERM, then SIGKILL.

**streamable HTTP**
- Uses the standard library.
- POSTs accept JSON or SSE, and carry the `Mcp-Session-Id` and `MCP-Protocol-Version` headers. A background GET stream resumes with `Last-Event-ID`.
- Redirects are followed only to the same origin. Responses are capped at 8 MiB. A DELETE ends the session on close.

**Not supported:** the legacy HTTP+SSE transport, OAuth, sampling, roots and elicitation. Authentication is static `headers`, or `env` for stdio.

**Protocol versions:** js offers 2025-06-18 and accepts 2024-11-05 and 2025-03-26.

**Retries:** safe requests (list, read, get) reconnect up to 3 times. `tools/call` and subscribe are never replayed.

## How MCP tools reach the model

**Everything is lazy.**
- No server connects at startup.
- `tool_discovery` is on the surface whenever the agent's tool list names a server, a tool of one or a control.
- At first the catalog holds only the 7 control ids.
- Even the controls must be loaded before use.

**What connects servers**
- `tool_discovery` with `kind="mcp"`.
- `tool_discovery` with `source="<server>"`, which connects only that server.
- **Any unscoped discovery, including an empty query.**
- `kind="native"` and `kind="skill"` connect nothing.

**Naming**
- The public tool name is `<server>__<tool>`, and the catalog id is `mcp:<server>__<tool>`.
- The server part is lowercased, with runs of characters outside `[a-z0-9_-]` turned into `_`. Hyphens are kept.
- The tool part is lowercased, with `-` and other characters outside `[a-z0-9_]` turned into `_`.
- Names longer than 64 characters get a 6-hex hash suffix.
- The `mcp__server__tool` form is *not* js's naming. It is a proxy disguise that js repairs on incoming calls.

**Catalog status rows**, which cannot be loaded:
- `mcp:server:<name>`: `Connected MCP server (…); use this exact server name with MCP controls.`
- `mcp:server-error:<name>`, carrying the redacted error.
- `mcp:collision:…`, when tool names normalize the same. The colliding tools are exposed under disambiguated names.
- An MCP tool whose name a native tool already holds is withheld.

**Loading** returns, for example:
```json
{"id":"mcp:files__read_file","loaded":["files__read_file"],"server_instructions":{"files":"…"}}
```
The server's `instructions` ride along. The tool is callable from the next model call on.

**Persistence:** loaded MCP ids and their servers are restored every turn and on resume. They last the session, not one turn.

**Not selectable** from agent.yaml or tools.yaml. A `files__read_file:eager` entry gives "matched no tool".

**Results**
- An `isError` result reaches the model as an error.
- `structuredContent` is passed through as a structured block.
- The remote `inputSchema` is used as-is when it is `type: object`.
- `list_changed` notifications refresh the server's catalog before the next model call.

## Controls

| Tool | Parameters |
|---|---|
| `mcp_resource_list` | `server` |
| `mcp_resource_templates` | `server` |
| `mcp_resource_read` | `server`, `uri` |
| `mcp_resource_subscribe` / `mcp_resource_unsubscribe` | `server`, `uri` |
| `mcp_prompt_list` | `server` |
| `mcp_prompt_get` | `server`, `name`, `arguments` (string→string) |

- `server` must be the **exact configured name**, as shown in the `mcp:server:` row. The normalized name fails with `MCP server '…' is not initialized`, even though discovery's `source=` accepts either form.
- Copy URIs and prompt names from a list call.

**Push notifications.** A `notifications/claude/channel` push in the REPL becomes a queued user message, `External MCP channel "<server>"`.

## Redaction (always on)

**What counts as secret.** Only values configured as credentials. A name counts as a credential name when it contains token, key, secret, pass, pwd, auth, credential, cookie or signature.
- every `headers` value
- an `env` value whose variable has a credential name
- a URL query value whose field has a credential name
- the value of a credential flag: `--api-key=VALUE`, or the argument after a bare `--token`
- credentials after `Bearer`, `Basic` and similar schemes

Ordinary settings (`DISPLAY=:77`, `DISABLE_TELEMETRY=true`, paths, package names, `?format=json`) are not secrets and pass through untouched.

**Where it is applied.** Matches are replaced with `[REDACTED]` in descriptions, schemas, results, resources, prompts, errors and notifications. Media bytes are not searched: images, audio and blobs reach the model whole. Only media that is not valid base64 is replaced by a notice.

## Events

`mcp_server_error`, `mcp_log`, `mcp_progress`, `mcp_resource_updated` and `mcp_catalog_collision` go to telemetry and the event stream. A failing server never blocks a run.
