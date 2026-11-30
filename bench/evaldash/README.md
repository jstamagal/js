# Eval dashboard

An instrument panel for the eval rig: it shows a run as it happens (the
terminal's screen, the keys being pressed, gauges for latency, frames, output,
CPU and event-loop lag, the conditions as dials, a latency strip chart, the
actions, the results table and the scorecard), replays a finished run at any
speed, and renders a run to an mp4 with no one at a screen.

![the dashboard on the sample run](screenshot.png)

```
just evaldash RUN_DIR                  # follow a run; prints http://127.0.0.1:8790/
just evaldash                          # a sample run, written live into results/
just evaldash --host 0.0.0.0 RUN_DIR   # watch from another machine
just evaldash-video RUN_DIR            # RUN_DIR/dashboard.mp4 at real speed; prints path and URL
just evaldash-video RUN_DIR --speed 4 --serve   # 4x, then serve it at /video.mp4
```

It only reads what the eval terminal and the rig write. The server polls the
run's files every 100 ms at nice 19 (`--cpus 0-3` keeps it to those CPUs);
the browser showing it is best on a machine or cores the run is not measured
on. The video export is heavy and refuses a run that has not ended
(`--partial` overrides).

## Panels

| panel | shows |
|---|---|
| header | run id, LIVE / REPLAY / RUN ENDED, run clock, cell and action counts, progress (results in / cells × actions), the replay controls and the video link once one exists |
| Terminal | the latest grid dump of the cell (scaled to fit its cols × rows), or the latest screenshot |
| Live | key-to-frame latency of the last key on a big gauge, with the cell's running median and 95th percentile as markers and numbers; frames per second; bytes per second read from js; js main-thread CPU; event-loop lag (greyed "not reported" until the rig sends it) |
| Conditions | one rotary selector per condition axis (cores, CPU quota, disk throttle, renderer, terminal size, conversation length, load), its detents the axis values of the run, the pointer on this cell's |
| Keys | an on-screen keyboard that lights each injected key, modifiers of a chord lit amber with it; the last chord in big keycaps with the action it belongs to; a trail of recent keys, slow ones red |
| Latency over time | every key's latency (sqrt scale), the running p50 and p95, the 16.7 ms frame line and the slow line; action spans shaded and labelled, ⚑ on spans with a slow key; slow keys red with a flag and their ms; cell boundaries. Window 30 s, 2 min or the whole run |
| Actions | this cell's actions: done with their p95 and slow count, the running one highlighted, the rest pending |
| Results | p95 per cell and action, filling in as results arrive: green under a frame, amber under the slow line, red over it |
| Scorecard | the rig's overall mark and a mark per group, provisional until the run ends |
| closing frame | at the run's end: the overall score, the group marks, keys, median, p95, slow keys, cells, duration |

Replay: **Replay** plays the run from the start at the chosen speed; the
slider seeks; space plays and pauses; **Live** goes back to following.

## Files

- `adapter.py`: the only code that knows the terminal's and the rig's
  formats. Its docstring is the format the dashboard assumes; when the real
  ones are published, the changes go here.
- `serve.py`: the server. `/events` streams normalized events (server-sent
  events, resumable by id), `/api/events` returns them all, `/files/…` serves
  files from inside the run, `/video.mp4` the exported video.
- `export.py`: the video. Headless Chromium draws the page in export mode one
  frame at a time (run time = video time × speed), ffmpeg encodes them, and
  the scorecard is held at the end.
- `sample.py`: a made-up run in the assumed shape, used by the tests and by
  `just evaldash` with no run.
- `static/`: the page, plain HTML, CSS and JavaScript with no build step and
  nothing fetched from the network.
- `results/`: sample runs (not tracked).

## Assumed run layout

```
RUN_DIR/rig.jsonl                    the rig: run plan, cells, actions, samples, results, score
RUN_DIR/cells/<cell>/timeline.jsonl  the eval terminal, one per cell
RUN_DIR/cells/<cell>/screens/*       grid dumps (.txt) and screenshots (.png)
RUN_DIR/dashboard.mp4                the exported video
```

Every record is a JSON line with `t_ns` (CLOCK_MONOTONIC nanoseconds shared by
the terminal and the rig) and `ev`; `adapter.py` lists each record. Key-to-frame
latency is worked out from the timeline: from a `key` record to the first
`commit` after a `pty_read` that follows the key.
