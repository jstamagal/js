# Worked examples

Every example here is a project-layer agent that was built and run as
shown: the agent directories live under `.js/etc/agents/` of a scratch git
repository whose `data/rivers/` holds six one-paragraph notes (amazon,
danube, ganges, mekong, nile, volga) and `data/mixed/` holds `stations.csv`,
`notes.md` and `convert.py`. Run the commands from the scratch repository root. Models are `cpa/gpt-5.6-luna` (cheap worker) and
`cpa/gpt-6.1-terra` (lead); substitute any two models you have, and keep
the shape.

The examples climb: plain inlining (1), fabricated turns (2), computed
HALT/PASS under `--loop` (3), computed LOOP (4), js-driven fan-out with a
judge and selective retry (5), inline output choosing the agents the model
starts (6), map-reduce with checks between stages (7), a supervisor driving
background handles (8), namespaced agents on different models two levels
deep (9), and a benchmark agent (10).

Examples 6 to 9 use the `task` tool from a `-p` run, so they set
`JS_SUBAGENT_WAKE=off`: with wake on (the default), a top-level `-p` agent's
task calls always return handles and its results arrive later as reminders,
which does not suit a script that has to know the workers are done before
the next user file expands. With wake off, a foreground `task` call waits,
and `background=true` gives handles that `wait` can block on.

The `*** Subagent` lines in the "What happened" transcripts are as they were
recorded, before those lines named a run by its path from the chat and by
what it is for. The same start reads now `*** Subagent <chat>/mr-map-01 (1 of
6) started: <its label, or its task's first line>  cpa/gpt-5.6-luna effort
low` (subagents.md has the format). Every agent here names its model and
effort in its `agent.yaml` and every call names its `agent_id`, so they run
as shown under today's rules (only the main agent's call may set `model` or
`reasoning`; every call names its `agent_id`).

A task call runs only the agents under `subagents/`, and agent ids join
directory names with `/`; the agents the examples delegate to sit under
`.js/etc/agents/subagents/` and are named by their path there (`mr/map`).
The recorded transcripts keep their session names from before that rule.

Paths in the outputs are shortened; `<chat>` is the run's chat directory
under `var/sessions/<project>/`.

## 1. census: js computes, the model judges

The smallest useful inlined agent. The fenced `bash` block runs when the
user file is reached; its stdout replaces the fence. The model receives
finished facts as tagged lines and only has to answer. `tools: []` because
nothing is left to look up. `%%PROMPT%%` places the `-p` text inside the
same user message, so the run makes exactly one model call.

```text
.js/etc/agents/census/01-prompt.md
.js/etc/agents/census/01-user.md
.js/etc/agents/census/agent.yaml
```

`.js/etc/agents/census/01-prompt.md`

````markdown
You are a terse data clerk for the %%CURRENT_PROJECT%% project.

Lines in capitals (FILES, WORDS) in the user message were computed by js
before the message reached you. Trust them over any estimate of your own.
Answer in at most three sentences.
````

`.js/etc/agents/census/01-user.md`

````markdown
## Corpus facts (computed by js)

```!bash
cd "$PWD/data/rivers" 2>/dev/null || { echo "NO_CORPUS"; exit 0; }
printf 'FILES %s\n' "$(ls *.txt | wc -l)"
wc -w *.txt | sed '$d' | sort -n | awk '{ printf "WORDS %s %s\n", $2, $1 }'
```

## Question

%%PROMPT%%
````

`.js/etc/agents/census/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
tools: []
````

Run:

```sh
js -a census -p "Which note is longest, and which is shortest?"
```

What happened:

1. The system prompt is assembled from `01-prompt.md` and expanded once:
   `%%CURRENT_PROJECT%%` became `examples-clean`.
2. `01-user.md` is an unpaired user file, so it is a live turn. Before it is
   sent, the fenced block ran in the run's directory. The saved user message
   was:

   ```text
   ## Corpus facts (computed by js)

   FILES 6
   WORDS nile.txt 43
   WORDS volga.txt 43
   WORDS ganges.txt 45
   WORDS mekong.txt 45
   WORDS amazon.txt 48
   WORDS danube.txt 49

   ## Question

   Which note is longest, and which is shortest?
   ```

3. Because a user file named `%%PROMPT%%`, no separate prompt turn followed.
   Answer: "The Danube note is longest at 49 words. The Nile and Volga notes
   are tied for shortest at 43 words each." One call, 66 output tokens.

The `|| { echo "NO_CORPUS"; exit 0; }` fallback matters: a block that exits
non-zero with no stdout expands to nothing, and the model would be asked a
question about facts it never received.

## 2. labeler: a fabricated exchange steers the format

`01-user.md` + `01-agent.md` share the number 1, so they become a synthetic
user/assistant pair: recorded in the history, never sent to the model as a
request. `02-user.md` has no partner, so it is the live turn. The live note
is pulled in with `!{file ...}`, and `%%PROMPT%%` inside the path picks which
note: the `-p` text is a parameter, not a message.

```text
.js/etc/agents/labeler/01-agent.md
.js/etc/agents/labeler/01-prompt.md
.js/etc/agents/labeler/01-user.md
.js/etc/agents/labeler/02-user.md
.js/etc/agents/labeler/agent.yaml
```

`.js/etc/agents/labeler/01-agent.md`

````markdown
LABEL europe | Alpine river running north to the North Sea
````

`.js/etc/agents/labeler/01-prompt.md`

````markdown
You label river notes. Reply with exactly one line and nothing else:

LABEL <region> | <summary of at most eight words>

<region> is one of: africa, asia, europe, americas.
````

`.js/etc/agents/labeler/01-user.md`

````markdown
Note:

The Rhine rises in the Swiss Alps and flows north through Germany and the
Netherlands to the North Sea.
````

`.js/etc/agents/labeler/02-user.md`

````markdown
Note:

!{file %%CURRENT_PROJECT_ROOT%%/data/rivers/%%PROMPT%%.txt}
````

`.js/etc/agents/labeler/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
tools: []
````

