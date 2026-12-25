# Swarm bus

`python -m js.swarm run SPEC.json` runs the agents of a swarm on asyncio loops
in a few runner processes (one per 16 agents, up to one per CPU), each agent
on a bus rooted at `ROOT`; the agents talk to each other through the bus while
they work. The bus is `js/swarm.py`, the runner `js/swarm_run.py` (see
[The runner](#the-runner)).
A program outside js reads and posts on the bus through `js.swarm.Room`.

`jswarm` (`tools/jswarm`, on PATH after `just install`) is the command line
for it: `jswarm -n 8 -C DIR -p TASK` takes js's `-a -m -u -r --debug --extra`, runs
N agents jailed in DIR with a short swarm note on each seat, has the first lay
the plan out on the board, and stops them all once every one is asleep with
the board done (or at `-t` minutes). When every one is asleep with work left,
it wakes them twice first: an agent asleep on a task it holds is told by name
to finish or release it, open work goes to everyone; a task still held after
that is released. The run is one `swarm-…` chat directory: the sessions,
`bus/`, `events.jsonl` and `spec.json`; `jswarm --resume RUN` goes on with it.

### The watcher

`jswarm -W MODEL` (or `--watcher`; a model as `-m` takes it, or an endpoint
URL as `-u` does) adds a watcher: a model outside the swarm that the agents
never see. At the point where the run would end because the swarm went quiet,
it looks instead, once, and answers with one of three tool calls:

- `done(evidence)`: the goal is met; the run ends as it would have.
- `next(prompt)`: the prompt goes on the board as a task from `jswarm`, the
  agents wake to it, and the watcher looks again at the next quiet.
- `goal(new_goal, prompt)`: the goal is replaced and the prompt posted the
  same way, with the new goal under it.

A reply with no verdict gets one reminder; a second one without is taken as
done, and the log says so. A watcher whose model call fails ends the run the
same way. There is no cap on looks; `-t` and ^C stop the run as before, ^C
during a look included.

Each look is one model call (`js/swarm_watcher.py`) shown a digest of at most
12,000 characters, each long part cut with a marker: the task, the current
goal, `slices.md`, the board (each task's status, holder, how long it has been
held, its finish note), each agent's last answer, and in DIR `git status
--short`, `git diff --stat` and `git log --oneline` of the commits since the
run started (`start_head` in `spec.json`). Every look appends its number,
time, verdict and text to `RUN/slices.md`, which the next look gets in place
of earlier digests, and writes a `watcher` line to `events.jsonl`.

The watcher is the agent `util/swarm-watcher`
(`defaults/etc/agents/util/swarm-watcher/`); a copy in
`~/.js/etc/agents/util/swarm-watcher/` replaces it. Its settings are the stock
ones, the home's and the `JS_` environment variables. Neither an agent nor a
setting in DIR's `.js/` reaches the watcher, because the swarm can write there;
the swarm's own agents read both. Directives in the watcher's prompt are
expanded, and `reasoning:` and `max_tokens:` in its agent.yaml apply. `-W`
picks its model. It is loaded once, before the swarm starts.
`--watcher-prompt FILE` puts FILE's text, as it stands, in place of the prompt
and reads it again at every look.

```bash
ROOT=/tmp/troop-42
python -m js.swarm run spec.json &               # kivu and twig, both in one runner process
python -m js.swarm send $ROOT steer '*' "new evidence: the leak is in the writer"
python -m js.swarm members $ROOT                 # kivu asleep holds parser / twig working
python -m js.swarm cells $ROOT                   # the work board
python -m js.swarm post $ROOT steer "check the writer" "src/writer.py; done when the test passes"
python -m js.swarm quiet $ROOT && echo "nothing left to do"
python -m js.swarm send $ROOT steer kivu --kind stop
python -m js.swarm send $ROOT steer kivu --kind cancel             # end kivu's turn now
python -m js.swarm send $ROOT steer kivu "pick up where you left off" --kind restart
```

## What an agent on the bus gets

- **The bus tools**, added to the agent's surface by the runner; `agent.yaml`
  does not name them.
  - `send(to, text, kind)` posts to one agent or, with `*`, to everyone else.
    `kind` is a free word the troop agrees on; it is what `subscribe` matches.
  - `who` lists the names on the bus, asleep or working, and what each holds.
  - `claim(key, ttl)` and `release(key)`: one holder per key for `ttl` seconds
    (ten minutes by default). The holder renews by claiming again; a claim
    whose ttl passed is free, so a dead agent blocks nobody. A claim is not a
    message and wakes nobody.
  - `subscribe(kind, off)`: every message of that kind reaches the subscriber,
    whoever it was sent to. A disposition rather than an address: the skeptic
    wakes on `claim`, the reviewer on `done`.
  - `wake_me(seconds)`: be woken after a while even if nothing lands. The wake
    is a `tick` from `clock`. One alarm, then sleep; not a polling loop.
  - `retire(handoff)`: post the handoff to everyone, leave the bus, end after
    this turn.
  - `recruit(name, opener)`: start a sibling under a new name with this
    agent's own agent, model and settings and a session named after the
    parent's; the opener is its first prompt. The new agent runs on the same
    loop, without the parent's `seat_file`. A bus takes at most `SWARM_SPAWN_MAX` recruits.
  - `post_task(title, body)`, `take_task(id)`, `finish_task(id, result)`,
    `tasks()`: the **work board**. A posted task tells everyone with a `task`
    message and sits open on the board; taking it is a claim on `task:<id>`
    with no timer: it is the taker's until it finishes it, releases it
    (`release task:<id>`) or its run ends, however it ends; then the runner
    releases every claim the agent held and the task is open again. Finishing
    it records the result, frees the hold and tells everyone with a `done`
    message. Work sits on the board, agents take it,
    the board remembers.
- **Delivery at every tool boundary.** While a turn runs, the inbox is drained
  after each batch of tool results and the messages go in as one user message
  (a `--- messages ---` block) before the next model call. This is the same
  seam the REPL uses for lines typed during a turn (`steer` in
  `runtime.run_turn_async`).
- **Turn end is sleep, not exit.** When the model stops calling tools, the
  agent sleeps on its inbox. Nothing is sent to the model while it waits.
  When messages land it wakes into a new turn with them as the user message;
  a burst that lands within a third of a second of the first message is one
  wake. The session grows across turns like a REPL session: it is persisted
  before every sleep, and the between-turn compaction trigger runs then too,
  so a long-lived agent compacts the way a REPL session does.
- **Its own subagents** (`task`) reach it as they reach a main agent: a
  question one asks, and the result of one it does not wait on, come at its
  next tool boundary or wake it. While one is out the agent is not marked
  asleep, so the swarm is not quiet. Those still running when the agent ends
  are stopped.
- **Stop.** A message of kind `stop` ends the agent after the turn it lands in
  (or at once, if it arrives while asleep).
- **Cancel and restart.** These two kinds are for the runner, not the agent:
  the model never sees them. `cancel` ends the agent's current turn at once,
  saved as it stands; the agent then goes on as after any turn, so one that
  has seen a `stop` ends there. It is how to end a turn that never reaches a
  tool boundary and so never reads its `stop`. `restart` sent to an agent
  that has ended starts it again from its spec, on the same session, with the
  message's body as its first message, or its opener when the body is empty.
  The runner checks for them every poll while it runs. One sent to an agent
  not in that state (a `cancel` while it sleeps, a `restart` while it runs)
  is dropped, with a `dropped` event.

## Files

```
ROOT/log.jsonl            every message, one JSON object per line: seq, ts, from, to, kind, body
ROOT/claims.json          key -> holder and expiry; a task's has no expiry and says since when
ROOT/cells.json           the work board: id, title, body, by, status, holder, result
ROOT/<name>/inbox/        one file per message not yet delivered to <name>
ROOT/<name>/subs          the kinds <name> subscribed to, one per line
ROOT/<name>/asleep        present while <name> waits on its inbox, with no subagent of its own out
ROOT/<name>/spawned       who recruited <name> and the runner's pid
ROOT/hold                 seconds an asleep agent lets messages not addressed to it pile up
ROOT/<name>/pid           the process <name> runs in; its mtime is when <name> last stepped
ROOT/<name>/stderr        what the agent wrote to stderr under js.swarm_run, one line each
ROOT/.seq  ROOT/.lock     the sequence counter and the lock sends and claims take
```

The log is the blackboard: a runner or a UI tails it for the whole
conversation. An inbox file is written to a temp name and renamed, so a
reader never sees a partial message. A message sent to a name that has not
joined yet waits in that name's inbox, so a runner can post the opener before
it starts the agent.

The wait is a harness-side poll every quarter second, at the same moment for
every agent of a process, so they are one wake-up. It costs no model call and
no tool call. `python -m js.swarm quiet ROOT` exits 0 when every member
is asleep with an empty inbox: the swarm has nothing to do until someone
posts. A runner uses it to call a run over without asking a model.

`js.swarm` imports with the standard library alone: troop loads it into its own
interpreter, without js's packages, to read and write the bus (`Room`). Its
imports of the rest of js are made where they are needed
(`tests/test_swarm_stdlib_only.py`).

## Hold

`ROOT/hold` holds a number of seconds; `Room.set_hold(seconds)` writes it and
it can change while the swarm runs. An asleep agent wakes at once for a
message addressed to it by name, and for a `stop`. A broadcast, or a message
that reaches it through a subscription, stays in its inbox until the oldest
one has waited the hold; then everything waiting is one wake. An agent in the
middle of a turn is not affected: its inbox is read at every tool boundary.
With no `hold` file the hold is zero.

## Presence

An agent on the bus holds an flock on its directory, `ROOT/<name>`, from
before it runs until its run ends; the kernel lets go of it when its process
dies. The members of the bus are the names whose directory is locked. So
`who`, `python -m js.swarm members`, `quiet` and `*` leave out a name that was
only written to, an agent that ended (retired, stopped or failed) and one
whose process was killed. What is sent to such a name itself waits in its
inbox for the next agent of that name. A broadcast is also kept for a name
that was joined (`Room.join`) and has had no agent yet.

`Room.ping()` and `Room.answered(name, stamp)` answer from the lock at once,
with the agent's pid, whether it is asleep or working, and `step`: when it
last joined, crossed a tool boundary, went to sleep or woke. `None` is an
agent whose process is gone; one that is working with an old `step` is alive
and stuck inside one call.

## Shape of a swarm

The bus does not decide who does what. There is no assign. Every agent can
address every other agent, anyone can broadcast, and the log is a wire tap,
not a controller. What makes a group of agents a swarm rather than a queue is
in their prompts: common visibility of the log, a few local rules (claim
before you touch, say when you finish, ask when stuck), and dispositions that
decide what each one reacts to. `subscribe` is how a disposition is wired;
`claim` is how two agents avoid the same file; `recruit` and `retire` are how
the troop changes shape without a runner's say-so.

## The runner

```json
{"root": "/tmp/troop-42", "slots": 0,
 "agents": [{"name": "kivu", "agent": "troop", "model": "cpa/deepseek-v4.1-flash", "effort": "low",
             "opener": "You are kivu ...", "session": "troop-42-kivu", "cwd": "/tmp/troop-42/kivu",
             "seat_file": "/tmp/troop-42/kivu.seat.md", "opts": {"SHELL_ENV_KEEP": "[\"PATH\"]"},
             "tools": ["read:eager", "fs_search:eager"]}]}
```

Each agent is a settled run (`run_assembly.settle`, as `-p` starts from): its own config from the layered settings plus `opts`
(the same form as `--extra key=value`), its agent's prompt directory with the
contents of `seat_file` appended to the system prompt, `model` and `effort`
resolved like `-m` and `-r`, a session under its own `cwd`'s session folder
named by `session`, its own tool context with the bus tools on the surface,
the inbox drained at every tool boundary, the turn persisted and the
compaction trigger run before every sleep. The sleep is an `await` on the
inbox, so a hundred idle agents cost a few processes and no model calls.

An agent's `"tools"`, a list of entries in agent.yaml `tools:` syntax (for
example `["read:eager", "fs_search:eager"]`), is that agent's whole tool
surface, with the bus tools added; `[]` is the bus tools alone. It replaces
the agent.yaml chain, and neither a `models:` profile nor `TOOL_PROFILES`
changes it, nor do the core entries a `replace` profile adds. A profile's
`prompt:`, sampling and reasoning still apply. The agent has no MCP servers,
and a subagent it starts through `task` runs within the
same tools. An entry other than a tag that matches no tool ends the agent at
start with an `error` event. A recruit and a `restart` keep the list. Left
out or `null`, the agent's own chain is its surface. A list does not contain
a tool that runs arbitrary code: `shell`, `kernel` or `toolbox` on it can do
what any program can.

`"jail": DIR` puts the run in the jail `js -C DIR` makes: every runner
process enters it before it starts its agents, so their tools work inside DIR
and the bound paths, and DIR is the working directory. The bus root and the
sessions are written by js itself, not by a tool, and can sit outside it.

The agents are dealt out over runner processes: `SWARM_PROCESSES`, or the
spec's `"processes"`, says how many; 0 (the default) is one per 16 agents, up
to one per CPU, and 1 runs every agent in one process. One process runs every
agent on one core, so a large swarm queues behind itself there: each runner is
a `python -m js.swarm run` of its share, and the one started relays their
events, sends `SIGINT`, `SIGTERM` and `SIGHUP` on to each, and ends with one `run_end`.
Closing the reader of a piped event stream stops the run, including agents
that are asleep. The bus is files, so agents in different runners talk as
agents in one do.

`slots` caps how many agents may be mid-turn at once; the rest wait for a
slot before starting their next turn, including a startup exchange that calls
the model. Unset, it is the registered setting
`SWARM_ACTIVE_MAX` as the first agent's config has it; 0 is no cap. Over
several runners that one cap is dealt out like the agents, and there are
never more runners than slots. `recruit` adds an agent to the recruiter's loop with the
recruiter's agent, model and settings and a session named
`<parent session>-<name>`.

Events go to stdout as JSON lines, every one carrying `agent`. The runner adds
`agent_start`, `agent_end`, `turn_cancelled`, `restart` (with the message's
`seq` and `sender`), `dropped` (with `seq`, `message_kind` and `sender`) and
`run_end`; see
[headless-json.md](headless-json.md). An agent whose turn raises ends with
`agent_end reason=error` and the others go on. Every claim an agent holds is
released when its run ends and again when it starts (what a killed runner
left), and a sharded run releases the claims of every agent of a runner that
exits. The process ends when every
agent of the swarm, in every runner, has stopped or retired, so a `restart`
has to land while another agent is still running. `SIGTERM`, `SIGINT` and `SIGHUP` cancel every agent,
persist every session and exit 130.

What an agent writes to stderr (a warning, an `on` handler's output, a
traceback) goes to the runner's stderr as `[name] line` and is appended to
`ROOT/<name>/stderr`, so one agent's errors read apart from another's. A
line a tool writes from its worker thread is not attributed and passes
through untagged.
