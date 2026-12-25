# MCP in js

Code: `js/mcp_config.py` (settings parse, normalization, `load`), `js/mcp/host.py` (each server's state, catalog, naming, controls, events), `js/mcp/client.py` (JSON-RPC, session, retries, paging), `js/mcp/transports.py` (stdio, streamable HTTP), `js/mcp/redaction.py` (what is masked). Contracts: `defaults/etc/tool_descriptions/mcp_*.md`.

## Configuration

Two settings control MCP, in the `mcp` tab of `settings.json`. There is no `.mcp.json`. Each `MCP_SERVERS` entry is plain JSON, read the same wherever the setting is held.

```
set MCP_SERVERS {"files": {"command": "uvx", "args": ["mcp-server-filesystem", "/tmp"], "env": {"TOKEN": "abc"}}, "remote": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer xyz"}}}
set MCP_TIMEOUT 20
```

**`MCP_SERVERS`** is one secret JSON object of the form `{name: entry}`.
- An entry may contain only `load`, `command`, `args`, `env`, `url` and `headers`.
- `command` (with `args` and `env`) means stdio. `url` (with `headers`) means streamable HTTP. Give exactly one of `command` and `url`.
- There is no `type`, `cwd` or `tools` field. An unknown field invalidates the setting.
- `load` is `"lazy"` (the default), `"eager"` or `"off"`; see "How MCP tools reach the model". `"off"` drops the server: never started, its tools in no catalog and no list.
- The old `enabled` field is refused: `mcp server 'x' has the old on/off field, which "load" replaced: write "load": "off" to turn it off, "lazy" or "eager" to keep it on`.

**Layering.** The setting follows the normal config chain: home `settings.json` < each project `.js/settings.json` < `.js/settings.local.json` < env `JS_MCP_SERVERS` < `--extra`. A higher layer **replaces the whole object**; servers are not merged across layers.

**`MCP_TIMEOUT`** (default 10 s) bounds initialize and every request. Each tool call carries a progress token, and every progress report from the server restarts the clock. A request that goes that long with neither a response nor a progress report is cancelled; its error names MCP_TIMEOUT and carries the server's last output.

**A bad value is silently ignored at run time.** Check it with `js --verify`, which prints the error. The field name in that message may be masked as `<set>`.

**Every agent has them; a ban takes them away.** Every agent with a tool list (`agent.yaml` `tools:`, `--tools`, a `models:` profile, a tag) can load every configured server's tools through `tool_discovery`, whether or not the list names MCP. An entry turns them off with `ban`:
- `mcp:ban`: every server and the 7 controls. `github:ban`: the whole of server `github` (its normalized name). `github__create_issue:ban`: one tool. `github__*:ban`: a glob. A server called like one of js's own tools is named by `NAME__*`: with a server `fetch`, `fetch:ban` bans js's `fetch` and `fetch__*:ban` the server. `mcp:ban` goes before that glob: `[fetch__*:lazy, "*__*:ban"]` is `fetch` alone of all servers.
- The most specific name decides (tool, then server, then `mcp`), then the first matching glob: `[mcp:ban, github:lazy]` is `github` alone, and `"*:ban"` bans MCP too, so `js --tools "*:ban, jev"` is `jev` alone while `js --tools jev` is `jev` plus every server.
- The tool's own entry, its server's, or a glob over that server's tools alone sets its load for this agent over the server's `load`: `notebooklm:eager` (or a bare `notebooklm`), `github__create_issue:eager`, `github:lazy`, `github__*:lazy`. `mcp` and broader globs (`mcp:lazy`, `*:eager`) only ban or let through and leave each server's `load` (`McpReach.mode`, `js/toolkit/policy.py`).
- js connects only to the servers the list does not ban, and a control works only on those.
- An empty list (`tools: []`) is an agent with no tools: no MCP either.
- The list is the one per-agent say over MCP.

**Where MCP is off:** `--no-mcp` (the run and its subagents), `--no-tools`/`--chat`/`--you-are` without `--tools`, `--pi-strict` and `--bare`, plus workers with a tool ceiling. A swarm member has a ceiling when its spec sets `tools`.

**Under `js -C DIR`** a stdio server is started inside the jail like every other tool process. One that does not start there (it needs files the jail hides; `JAIL_BIND` shows them) is off for the run: `tool_discovery` lists the server with one line, `off in this jailed run (js -C DIR): …`. An HTTP server is not started by js, so it is not in the jail: a jailed agent whose list does not ban it reaches it over the shared network.

**ACP clients** can pass `mcpServers`. They are converted and laid over `MCP_SERVERS` for that session.

## Transports

**stdio**
- The server is spawned directly, with no shell, in its own session. Its environment is js's environment plus `env`.
- Messages are newline-delimited JSON. stderr is drained; its last 4 KiB is kept, redacted, and put in every error the server causes (exit, start failure, timeout).
- Lines on stdout that are not JSON-RPC (banners, log lines) are skipped and kept the same way.
- On close: stdin is closed, then SIGTERM. Whatever is left of its session a second later is killed, the processes it started included; one that made a session of its own stays (under `-C` until js ends).

**streamable HTTP**
- Uses `httpx2`, the HTTP client the `ai` SDK brings, with a new connection for each request.
- POSTs accept JSON or SSE, and carry the `Mcp-Session-Id` and `MCP-Protocol-Version` headers. A background GET stream resumes with `Last-Event-ID`.
- Redirects are followed only to the same origin. Responses are capped at 8 MiB. A DELETE ends the session on close.

**Not supported:** the legacy HTTP+SSE transport, OAuth, sampling, roots and elicitation. js is an MCP client only, never a server. Authentication is static `headers`, or `env` for stdio.

**Protocol versions:** js offers 2025-06-18 and accepts 2024-11-05 and 2025-03-26.

**Retries:** safe requests (list, read, get) reconnect up to 3 times. `tools/call` and subscribe are never replayed.

## How MCP tools reach the model

**Eager servers** (`"load": "eager"`, or eager for the agent by its list)
- connect as the run starts: the REPL's host in the background as it opens (`/tools` waits for it), and every turn's `connect_eager` (`registry.py` `TurnToolSurface.connect_eager`, `host.py` `MCPHost.connect_eager`) before the first model call.
- Their tools are on the surface from the first model call, callable without `tool_discovery`.
- One that does not start is named once per host in a notice at the turn's start (`MCP server 'x' is eager but did not start, …`) and not tried again by connect_eager; a discovery tries it again, and its `mcp:server-error:` row says why.

**Lazy servers** (the default)
- No lazy server connects at startup.
- `tool_discovery` is on the surface whenever the list does not ban every server.
- At first the catalog holds only the 7 control ids.
- Even the controls must be loaded before use; no control is ever eager.

`/tools` in the REPL lists the servers the model has, each `eager` or `lazy` (`down` when its last start failed). An `off` server is not listed.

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

**From agent.yaml or tools.yaml** an entry bans a tool, or makes it eager or lazy for that agent; see the list rules above.

**Results**
- An `isError` result reaches the model as an error.
- `structuredContent` is passed through as a structured block.
- The remote `inputSchema` is used as-is when it is `type: object`.
- A `tools/list_changed` notification refreshes the server's tools before the next model call. A listing that fails keeps the old tools, and is tried again when the server says so again or a discovery reaches it.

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
- A control connects a server that a discovery reached but that did not start then, or has dropped since.
- Copy URIs and prompt names from a list call.

**Push notifications.** A `notifications/claude/channel` push in the REPL becomes a queued user message, `External MCP channel "<server>"`.

## Redaction (always on)

**What counts as secret.** Only values configured as credentials. A name counts as a credential name when it contains token, key, secret, pass, pwd, auth, credential, cookie or signature.
- every `headers` value
- an `env` value whose variable has a credential name
- a URL query value whose field has a credential name
- the value of a credential flag: `--api-key=VALUE`, or the argument after a bare `--token`
- what follows the first space of a credential, such as the token of `Bearer TOKEN`

Each is masked as written and percent-encoded (`a:b` and `a%3Ab`).

Ordinary settings (`DISPLAY=:77`, `DISABLE_TELEMETRY=true`, paths, package names, `?format=json`) are not secrets and pass through untouched.

**Where it is applied.** Matches are replaced with `[REDACTED]` in descriptions, schemas, results, resources, prompts, errors and notifications. Media that is not valid base64 is replaced by a notice.

## Events

`mcp_server_error`, `mcp_log`, `mcp_progress`, `mcp_resource_updated` and `mcp_catalog_collision` go to telemetry and the event stream. A failing server never blocks a run.