Run:

```sh
js -a labeler -p mekong
```

What happened:

The saved history is exactly:

```text
[user]      Note: The Rhine rises in the Swiss Alps ... to the North Sea.
[assistant] LABEL europe | Alpine river running north to the North Sea
[user]      Note: The Mekong rises on the Tibetan Plateau ... (the whole file)
[assistant] LABEL asia | Mekong flows from Tibet through Southeast Asia
```

One model call. The model copied the fabricated answer's shape exactly.
`!{file}` keeps the file's trailing newline (code subsystems strip theirs).

## 3. drain: a work queue that halts itself, with a free gate

One queue item per run, under `--loop`. `01-user.md` pops an item; when the
queue is empty its block prints `%%HALT%%`, which is then the last line of
the expanded file, so the run sends nothing and exits 76, and the loop
controller stops. `02-user.md` is a gate: when the model's file is good it
prints `%%PASS%%` (no turn, no tokens); only a bad file costs a repair turn.
`%%PROMPT%%` swallows the instruction `--loop` injects when there is no `-p`.

```text
.js/etc/agents/drain/01-prompt.md
.js/etc/agents/drain/01-user.md
.js/etc/agents/drain/02-user.md
.js/etc/agents/drain/agent.yaml
```

`.js/etc/agents/drain/01-prompt.md`

````markdown
You turn one river note at a time into a fact sheet.

The user message names the river (ITEM) and quotes its note. With the write
tool, write the file %%CURRENT_PROJECT_ROOT%%/work/out/ITEM.md, where ITEM
is the river name: a `# River` heading, then exactly three bullet facts
taken from the note. Then reply `DONE ITEM` and stop.
````

`.js/etc/agents/drain/01-user.md`

````markdown
Run note: %%PROMPT%%

```!bash
# Take one item off the queue; stop the loop when the queue is empty.
R="$PWD/work"
mkdir -p "$R/doing" "$R/out" "$R/done"
item=$(ls "$R/doing" | head -1)
if [ -n "$item" ] && [ "$(grep -c '^- ' "$R/out/${item%.txt}.md" 2>/dev/null)" = 3 ]; then
  mv "$R/doing/$item" "$R/done/$item" || exit 1
  item=
fi
if [ -z "$item" ]; then
  item=$(ls "$R/queue" 2>/dev/null | head -1)
  if [ -n "$item" ]; then
    rm -f -- "$R/out/${item%.txt}.md" || exit 1
    mv "$R/queue/$item" "$R/doing/$item" || exit 1
  fi
fi
if [ -z "$item" ]; then
  echo "%%HALT%%"
  exit 0
fi
echo "ITEM ${item%.txt}"
echo "LEFT $(ls "$R/queue" | wc -l)"
echo
cat "$PWD/data/rivers/$item"
```
````

`.js/etc/agents/drain/02-user.md`

````markdown
```!bash
# Gate: costs a model turn only when the fact sheet is missing or malformed.
R="$PWD/work"
item=$(ls "$R/doing" | head -1)
name=${item%.txt}
sheet="$R/out/$name.md"
bullets=$(grep -c '^- ' "$sheet" 2>/dev/null)
if [ "${bullets:-0}" -eq 3 ]; then
  mv "$R/doing/$item" "$R/done/$item"
  echo "%%PASS%%"
else
  echo "FAILED $sheet has ${bullets:-0} bullet lines, not 3."
  echo "Rewrite it with exactly three '- ' bullets, then reply DONE $name."
fi
```
````

`.js/etc/agents/drain/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
tools:
  - write:eager
````

Run:

```sh
mkdir -p work/queue && touch work/queue/{nile,volga,mekong}.txt
js -a drain --loop 10
```

What happened:

```text
=== js loop attempt 1, completed 0/10 ===
▌ ✓  write  work/out/mekong.md  5 lines
user file 2: PASS
DONE mekong
=== js loop attempt 2, completed 1/10 ===
...  DONE nile
=== js loop attempt 3, completed 2/10 ===
...  DONE volga
=== js loop attempt 4, completed 3/10 ===
user file 1: HALT
```

Each run is a fresh process and a fresh saved chat; each made one model
turn (a write call plus the `DONE` reply). The fourth run halted before any
model call and the loop exited 0.

The first version of this agent wrote the path in its system prompt as
`` `%%CURRENT_PROJECT_ROOT%%/work/out/<ITEM>.md` `` inside backticks. A code
span keeps everything in it literal, so the model received the raw
`%%CURRENT_PROJECT_ROOT%%` and wrote files into a directory literally named
that. The gate caught it (no file at the expected path) and the repair turn
fixed it. The prompt above has the path outside backticks.

## 4. ready: wait until a condition holds, with %%LOOP%%

Started by hand with no `--loop`. While the flag file is missing, the block
sleeps two seconds and prints `%%LOOP%%`: the run exits 75 and js starts the
same command again as a fresh process and session, for as long as runs end
on LOOP. A hand-started LOOP has no count limit, so the block keeps its own
bound in a counter file and HALTs after 20 tries. `%%PROMPT%%` sits above the
block: the control word must be the file's last line.

```text
.js/etc/agents/ready/01-prompt.md
.js/etc/agents/ready/01-user.md
.js/etc/agents/ready/agent.yaml
```

`.js/etc/agents/ready/01-prompt.md`

````markdown
Reply with one sentence.
````

`.js/etc/agents/ready/01-user.md`

````markdown
Operator: %%PROMPT%%

```!bash
# Not ready: ask for a fresh run (LOOP). Ready: hand the model the payload.
F="$PWD/work/ready.flag"
N="$PWD/work/ready.tries"
tries=$(( $(cat "$N" 2>/dev/null || echo 0) + 1 )); echo "$tries" > "$N"
if [ ! -e "$F" ]; then
  [ "$tries" -ge 20 ] && { echo "%%HALT%%"; exit 0; }   # our own bound
  sleep 2
  echo "%%LOOP%%"
  exit 0
