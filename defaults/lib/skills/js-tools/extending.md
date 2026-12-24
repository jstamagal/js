# Adding or changing a tool

## The pieces of a built-in tool

1. **A handler and a `Tool` in a toolkit module** (`js/toolkit/<mod>.py`). `Tool` is defined in `js/toolkit/core.py`. Its fields:
   - `name`, `description`, `handler`, `params` (JSON-schema properties), `required`
   - `aliases`
   - `input_schema`: a whole schema, which overrides `params`
   - `read_only`: True when the tool writes nothing. This defines `tag:read_only`, and it lets the tool run in parallel.
   - `read_only_when(args)`: for tools that write only under some arguments (fetch with `save`, for example)
   - `read_only_handler`: what a tool that no arguments tell apart runs for an agent with `read_only: true` (`shell`: a read-only sandbox). `Tool.reading` gives such an agent its form of a tool, or none
   - `prepare_args(args)`: maps sloppy arguments to the schema before validation
   - `presentation`: how the screen shows the call (`js/toolkit/presentation.py`)
   - `source`, the suite label, which the registry sets
   
   A handler that takes a `context` parameter receives the `ToolContext`, which carries cwd, `resolve_path`, the jail, the read ledger, the spill directory, settings and the chat directory.

   Put every blocking wait (a process, a request) in `with context.stoppable(stop):`. `stop()` ends the wait and is called from another thread when the operator cancels the turn; without it the turn hangs until the wait ends by itself.
   
   Return a string. Start it with `ERROR:` for a failure the model should act on. Return `ToolResult`/`ToolOutput` when the model text and the operator text differ, or when the result carries media.
2. **A description file**, `defaults/etc/tool_descriptions/<name>.md`. It holds the contract prose, a line `<!--parameters-->`, and then a `### <param>` heading per parameter. Nested parameters use dotted paths, such as `### questions.items.options`. `load_description(name)` returns the text above the marker, and `load_parameter_description(name, param)` returns one section.
   - A missing file raises `FileNotFoundError: missing tool description: …` when the registry is built.
   - A missing heading raises `ValueError: missing parameter description 'x' in …`.
3. **Registration.** Import the module in `js/toolkit/registry.py` and add `mod.tools()` to a suite in `build_default_registry`. The suite name becomes `Tool.source`, the label `tool_discovery` shows. Suites are assembled in this order: pi, fs, shell, search, jev, terminal, browser, meta, media, kernel, toolbox, swarm, board. No agent is a tool.
4. **Selection.** Nothing selects a new tool automatically. Add `<name>:eager` or `:lazy` to the agents that should have it, for example `defaults/etc/agents/defaultagent/agent.yaml` and `defaults/etc/scaffold/agent.yaml`.
5. **Tests.**
   - `tests/test_tool_descriptions.py` requires the set of `.md` stems to equal the registered tool names. The exceptions are `tool_discovery` and the MCP controls.
   - The same file pins core schemas, and pins the `fs_search` section of `docs/tools-reference.md` to the schema.
   - Run `just test-tools`, then `just lint`.
6. **Optional extras:**
   - an API-key gate, in `web_search.API_KEY_SETTINGS`, read by `ToolRegistry.runnable`
   - intent words for discovery search, in `discovery._NATIVE_INTENTS`
   - new settings: a `SettingSpec` in `js/settings.py`, its default and `_NAME` help in its section of `defaults/settings.json`, and a `TurnSetting(..., on_context=True)` row in `js/turn_settings.py` if the handler reads it from the context
   - a section in `docs/tools-reference.md`

### A minimal tool

`js/toolkit/line_count.py`:
```python
"""The line_count tool: count lines in a file."""

from __future__ import annotations

from .core import Tool, ToolContext
from .descriptions import load_description, load_parameter_description


def line_count(file_path: str, context: ToolContext | None = None) -> str:
    assert context is not None
    path = context.resolve_path(file_path)
    if not path.is_file():
        return f"ERROR: no such file: {path}"
    with path.open("rb") as handle:
        return f"{sum(1 for _ in handle)} lines in {path}"


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "line_count",
            load_description("line_count"),
            line_count,
            {"file_path": {"type": "string",
                           "description": load_parameter_description("line_count", "file_path")}},
            required=("file_path",),
            read_only=True,
        ),
    )
```

