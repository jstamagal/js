# Found along the way

Things agents turned up on 2026-11-29 that are not part of any spec above. None fixed unless it says so.

## js

- **One test uses every core.** `pyproject.toml` adds `-n logical` to every pytest run, so a single test starts 32 workers. Pass `-n0` for focused runs.
- **`--list-logins --json` prints raw API keys** under the default `PARANOID_MODE off`.
- **`send` to a finished subagent fails** with `Not a session name: 'session.jsonl'`. Works: `run` with `session_id`.
- **`--last` can resume a subagent run**; every worker run updates its agent's latest-session record.
- **A session file with the same assistant message saved 25 times** (`defaultagent-15` of this chat).
- **A failed `-m anthropic/...` run prints a Continue line with the default model**, not the one asked for.
- **envctx:** scrubbing turns `/home/u2/x` into `~2/x`; all checkouts share one built binary, rebuilt only when the source is newer.
- **`/persona` cuts the prompt at a hardcoded 2048 characters.**
- **Subagent session numbers restart inside each parent**, so `defaultagent-01` names many runs (addressed by the run path on `integration`).
- **A subagent cannot outlive its REPL** (see `04-subagents.md`).
- **Docs that contradict the code:** long lists per area are in the reports of the eight skill workers, in this chat's `tool-results/task-t4-*.txt` and `task-t5-*.txt` under `~/.js/sessions/-home-ronald-rump-js/repl-2026-11-29-11-19/`.

## The owner's agents (from the catalog run on a copy: 157 agents, 64 unhealthy)

- 7 empty directories: bitchtea, blank, dwell, launcher, rewriter, rubric, testagent.
- 14 whose prompt is in a file js never reads (prompt files must be named `*prompt.md`): ai-ape, og, wildgorilla, load-bearinmg, apecode, brundlefly, brundlefly2, sad, warm, the five troop-*.
- 15 pinning a model that does not resolve (`openai-codex/...`, `cpa/luna:latest`, `cpa/sol:latest`, `cpa/ag/gemini-4-neon`, providers not logged in).
- 31 listing a tool that does not exist: `ast_search` in 23, `bowser_probe` (typo) in 2, `execute` in the meta agents.
- `vid2txt`: its recovery steps put `%%CURRENT_SESSION%%` inside backticks, so the model sees the raw placeholder; and `-p "thanks pal"` is sent as a third turn because no user file uses `%%PROMPT%%`.

## The machine

- **Touch over Moonlight (darkstar, the Yoga, to Sunshine on yoda).** The Yoga's touchscreen works (darkstar sees the taps). Nothing arrives on yoda: no touch, no mouse events, while the keyboard does. Moonlight (`moonlight-qt 6.2.0` on Hyprland, native Wayland, `abstouchmode=true`) is dropping them. Its code ignores any touch its input library does not report as a direct touchscreen (`app/streaming/input/input.cpp`, `handleTouchFingerEvent`); that is the suspect, not proven. One harmless change was made on yoda: `touch { map-to-output "Virtual-1" }` in `~/.config/niri/yoda/headless.kdl`.
- **Web links** opened in the ChatGPT app; the default browser is now Google Chrome.
- **`~/.js/JS.md`** was a link to `~/.forge/AGENTS.md`; it is now its own file with the same text.
- Installed while looking for a paint program: `rnote`, `kolourpaint`; cloned `~/Repos/jspaint`.