fi
rm -f "$N"
echo "The flag appeared after $tries tries and says: $(cat "$F")"
echo "Repeat what it says, in your own words."
```
````

`.js/etc/agents/ready/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
tools: []
````

Run:

```sh
mkdir -p work
rm -f work/ready.flag work/ready.tries
(sleep 5; echo "the tide is in" > work/ready.flag) &
js -a ready -p go
```

What happened:

```text
user file 1: LOOP
=== js loop attempt 1, completed 0/unlimited ===
user file 1: LOOP
=== js loop attempt 2, completed 1/unlimited ===
It says that the tide has come in.
```

Two LOOP runs (no model calls), then the run that found the flag made one
model call and exited 0, which ends a LOOP-started repeat. Every repeat,
including the empty ones, is its own saved chat.

Before `%%PROMPT%%` was added, the same run made two model calls: the live
user file, then the `-p go` text as a separate final turn.

## 5. fanout: fan out, judge, retry only the failures (all in one inline)

The whole control flow is shell in one fenced block: every round starts one
`js -a fanout/writer` process per river in parallel, checks each summary
deterministically (three `- ` lines of at most ten words), asks
`js -a fanout/judge` (another model) about content, and retries only what
failed, feeding the failure reason into the retry prompt. The lead model
never orchestrates; it reads the log and reports. `fanout` is both an agent
(its own files) and the namespace of `fanout/writer` and `fanout/judge`.

```text
.js/etc/agents/fanout/01-prompt.md
.js/etc/agents/fanout/01-user.md
.js/etc/agents/fanout/agent.yaml
.js/etc/agents/fanout/writer/01-prompt.md
.js/etc/agents/fanout/writer/agent.yaml
.js/etc/agents/fanout/judge/01-prompt.md
.js/etc/agents/fanout/judge/agent.yaml
```

`.js/etc/agents/fanout/01-prompt.md`

````markdown
You report on a batch that js ran before your turn.

The user message holds the batch log: one RESULT line per river with its
verdict and the round it passed in, the accepted summaries, and the judge's
reason for anything that never passed. Do not redo the work. Report in this
shape:

1. One line: how many passed, how many needed a retry, how many failed.
2. A short list of the rivers that needed a retry, each with the judge's
   first complaint in a few words.
3. Anything that still failed, with its last reason.
````

`.js/etc/agents/fanout/01-user.md`

````markdown
Operator: %%PROMPT%%

## Batch log (written by js)

```!bash
# Fan out one writer per river, judge every summary, retry only the failures.
# Each writer and judge is a separate js process; all writers of a round run
# in parallel. State lives in the chat's workspace, so reruns never collide.
ROOT="$PWD"
OUT="$JS_WORK/fanout"
ROUNDS=3
rm -rf "$OUT"; mkdir -p "$OUT"

ask() {  # ask AGENT PROMPT -> the agent's answer on stdout
  js -a "$1" -n -q -p "$2" 2>>"$OUT/js.err"
}

form_ok() {  # exactly 3 lines, each "- " and at most 10 words
  [ "$(grep -c . "$1")" -eq 3 ] || return 1
  [ "$(grep -vc '^- ' "$1")" -eq 0 ] || return 1
  awk '{ if (NF - 1 > 10) bad = 1 } END { exit bad }' "$1"
}

write_one() {  # write_one NAME ROUND
  name=$1; round=$2; src="$ROOT/data/rivers/$name.txt"
  prompt="Source note:
$(cat "$src")"
  if [ -s "$OUT/$name.why" ]; then
    prompt="$prompt

Your previous summary was rejected: $(cat "$OUT/$name.why")
Write it again and fix that."
  fi
  ask fanout/writer "$prompt" > "$OUT/$name.txt"
  if ! form_ok "$OUT/$name.txt"; then
    echo "form: need exactly 3 lines, each starting '- ', each at most 10 words" > "$OUT/$name.why"
    return
  fi
  verdict=$(ask fanout/judge "SOURCE:
$(cat "$src")

SUMMARY:
$(cat "$OUT/$name.txt")" | tail -1)
  case "$verdict" in
    PASS*) echo "$round" > "$OUT/$name.pass"; rm -f "$OUT/$name.why" ;;
    *)     echo "judge: ${verdict#FAIL: }" > "$OUT/$name.why" ;;
  esac
}

todo=$(cd "$ROOT/data/rivers" && ls *.txt | sed 's/\.txt$//')
for round in $(seq 1 $ROUNDS); do
  [ -n "$todo" ] || break
  for name in $todo; do write_one "$name" "$round" & done
  wait
  for name in $todo; do [ -e "$OUT/$name.why" ] && cp "$OUT/$name.why" "$OUT/$name.why.$round"; done
  todo=$(for name in $todo; do [ -e "$OUT/$name.pass" ] || echo "$name"; done)
  echo "ROUND $round retry: $(echo $todo | wc -w)"
done

for f in "$ROOT"/data/rivers/*.txt; do
  name=$(basename "$f" .txt)
  if [ -e "$OUT/$name.pass" ]; then
    echo "RESULT $name PASS round=$(cat "$OUT/$name.pass")"
    first=$(ls "$OUT/$name".why.* 2>/dev/null | head -1)
    [ -n "$first" ] && echo "  first complaint: $(cat "$first")"
  else
    echo "RESULT $name FAIL last=$(cat "$OUT/$name.why")"
  fi
done
echo
echo "ACCEPTED SUMMARIES"
for f in "$OUT"/*.pass; do
  [ -e "$f" ] || continue
  name=$(basename "$f" .pass); echo "## $name"; cat "$OUT/$name.txt"
done
[ -s "$OUT/js.err" ] && echo "JS_ERRORS $(grep -c . "$OUT/js.err") lines in $OUT/js.err"
exit 0
```
````