`defaults/etc/tool_descriptions/line_count.md`:
```markdown
Count the lines in one file and return the number.

<!--parameters-->

### file_path

Absolute or cwd-relative path to the file.
```

In `registry.py`, add `line_count` to the imports and put `line_count.tools()` into a suite, for example `("fs", fs_tools.tools() + line_count.tools())`. Then select it with `line_count:eager` in an agent.yaml.

**Path handling.** Call `context.resolve_path` on every path argument. It applies the `-C` jail and its error messages.

**Writing files.** A handler that writes files should call `context.changed(path)` before the change, so a repeated `fs_search` is run again and a subagent's change outside its folder reaches its board.

## Changing a description

- Edit `defaults/etc/tool_descriptions/<name>.md`. The text is read from disk, and the cache is keyed by path and mtime.
- `just tool-bytes` (or `just tool-bytes --surface shell`) prints what each description and schema costs.
- Keep the contract about what the tool does and how to call it. Opinion and persona do not belong in a description.

**Personal override.** `~/.js/etc/tool_descriptions/<name>.md` replaces the stock file whole, parameter sections included. An empty file blanks the tool's description. Project `.js/` copies are not read, because tool descriptions are not in the project chain.

**Templating, resolved when the description is built:**
- `<!--if:FLAG-->…<!--endif-->`: build flags. The only flag is `model_override`, which keeps the `model`/`reasoning` prose in `task.md`. It is removed when `SUBAGENT_MODEL_LOCK` is on.
- `{{#if read fs_search}}…{{/if}}` / `{{#unless read}}…{{/unless}}`: kept when any (or none) of the named tools are on the same surface. These are single-pass and cannot nest. A leading `\` or a backtick span keeps a block literal.
- `{{NAME}}` holes are filled by `snippets.substitute`. For example, `task.md` holds `{{AGENT_LIST}}`, the agents under `subagents/`.

## Changing behaviour that every tool shares

| Concern | Where |
|---|---|
| Argument repair: bad JSON, stringified numbers and booleans, wrong names | `js/tool_args.py`; `Tool.prepare_args` |
| Schema coercion and validation errors | `js/tool_args.py`, called by `js/tool_calls.py` |
| Dispatch, parallel groups, hooks, caps, read coverage after a cap | `js/turn_dispatch.py`, `js/runtime.py` |
| Result caps and spill | `js/result_caps.py`, `js/toolkit/results.py` |
| Error classification and retry hints | `js/tool_errors.py`, `js/tool_result_messages.py` |
| Screen display of calls and results | `js/tool_display.py`, `js/toolkit/tool_screen.py`, `Presentation` |
| Tool statistics | `js/toolstats.py` |

**Parallelism.** Within one model response, consecutive calls whose tool is `read_only` (or whose `read_only_when(args)` is true) run together on a thread pool of up to `PARALLEL_TOOLS_MAX` (8). Every other call runs alone, after the calls before it have finished. `read, read, patch, read` runs as `[read, read]`, `[patch]`, `[read]`. Subagent fan-outs from `task` are started separately and run concurrently (see the js-runtime-loop skill).

## A tool without changing js

- **Kernel and toolbox:** write a Python function in the kernel, then `toolbox action=save`. It persists per project, and later sessions `load` it. See kernel-toolbox.md.
- **MCP:** expose the tool from an MCP server and add the server to `MCP_SERVERS`. See mcp.md.
- **An agent:** one under `etc/agents/subagents/` is started with the `task` tool by its name. No agent is a tool.
- **A shell script on PATH**, called through `shell`. Agents' own helpers belong in the agent's workspace (`$JS_WORK`), or in the project.
