# Headless JSON

`--json` prints one final object on stdout. `--json-stream` prints JSON Lines
while a run executes. They are mutually exclusive. Banners, warnings, traces
and Continue commands go to stderr, keeping stdout machine readable.

```bash
js -p "summarize README.md" --json
js -p "summarize README.md" --json-stream | jq -c 'select(.type == "tool_call")'
js bench codebench --json
js agents --json
js --verify --json
```

A prompt result includes `answer`, `session`, `provider`, `model`, `effort` and
`usage`, plus the existing statistics payload (`agent`, `turns`). A failed run
reports `ok: false` and an `exit_code`. `--no-save` leaves `session` null.
When a turn reaches its output limit, or the provider refuses the request,
`stop_reason` is `max_tokens` or `refusal`.

A benchmark keeps its original `agent` (the selector, comma-joined when
there are several), `model`, `provider` and `benchmarks` object, plus
`session`, the run's directory name for `--session` (null with `--no-save`).
Each row adds `tools`: names in call order with repeats retained;
an unknown call is prefixed `?`; `agent`, the agent it ran; and `resumed`,
true for a benchmark continued from an earlier run's chat. The final JSON object printed by a plain bench,
`js bench ... --json`, and a stream's `end` payload is the same shape.

## Stream events

Each line has `type`. A run starts with `start` and finishes with `end`, whose
other fields are the object printed by `--json`.

| Type | Content |
| --- | --- |
| `start` | Session and run identity: id, file, resumed, agent, model, provider, cwd, effort and usage where available. |
| `reasoning` | Reasoning text in `delta`. |
| `text` | Answer text in `delta`. |
| `tool_call` | Call id, name and arguments; parsed JSON when valid. |
| `tool_result` | Call id, name, result, `outcome` (`ok`, `no` for a shell exit that is an answer, `error`), `ok` (the outcome is not `error`), `answer` (what a `no` means, else null), bytes, lines and summary. |
| `retry` | Attempt, total attempts, delay and error message. |
| `error` | Error message and whether it is retryable. |
| `end` | The final result object. |

A loop started by `--loop` or by `%%LOOP%%` is one run here:
`--json` prints the one object of its last repeat, and `--json-stream` carries
each repeat's records after the first run's, every repeat opening with its own
`start`, and ends with one `end`, the last repeat's result. `ok` and
`exit_code` are those of the whole loop.

Deltas from a failed attempt remain in the stream if the request is retried.
Subagent work appears through the parent's task call and result. Session usage
includes calls charged by subagents; individual call statistics count the
parent's calls. Usage totals include calls, input/output/cache/reasoning tokens,
cost and unpriced calls. See [Configuration And Sessions](configuration-and-sessions.md#usage-and-cost).

## Listings and refusals

`js models [WORD...]` and `js agents [FILTER]` have text and JSON forms.
A `js models` search keeps the lines that contain every word (`^word`
anchors at the start); `--json` prints `{"models": [...]}` with the same lines.
`js models names --json` prints `{"names": [...]}`: each short name with the
`model` it means now (null when no login lists one) and the `next` two.
`js agents --json` prints `{"agents": [...]}`: each agent's `name`,
`namespace`, `layer`, `path`, `shadows`, `description`, `kind`,
`kind_declared`, `model`, `tools`, `benchmarks`, `healthy`, `problems` (each
`code` and `detail`) and `notes` (see the user guide, "Prompt-Directory
Agents"). `js agents show NAME --json` prints one of them, with its `files`.
`js sessions [WORD...]`, `js providers` and `js auth list` print text, or JSON with
`--json`.
`--verify --json` returns verification findings as a JSON object.

`--json-stream` requires a run, such as a prompt, agent or benchmark; it cannot
stream a listing. A command with no requested JSON form exits 2 and names the
command.

The implementation is `js/headless.py` plus CLI output routing. The separate
`python -m js.swarm run` interface is documented in [swarm.md](swarm.md).