`.js/etc/agents/fanout/agent.yaml`

````yaml
model: cpa/gpt-6.1-terra
reasoning: low
tools: []
````

`.js/etc/agents/fanout/writer/01-prompt.md`

````markdown
Summarise the source note in exactly three lines. Each line starts with
"- " and has at most ten words. Use only facts from the note. Output the
three lines and nothing else.
````

`.js/etc/agents/fanout/writer/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools: []
````

`.js/etc/agents/fanout/judge/01-prompt.md`

````markdown
You check a three-line SUMMARY against its SOURCE note. Be strict: every
number, name and place in the summary must appear in the source, and no
line may claim more than the source says (a superlative the source does not
state, a country it does not name).

Reply with exactly one line: PASS, or FAIL: followed by the first problem
in at most twelve words.
````

`.js/etc/agents/fanout/judge/agent.yaml`

````yaml
model: cpa/gpt-6.1-terra
reasoning: low
tools: []
````

Run:

```sh
js -a fanout -p "Report on the river batch."
```

What happened:

The block ran for about 35 seconds before the lead's single turn. The log
the lead received began:

```text
ROUND 1 retry: 3
ROUND 2 retry: 2
ROUND 3 retry: 0
RESULT amazon PASS round=1
RESULT danube PASS round=1
RESULT ganges PASS round=1
RESULT mekong PASS round=3
  first complaint: form: need exactly 3 lines, each starting '- ', each at most 10 words
RESULT nile PASS round=2
  first complaint: form: ...
RESULT volga PASS round=3
  first complaint: form: ...

