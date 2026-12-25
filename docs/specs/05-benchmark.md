# The js benchmark

**State:** built in part, as JS Mark (`bench/jsmark`, `just jsmark`). [jsmark.md](../jsmark.md) is its definition: the marks, the cases, the weights and the formula. This page keeps what that does not do: a number for every single function, the conditions below, and a display in the terminal itself.

## What it is

Every single thing js can do gets its own number. Not features: **every individual function.** js is 220 Python files and 4,226 functions (counted 2026-11-29). A tool such as `read` is the top of one stack of them.

Each number is a hill-climb target: an agent changes code, measures that one number, keeps the change if it improved. So each must be narrow (change that thing and it moves a lot), fast (seconds), steady, and impossible to raise by breaking the feature.

## How a number for every function gets built

1. **One case format**, defined once: set up real inputs, call the function, check the result.
2. **Agents write the cases, one agent per file**, each with one fixed job: "write cases for every function in `js/paths.py`, in this format". Hand-writing inputs for 4,226 functions is nothing for agents.
3. **One runner**: finds every case, runs each many times, prints microseconds per function, rolls up the marks.
4. **A completeness check**: every function has a case or is on a short list with the reason.
5. **One thing the owner runs.** There will be scripts underneath; he never sees, finds or runs them.

## Conditions that can be dialed

One core or a slowed core; a throttled disk; software rendering. REPL Mark already runs idle, hammered by many agents, and deep in a huge conversation: what a keypress feels like while js is hammered is how slowness is actually felt.

## The eval terminal

Built 2026-11-29: a patched foot in `~/Repos/foot`, branch `eval-terminal`, binary `~/Repos/foot/build-eval/foot`, command `eval-terminal` (its `--help` is the manual), interface in `~/Repos/foot/EVAL-TERMINAL.md`. It runs a program headless, takes real key events from an agent, and records a nanosecond timeline from key in to frame committed. Three commands from nothing to a key's latency: `eval-terminal start`, `eval-terminal key a`, `eval-terminal latency`. Instrumentation overhead measured at about 0.04%.

Wanted and not built: the interface **in the terminal itself**: a little keyboard lighting each key pressed, dials and gauges. What exists instead is a web dashboard (`bench/evaldash/`); it can render a run to an mp4.

## Proof for the owner

An agent runs the benchmark and hands back the score and a link to a video.
