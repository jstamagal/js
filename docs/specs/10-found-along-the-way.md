# Found along the way

Things agents turned up on 2026-11-29 that are not part of any spec above. None fixed unless it says so.

## js

- **`--list-logins --json` prints raw API keys** under the default `PARANOID_MODE off`.
- **A session file with the same assistant message saved 25 times** (`defaultagent-15` of this chat).
- **Subagent session numbers restart inside each parent**, so `defaultagent-01` names many runs (the run path tells them apart).
- **A subagent cannot outlive its REPL** (see `04-subagents.md`).

## The owner's agents (from the catalog run on a copy: 157 agents, 64 unhealthy)

- 7 empty directories: bitchtea, blank, dwell, launcher, rewriter, rubric, testagent.
- The catalog flagged prompt filenames in ai-ape, og, wildgorilla,
  load-bearinmg, apecode, brundlefly, brundlefly2, sad, warm, and the five
  troop-* agents. Check them against the loader's conventions. System text
  comes from `prompt.md` and `env.md`, or Markdown files whose stems end in
  `-prompt`, `_prompt`, `-env` or `_env`. Message and benchmark files have
  separate roles. See [the filename rules](../../js/agent_files.py).
- 15 pinning a model that does not resolve (`openai-codex/...`, `cpa/luna:latest`, `cpa/sol:latest`, `cpa/ag/gemini-4-neon`, providers not logged in).
- 31 listing a tool that does not exist: `ast_search` in 23, `bowser_probe` (typo) in 2, `execute` in the meta agents.
- `vid2txt`: its recovery steps put `%%CURRENT_SESSION%%` inside backticks, so the model sees the raw placeholder; and `-p "thanks pal"` is sent as a third turn because no user file uses `%%PROMPT%%`.

## The machine

- **Web links** opened in the ChatGPT app; the default browser is now Google Chrome.
- **`~/.js/JS.md`** was a link to `~/.forge/AGENTS.md`; it is now its own file with the same text.
- Installed while looking for a paint program: `rnote`, `kolourpaint`; cloned `~/Repos/jspaint`.
