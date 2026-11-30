# The js benchmark

**State:** defined in conversation. One proof file works. The real thing is not built. A coder was left building an earlier, feature-level version (branch `jsmark`, worktree `~/.js/worktrees/js-jsmark`); it does not match this page.

## What it is

Every single thing js can do gets its own number. Not features: **every individual function.** js is 220 Python files and 4,226 functions (counted 2026-11-29). A tool such as `read` is the top of one stack of them.

Each number is a hill-climb target: an agent changes code, measures that one number, keeps the change if it improved. So each must be narrow (change that thing and it moves a lot), fast (seconds), steady, and impossible to raise by breaking the feature.

## Marks

Modelled on PassMark. A CPU Mark is not measured; it is a set of separate tests (integer math, compression, encryption ...) combined by a formula. Same here:

- **A test** is one function or one configuration, with its own number.
- **A mark** is a group of related tests combined: Tool Mark, REPL Mark, Agent Mark. Names for the rest come after the benchmark exists.
- **The overall score** combines the marks.

A mark is also a target ("speed up tools as a whole"), so it must not be cheatable by making one test absurdly fast:

- every test has a weight, its share of the mark; weights come from how much the thing is actually used (js records every tool call in the owner's sessions);
- combine with a geometric or harmonic mean, not a plain average (50 equal tests, one made 100x faster: plain average triples, geometric +10%, harmonic +2%);
- cap each test's gain;
- a test that returns the wrong result scores zero and voids its mark.

## Tool Mark, concretely

For each tool, every flag in every configuration, generated from the tool's schema. `read` has six parameters; that gives range (none, lines, bytes, both) x line numbers (on, off) x file kind (text, long lines, one line, PDF, image, notebook, missing) = 56 configurations, each at 1 byte, 1 KB and 1 MB, each call arriving as a streamed OpenAI-style tool call, 5 to 10 runs each.

## The proof that this is easy

`~/.local/bin/bench_read.py`: one Python file, 130 lines. Run `python3 ~/.local/bin/bench_read.py`. It calls js's real `read`, prints microseconds beside all 168 cells and a total score. First run found:

| What | Cost |
|---|---|
| any PDF, even 1 byte | about 3,900 uS (js starts `pdftotext` every time) |
| a 1 MB PDF | about 300,000 uS |
| a path that does not exist | about 1,450 uS, 25x a normal read |
| first 10 lines of a 1 MB text file | about 3,400 uS, 3x a byte range on the same file |

## How the real thing gets built

1. **One case format**, defined once: set up real inputs, call the function, check the result. The shape of `bench_read.py`, shrunk to one function.
2. **Agents write the cases, one agent per file**, each with one fixed job: "write cases for every function in `js/paths.py`, in this format". Hand-writing inputs for 4,226 functions is nothing for agents.
3. **One runner**: finds every case, runs each many times, prints microseconds per function, rolls up the marks.
4. **A completeness check**: every function has a case or is on a short list with the reason.
5. **One thing the owner runs.** There will be scripts underneath; he never sees, finds or runs them.

## Conditions that can be dialed

One core or a slowed core; a throttled disk; software rendering; a huge conversation; js hammered by many agents. What a keypress feels like while js is hammered is how slowness is actually felt.

## The eval terminal

Built 2026-11-29: a patched foot in `~/Repos/foot`, branch `eval-terminal`, binary `~/Repos/foot/build-eval/foot`, command `eval-terminal` (its `--help` is the manual), interface in `~/Repos/foot/EVAL-TERMINAL.md`. It runs a program headless, takes real key events from an agent, and records a nanosecond timeline from key in to frame committed. Three commands from nothing to a key's latency: `eval-terminal start`, `eval-terminal key a`, `eval-terminal latency`. Instrumentation overhead measured at about 0.04%.

Wanted and not built: the interface **in the terminal itself**: a little keyboard lighting each key pressed, dials and gauges. What exists instead is a web dashboard (branch `eval-dashboard`, `bench/evaldash/`) built on a made-up sample run; it can render a run to an mp4.

## Proof for the owner

An agent runs the benchmark and hands back the score and a link to a video.

## Removed

`just harnessbench` / `bench/harness` is deleted (branch `remove-harnessbench`). Do not rebuild on it or refer to it.