ACCEPTED SUMMARIES
## amazon
- The Amazon rises in Peru’s Andes and crosses Brazil.
...
```

Lead answer: "6 passed; 3 needed a retry; 0 failed", then the three rivers
and their first complaint. Round 2 re-ran three writers, round 3 two; the
passing rivers were never touched again.

Things this relies on: nested `js` finds the same home because inline code
gets `JS_HOME` in its environment; `-n -q` makes a nested run print only its
answer on stdout; all state is files under `%%JS_WORK%%`, because each
background `&` subshell is its own process. The block must finish inside
`INLINE_CODE_TIMEOUT` (300 s by default), or it expands to nothing.

## 6. route: the inline plan chooses which agents the model starts

js classifies the inputs and prints one `DISPATCH AGENT FILE NOTE` line per
file; the model turns each line into a `task` call with that `agent_id`.
Which agents run is decided by shell, not by the model. `02-user.md` is a
silent gate. Run with `SUBAGENT_WAKE` off so `task` calls in `-p` wait for
their workers (see subagents.md).

```text
.js/etc/agents/route/01-prompt.md
.js/etc/agents/route/01-user.md
.js/etc/agents/route/02-user.md
.js/etc/agents/route/agent.yaml
.js/etc/agents/subagents/route/table/01-prompt.md
.js/etc/agents/subagents/route/table/agent.yaml
.js/etc/agents/subagents/route/prose/01-prompt.md
.js/etc/agents/subagents/route/prose/agent.yaml
.js/etc/agents/subagents/route/code/01-prompt.md
.js/etc/agents/subagents/route/code/agent.yaml
```

`.js/etc/agents/route/01-prompt.md`

````markdown
You are a dispatcher. js plans the work before your turn and prints it as
DISPATCH lines; you carry the plan out with the task tool and assemble what
comes back. You never describe a file yourself.
````

`.js/etc/agents/route/01-user.md`

````markdown
Operator: %%PROMPT%%

## Dispatch plan (computed by js)

```!bash
ROOT="$PWD"
OUT="$JS_WORK/route"
rm -rf "$OUT"; mkdir -p "$OUT"
for f in "$ROOT"/data/mixed/*; do
  case "$f" in
    *.csv|*.tsv)      agent=route/table ;;
    *.py|*.sh|*.js)   agent=route/code ;;
    *)                agent=route/prose ;;
  esac
  echo "DISPATCH $agent $f $OUT/$(basename "$f").md"
done
echo "REPORT $OUT/report.md"
```

## Your turn

Each DISPATCH line reads: DISPATCH AGENT FILE NOTE.

1. In this one turn, make one task call per DISPATCH line, all together:
   agent_id is AGENT, and the single task is
   "Describe FILE. Write your description to NOTE, then reply with it."
2. When every worker has replied, write REPORT with the write tool: one
   section per file, headed with the file's name, holding that worker's
   reply.
3. Reply with the REPORT path and nothing else.
````

`.js/etc/agents/route/02-user.md`

````markdown
```!bash
# Gate: silent when every note and the report exist; otherwise a repair turn.
OUT="$JS_WORK/route"
missing=""
for f in "$PWD"/data/mixed/*; do
  [ -s "$OUT/$(basename "$f").md" ] || missing="$missing $OUT/$(basename "$f").md"
done
[ -s "$OUT/report.md" ] || missing="$missing $OUT/report.md"
if [ -z "$missing" ]; then
  echo "%%PASS%%"
else
  echo "MISSING$missing"
  echo "Produce the missing files from the DISPATCH plan, then reply with the REPORT path."
fi
```
````

`.js/etc/agents/route/agent.yaml`

````yaml
model: cpa/gpt-6.1-terra
reasoning: low
tools:
  - task:eager
  - write:eager
````

`.js/etc/agents/subagents/route/table/01-prompt.md`

````markdown
You describe tabular data: the columns, the number of rows, and the largest and smallest value of each numeric column.

Read the file you are given, write your description (at most 80 words) to
the path you are given, and reply with the same text.
````

`.js/etc/agents/subagents/route/table/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - read:eager
  - write:eager
````

`.js/etc/agents/subagents/route/prose/01-prompt.md`

````markdown
You describe prose: its subject, its claims in one sentence each, and anything it asserts without a source.

Read the file you are given, write your description (at most 80 words) to
the path you are given, and reply with the same text.
````

`.js/etc/agents/subagents/route/prose/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - read:eager
  - write:eager
````

`.js/etc/agents/subagents/route/code/01-prompt.md`

````markdown
You describe source code: what each function computes, its inputs and outputs, and one edge case it does not handle.

Read the file you are given, write your description (at most 80 words) to
the path you are given, and reply with the same text.
````

`.js/etc/agents/subagents/route/code/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - read:eager
  - write:eager
````

Run:

```sh
JS_SUBAGENT_WAKE=off js -a route -p "Describe the mixed data directory."
```

What happened:

```text
▌ …  task  route/code   (tasks=["Describe .../data/mixed/convert.py. ..."])
*** Subagent 1 of 1 started: route/code (task)  cpa/gpt-5.6-luna  effort low  2 tools  session route-code-01
▌ …  task  route/prose  ...   session route-prose-01
▌ …  task  route/table  ...   session route-table-01
▌ ✓  write  .../home/route/<chat>/route/report.md  11 lines
user file 2: PASS
/home/.../home/route/<chat>/route/report.md
```

Each worker got the task text verbatim as its user message, with no
wrapper. Their chats are `agents/subagents__route__code-01/`, `agents/subagents__route__prose-01/`
and `agents/subagents__route__table-01/` inside the lead's chat directory. This model
made the three `task` calls one per step rather than together in one turn;
the prompt asks for one turn, but the model decides.

## 7. mr: map-reduce with checks between stages

Three user files, three stages. `01-user.md` plans the map and the model
fans out one `mr/map` worker per river in a single `task` call (parallel).
`02-user.md` is expanded only after that turn ends, so its Python block can
validate every JSON the workers wrote and print the exact next instruction
(rerun only the bad items, then merge). `03-user.md` checks the table and
PASSes. No user file names `%%PROMPT%%`, so the `-p` question runs last, on
top of everything the stages left in the history.

```text
.js/etc/agents/mr/01-prompt.md
.js/etc/agents/mr/01-user.md
.js/etc/agents/mr/02-user.md
.js/etc/agents/mr/03-user.md
.js/etc/agents/mr/agent.yaml
.js/etc/agents/subagents/mr/map/01-prompt.md
.js/etc/agents/subagents/mr/map/agent.yaml
.js/etc/agents/subagents/mr/merge/01-prompt.md
.js/etc/agents/subagents/mr/merge/agent.yaml
```

`.js/etc/agents/mr/01-prompt.md`

````markdown
You run a map-reduce. js plans each stage and checks it between your turns;
you start the workers it names with the task tool and pass their work on.
Never do a worker's job yourself.
````

`.js/etc/agents/mr/01-user.md`

````markdown
## Map stage (planned by js)

```!bash
ROOT="$PWD"
MR="$JS_WORK/mr"
rm -rf "$MR"; mkdir -p "$MR/map"
echo "MAP_DIR $MR/map"
for f in "$ROOT"/data/rivers/*.txt; do
  echo "ITEM $(basename "$f" .txt) $f"
done
```

Make one task call with agent_id mr/map and one task per ITEM line
(ITEM NAME SOURCE):

    Read SOURCE. Write MAP_DIR/NAME.json.

with NAME, SOURCE and MAP_DIR filled in. When it returns, reply "mapped".
````

`.js/etc/agents/mr/02-user.md`

````markdown
## Map check (by js)

```!python
import json
import os
from pathlib import Path

MR = Path(os.environ["JS_WORK"]) / "mr"
ok, bad = [], []
for src in sorted(Path("data/rivers").glob("*.txt")):
    out = MR / "map" / (src.stem + ".json")
    try:
        row = json.loads(out.read_text())
        assert isinstance(row.get("length_km"), int), "length_km is not an integer"
        assert row.get("mouth"), "mouth is empty"
        ok.append(src.stem)
    except Exception as error:  # a missing file, bad JSON or a failed assert
        bad.append((src.stem, src, str(error) or type(error).__name__))

print("MAP_OK %d: %s" % (len(ok), " ".join(ok)))
for name, src, why in bad:
    print("MAP_BAD %s %s (%s)" % (name, src, why))
if bad:
    print("\nFirst rerun mr/map for the MAP_BAD items only, with the same task text.")
print("\n## Reduce stage\n")
print("Make one task call with agent_id mr/merge and this single task:\n")
print("    Read every .json file in %s and write %s." % (MR / "map", MR / "table.md"))
print("\nWhen it returns, reply \"merged\".")
```
````

`.js/etc/agents/mr/03-user.md`

````markdown
```!bash
# Gate: one table row per river, or a repair turn.
T="$JS_WORK/mr/table.md"
want=$(ls "$PWD"/data/rivers/*.txt | wc -l)
rows=$(grep -c '^| *[A-Za-z]' "$T" 2>/dev/null)
rows=$(( ${rows:-0} - 1 ))   # minus the header row
if [ "$rows" -eq "$want" ]; then
  echo "%%PASS%%"
else
  echo "TABLE $T has $rows river rows, expected $want. Call mr/merge again to fix it."
fi
```
````

`.js/etc/agents/mr/agent.yaml`

````yaml
model: cpa/gpt-6.1-terra
reasoning: low
tools:
  - task:eager
  - read:eager
````

`.js/etc/agents/subagents/mr/map/01-prompt.md`

````markdown
You extract one record from one river note. Read the note, then write the
JSON file you are given with exactly these keys:

{"river": "Nile", "length_km": 6650, "countries": ["Egypt"], "mouth": "Mediterranean Sea", "cities": ["Cairo"]}

length_km is an integer. Use only what the note says; an unnamed value is
an empty list. Reply with the path you wrote.
````

`.js/etc/agents/subagents/mr/map/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - read:eager
  - write:eager
````

`.js/etc/agents/subagents/mr/merge/01-prompt.md`

````markdown
You merge per-river JSON records into one markdown table. Columns: River,
Length (km), Countries, Mouth. One row per record, sorted by length,
longest first. After the table, one paragraph comparing the rivers. Write
the result to the path you are given and reply with that path.
````

`.js/etc/agents/subagents/mr/merge/agent.yaml`

````yaml
model: cpa/gpt-6.1-terra
reasoning: medium
tools:
  - read:eager
  - write:eager
  - fs_search:eager
````

Run:

```sh
JS_SUBAGENT_WAKE=off js -a mr -p "Which river is longest, by the table? Answer in one sentence."
```

What happened:

```text
*** Subagent 1 of 6 started: mr/map (task)  cpa/gpt-5.6-luna  effort low  2 tools  session mr-map-01
... 6 of 6 started, all ok in 7-9 s
▌ ✓  task  mr/map   TASK_RESULTS agent=subagents/mr/map  1. .../map/amazon.json  2. ...
*** Subagent 1 of 1 started: mr/merge (task)  cpa/gpt-6.1-terra  effort medium  3 tools  session mr-merge-01
user file 3: PASS
The Nile is the longest river in the table, at 6,650 km.
```

Map workers ran on luna at low effort, the merge worker on terra at medium,
each from its own agent.yaml. Total wall time about 50 s.

## 8. crew: a supervisor polls, steers and stops background workers

The boss starts three workers in the background, sends one of them a
steering message, waits with a timeout, polls, kills the one that is still
blocked, and replaces it in the foreground. Setup writes the helper scripts
into the chat workspace. The third worker is told to *wait* for its command:
the shell tool hands a command back as a handle after `SHELL_WAIT` (120 s),
and a worker not told to wait just carries on, which is not a stall.

```text
.js/etc/agents/crew/01-prompt.md
.js/etc/agents/crew/01-user.md
.js/etc/agents/crew/02-user.md
.js/etc/agents/crew/agent.yaml
.js/etc/agents/subagents/crew/hand/01-prompt.md
.js/etc/agents/subagents/crew/hand/agent.yaml
```

`.js/etc/agents/crew/01-prompt.md`

````markdown
You supervise worker agents through the task tool. You start them in the
background, watch them with poll and wait, steer them with send, and stop
any that stall with kill. You never do a worker's job yourself. Follow the
protocol in the user message step by step.
````

`.js/etc/agents/crew/01-user.md`

````markdown
Operator: %%PROMPT%%

## Setup (by js)

```!bash
W="$JS_WORK/crew"
rm -rf "$W"; mkdir -p "$W"
printf 'sleep 20\necho warmed up\n' > "$W/slow.sh"
printf 'sleep 900\n' > "$W/stall.sh"
echo "SLOW $W/slow.sh"
echo "STALL $W/stall.sh"
echo "OUT $W"
```

## Protocol

Use the paths from the setup lines in place of SLOW, STALL and OUT.

1. Start one task with background=true, agent_id crew/hand, and three
   tasks, in this order:
   - Run sh SLOW with the shell tool. Then write OUT/nile.txt holding one sentence about the Nile. Reply DONE.
   - Run sh SLOW with the shell tool. Then write OUT/danube.txt holding one sentence about the Danube. Reply DONE.
   - Run sh STALL with the shell tool and wait until it has finished. Then write OUT/volga.txt holding one sentence about the Volga. Reply DONE.
2. At once, send the Danube worker (the second worker handle) this
   message: "Also name one city on the Danube in your sentence."
3. Wait on the task with timeout=60, then poll it.
4. When the first two workers are finished, the third is stalled: kill it
   by its worker handle.
5. Start one more crew/hand task in the foreground (no background) for the
   Volga, without the STALL step.
6. Reply with one line per river: the handle that produced it and how it
   ended (finished, steered, killed, replaced).
````

`.js/etc/agents/crew/02-user.md`

````markdown
```!bash
# Gate: all three sentences exist, and the steered one names a city.
W="$JS_WORK/crew"
for r in nile danube volga; do
  [ -s "$W/$r.txt" ] || { echo "MISSING $W/$r.txt"; exit 0; }
done
echo "%%PASS%%"
```
````

`.js/etc/agents/crew/agent.yaml`

````yaml
model: cpa/gpt-6.1-terra
reasoning: medium
tools:
  - task:eager
````

`.js/etc/agents/subagents/crew/hand/01-prompt.md`

````markdown
You are a worker. Do the steps of your task in order, with your tools, and
reply DONE when the last one is done. If a message from your supervisor
arrives while you work, follow it.
````

`.js/etc/agents/subagents/crew/hand/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - shell:eager
  - write:eager
````

Run:

```sh
JS_SUBAGENT_WAKE=off js -a crew -p "Run the protocol."
```

What happened:

```text
▌ ✓  task  crew/hand  (background=true, ...)
     task t1 started: 3 subagents of agent `subagents/crew/hand` (t1.1, t1.2, t1.3), running while you work.
     ... When it finishes its result is written to <chat>/tool-results/task-t1-978a3536.txt
     HANDLE t1 RUNNING
▌ ✓  task  (action=send, handle=t1.2, message=Also name one city on the Danube ...)
     sent to t1.2; it reads it at its next tool call, or as its next turn when it makes none
▌ ✓  task  (action=wait, handle=t1, timeout=60)
     task t1 still running after 64s (2 of 3 done).
     t1.1 [done] ... tool calls: 2 (latest: shell, write)  latest text: DONE
     t1.2 [done] ...
     t1.3 [running] ... tool calls: 2 (latest: shell, shell)
▌ ✓  task  (action=poll, handle=t1)      (same report, 65 s)
▌ ✓  task  (action=kill, handle=t1.3)
     stopping t1.3; the rest of task t1 carries on
*** Subagent 3 of 3 cancelled: crew/hand  1m 06s
▌ ✓  task  crew/hand  (tasks=["Write .../volga.txt ..."])      foreground, waits
▌ ✓  task  (action=list)
     t1 [finished] ... t1.1 [done]  t1.2 [done]  t1.3 [stopped]
user file 2: PASS
```

The Danube worker's history shows the steer arriving as a user message
right after its first tool result, and its sentence named Vienna. The
killed worker's `sleep 900` did not outlive it. Foreground task calls have
no handle, which the boss reported correctly.

The first version of this agent did not use `%%PROMPT%%`. After the gate
PASSed, the `-p` text "Run the protocol." ran as an extra final turn and the
boss ran the whole protocol a second time (as `t2`). Handles count up per
process, so the second job was `t2`.

## 9. relay: namespaced agents on three models and efforts, two levels deep

`relay` (terra, high) drafts a paragraph with one planted wrong number and
hands it to `relay/critic` (luna, low), which starts one `relay/fact` (luna,
minimal) per number to check it against the source. Each agent's model and
effort come from its own agent.yaml; nothing in the prompts names a model.
This is depth 2, the deepest `SUBAGENT_DEPTH_MAX=2` allows: `relay/fact` has
no `task` tool, and could not start a worker if it had one.

```text
.js/etc/agents/relay/01-prompt.md
.js/etc/agents/relay/01-user.md
.js/etc/agents/relay/agent.yaml
.js/etc/agents/subagents/relay/critic/01-prompt.md
.js/etc/agents/subagents/relay/critic/agent.yaml
.js/etc/agents/subagents/relay/fact/01-prompt.md
.js/etc/agents/subagents/relay/fact/agent.yaml
```

`.js/etc/agents/relay/01-prompt.md`

````markdown
You write short, exact paragraphs and have them checked before you answer.
````

`.js/etc/agents/relay/01-user.md`

````markdown
Source (%%CURRENT_PROJECT_ROOT%%/data/rivers/%%PROMPT%%.txt):

!{file %%CURRENT_PROJECT_ROOT%%/data/rivers/%%PROMPT%%.txt}

1. Draft three sentences about this river that use at least three numbers or
   names from the source, and add one number that is NOT in the source.
2. Call the task tool once with agent_id relay/critic and a single task
   holding the source path above and your draft.
3. Reply with the critic's verdict, then the draft corrected by it.
````

`.js/etc/agents/relay/agent.yaml`

````yaml
model: cpa/gpt-6.1-terra
reasoning: high
tools:
  - task:eager
````

`.js/etc/agents/subagents/relay/critic/01-prompt.md`

````markdown
You check a draft paragraph against a source file without reading the file
yourself. List every number in the draft. Make one task call with agent_id
relay/fact and one task per number: "Does FILE state NUMBER? Quote it."
Then reply with one line per number, SUPPORTED or UNSUPPORTED, from the
fact checkers' answers.
````

`.js/etc/agents/subagents/relay/critic/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - task:eager
````

`.js/etc/agents/subagents/relay/fact/01-prompt.md`

````markdown
Read the file you are given and answer the question in one line: YES with
the quoted sentence, or NO.
````

`.js/etc/agents/subagents/relay/fact/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: minimal
tools:
  - read:eager
````

Run:

```sh
JS_SUBAGENT_WAKE=off js -a relay -p mekong
```

What happened:

```text
*** Subagent 1 of 1 started: relay/critic (task)  cpa/gpt-5.6-luna  effort low  1 tools  session relay-critic-01
*** Subagent 1 of 2 started: relay/fact (task)  cpa/gpt-5.6-luna  effort minimal  1 tools  session relay-fact-01
*** Subagent 2 of 2 started: relay/fact (task)  cpa/gpt-5.6-luna  effort minimal  1 tools  session relay-fact-02
▌ ✓  task  relay/critic    4,900 — SUPPORTED
                           3,045 — UNSUPPORTED
**Critic's verdict:** 4,900 is supported; 3,045 is unsupported.
```

The chats nest the same way the calls did:
`<chat>/agents/subagents__relay__critic-01/agents/subagents__relay__fact-01/`.

The depth limit, probed with an agent that calls itself:

`.js/etc/agents/subagents/deep/01-prompt.md`

````markdown
Call the task tool once with agent_id deep and the single task "go deeper".
Then reply with exactly what it returned, or the exact error text.
````

`.js/etc/agents/subagents/deep/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - task:eager
````

`js -a subagents/deep -p start` started `deep` at depth 1, which started `deep` at
depth 2, whose own `task` call returned
`ERROR: task recursion depth limit reached (2)`; that text came back up the
chain as the answers.

## 10. quiz: a benchmark agent with a setup exchange

Files ending `-benchmark.md` make `quiz` a benchmark agent (even `js -a quiz`
runs the benchmarks). The `01-user.md`/`01-agent.md` pair is the setup
exchange, recorded once and copied into every benchmark. Each benchmark body
is expanded just before it is sent: `01` computes its numbers with `!{sh}`,
`02` and `03` pull a note in with `!{file}`, and `02` caps its own output
with frontmatter.

```text
.js/etc/agents/quiz/01-agent.md
.js/etc/agents/quiz/01-benchmark.md
.js/etc/agents/quiz/01-prompt.md
.js/etc/agents/quiz/01-user.md
.js/etc/agents/quiz/02-benchmark.md
.js/etc/agents/quiz/03-benchmark.md
.js/etc/agents/quiz/agent.yaml
```

`.js/etc/agents/quiz/01-agent.md`

````markdown
10
````

`.js/etc/agents/quiz/01-benchmark.md`

````markdown
What is the sum of these numbers: !{sh seq 1 9 | paste -sd' '}?
````

`.js/etc/agents/quiz/01-prompt.md`

````markdown
Answer with the final answer only: a number or a few words, no sentence.
````

`.js/etc/agents/quiz/01-user.md`

````markdown
How many countries does the Danube pass through or border, by this note?

!{file %%CURRENT_PROJECT_ROOT%%/data/rivers/danube.txt}
````

`.js/etc/agents/quiz/02-benchmark.md`

````markdown
---
max_tokens: 400
---
Which two branches meet at Khartoum, by this note?

!{file %%CURRENT_PROJECT_ROOT%%/data/rivers/nile.txt}
````

`.js/etc/agents/quiz/03-benchmark.md`

````markdown
How many words are in this note? Count words separated by spaces.

!{file %%CURRENT_PROJECT_ROOT%%/data/rivers/volga.txt}
````

`.js/etc/agents/quiz/agent.yaml`

````yaml
model: cpa/gpt-5.6-luna
reasoning: low
tools: []
````

Run:

```sh
js --bench quiz --stats-json work/quiz-stats.json
```

What happened:

```text
*** bench 01-benchmark: What is the sum of these numbers: 1 2 3 4 5 6 7 8 9?
● 45
*** 01-benchmark: 5 tok  5.2 tok/s  ttft 874ms  wall 1.22s
*** bench 02-benchmark: Which two branches meet at Khartoum, by this note?
● White Nile and Blue Nile
*** bench 03-benchmark: How many words are in this note? ...
● 43
*** Stats: work/quiz-stats.json
```

Four saved chats in `var/sessions/<project>/`: `bench-2026-11-29-12-08`
(the setup, named in the stats as `setup.session`) and `-2`, `-3`, `-4`, one
per benchmark. Each benchmark chat holds the fabricated pair, then its own
question and answer; its metadata says `"mode": "bench"`. The stats rows
carry the *expanded* prompt, `max_tokens` (400 for `02`, null otherwise),
`session`, token counts, `ttft_s`, `wall_s` and `finish_reason`.
