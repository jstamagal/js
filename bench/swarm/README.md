# Swarm bench

What js costs the machine per agent, with the model taken out of it.
`fake_llm.py` is a stand-alone chat-completions server (standard library only,
its own process) that streams a scripted reply at a set token rate; `run.py`
points a swarm or a pile of `js -p` processes at it and measures js from the
outside.

```
just swarmbench swarm 100                    # 100 agents on one bus
just swarmbench swarm 200 --processes 1      # all of them in one runner process
just swarmbench swarm 50 --tps 0             # the model streams as fast as it can
just swarmbench procs 50                     # 50 concurrent `js -p` processes
just swarmbench swarm 100 --js-root ~/.js/home/<agent>/js-main   # another checkout's js
just swarmbench swarm 50 --processes 1 --profile prof.txt      # py-spy stacks of the runner
```

Each agent runs `--steps` tool rounds (read, fs_search, shell), then a reply of
`--reply-tokens` tokens. On the bus it also broadcasts one `send`, so every
other agent wakes once and replies, then the swarm goes quiet and the bench
sends `stop` to all.

| column | what it is |
|---|---|
| wall_s | start until every agent is asleep again |
| cpu_s, cpu_per_agent_s | user+sys of the js processes (the fake model not counted) |
| startup_median_s, startup_max_s | start until each agent's first model request |
| gap_median_ms, gap_p95_ms, gap_max_ms | a stream ending until that agent's next request: js reading the reply, running the tool, saving and building the next request |
| idle_cpu_per_s | CPU seconds a second the swarm burns while every agent sleeps |
| rss_mb | the largest js process's peak resident memory |

The gap is the number a swarm feels: the model is done and the agent is
waiting on js. The tools are cheap on purpose, so it is nearly all harness.
Results for the changes this bench was built for are in
`docs/swarm-performance.md`.

## REPL lag

`repl_lag.py` times what a typist feels in the REPL while subagents stream:
keystroke to echo. For each N it starts `fake_llm.py --fan-out N` and a real
`js` REPL in a pty (120x40, a fresh home), types one line so the main agent
starts N `reader` workers with one `task` call, waits until every worker has
sent its first request, then types a letter every 100 ms for 20 s without
pressing Enter and times each until it is drawn back. Each worker streams four
400-token markdown replies at 80 tok/s, each ending in a tool call (read,
fs_search), then a 400-token answer, so all N are still running when the
typing ends (the run says so when they are not). N = 0 is the idle REPL.

```
uv run python bench/swarm/repl_lag.py                     # N = 0, 8, 16
uv run python bench/swarm/repl_lag.py --fan-out 16 --json
uv run python bench/swarm/repl_lag.py --js-root ~/js/.wt/<branch>   # another checkout's js
```

Before and after tool results were drawn on unfolding (2026-12-23, `bcc76228`
and the commit that added this table), 16 subagents, 160 keystrokes a row,
the two run side by side on that machine, load 2 to 8:

| 16 subagents | before: p50 / p95 / max ms | after: p50 / p95 / max ms |
|---|---|---|
| reading an 80 KB source file over and over (`--reply-tokens 20 --steps 400 --read-path js/toolkit/subagents.py`) | 642 / 11864 / 15112 | 3.7 / 45 / 98 |
| the same as the `coder` agent (`--agent coder`) | 8.4 / 134 / 196 | 5.0 / 27 / 58 |
| the same file, long replies (`--reply-tokens 400 --steps 4`) | 4.6 / 4804 / 4822 | 3.4 / 32 / 75 |

Read a large file (`--read-path`) for a load like real work: with small
ones the drawing of results costs nothing. "later" leaves out the first
seconds (`--launch`), when the subagents start.

Baseline, subagents in-process (`c6af3cdb`, before `SUBAGENT_PROCESS`), on
a Ryzen 9 9950X (32 threads), 200 keystrokes per row, two runs on a quiet
machine (1-minute load under 2.2):

| N | p50 ms | p95 ms | max ms |
|---|---|---|---|
| 0 | 3.8 / 4.1 | 4.7 / 5.0 | 37.7 / 37.3 |
| 8 | 5.2 / 5.5 | 9.0 / 14.1 | 459.4 / 462.1 |
| 16 | 5.7 / 5.8 | 68.4 / 59.6 | 701.9 / 813.2 |

The middle stays low; the tail grows with N: with 16 workers about one
keystroke in twenty waits 60-70 ms and the worst waits most of a second.
Under other load it is far worse and noisier: at load 10-36 (another agent's
test run) the same bench gave N = 16 p95 96-1249 ms and max 0.9-9.6 s, and
even N = 0 p95 14-34 ms. Compare runs only at a similar load (the `load`
column).
