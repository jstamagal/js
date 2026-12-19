Search the compact catalog of tools and skills allowed for this agent, load one result by stable id, or call a tool you loaded.

An empty `query` returns a compact index capped at 4 KiB. Search accepts intent
words, ranks by BM25 over names, descriptions and parameters, and returns short
descriptions capped at 8 KiB.
Use `kind` or exact `source` to narrow results. When `truncated` is true, repeat
the same filters with `offset` set to `next_offset` to browse the next page.

Call `load`
only with the exact `id` of a result whose `loadable` field is `true`.
Non-loadable MCP server, server-error, and collision results are status messages;
read them but do not load them. Loading a skill returns its `<skill_content>` and
activates every allowed tool it declares. A new session starts unloaded; current
agent policy still limits what can be loaded.

A tool you load stays out of your tool list: its definition (name, description,
parameters) comes in a `<tool_definition>` block after the load, and it stays
loaded for later turns of this session. Call it through this tool:
`{"call": "NAME", "arguments": {...}}`, with `arguments` as its parameters say. The
call runs as that tool's own call. Do not load and call a tool in the same
response: load first, then call it. Calling a tool that is not loaded returns an
ERROR naming the exact load call.

<!--parameters-->

### arguments

The arguments of the tool `call` names, as its definition's parameters say.

### call

The name of a loaded tool to call with `arguments`.

### kind

Optional catalog kind filter.

### load

Stable catalog id to load, such as native:browser_probe or skill:review.

### offset

Continue the same search at next_offset from a truncated result.

### query

Intent or words to search; empty returns a compact index.

### source

Optional exact source filter.
