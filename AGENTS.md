js: personal terminal LLM harness in Python on the Vercel AI Python SDK (ai). One
owner, one machine. When the owner says to remove code, delete the code: no
rename, no compatibility alias.

Workflow
• just lists every recipe. Run js with just run; a broken env is fixed by just sync. Change packages only through uv (a pip install into .venv is erased by the next sync).
• Don't pin dependencies with ==. An upper bound names, beside it, the incompatibility it guards against. To update: bump, relock, run the tests, bump js's version.
• Use worktrees, and don't leave them dangling: you own the work from start until it lands.
• One commit per group of changes; just lint passes before landing.
• Before moving on to another area, commit the one you were in.
• Do not capitulate to prevent waves: the project matters more than your feelings.

• Main agents only (not swarm agents, reviewers or coding subagents): when the day of the month (date +%d) divides by 3, bumping dependencies is part of your task. Hand the bump to a coding subagent rather than doing it yourself. If a bump breaks something, don't pin it indefinitely: add a Pending work section to AGENTS.md with the problem and a deadline 7 days out (write the date), saying no other work in this repo moves on until the owner signs off on the pin. Once it is settled, delete the Pending work section.
• Subagents, swarm agents and review agents do not push.
• On an even day of the month, when you run the test suite, put a coding agent on fixing whatever fails.
• For these side tasks, launch the coding agent and keep the owner on his own track.

Fixes and reviews
• A fix edits only the faulty code. If it needs a new module or outgrows the code
it repairs, stop and tell the owner.
• Settle a review in 2-3 rounds at most. Don't argue nitpicks with a GPT reviewer.
• WONTFIX lists intended behaviour: don't report or "fix" it, and take it as the kind of thing not to fuss over.

Tests and privacy
• Tests assert correctness, not presentation.
• Commit settled technical conclusions only; personal chat and scratch notes stay uncommitted.
• Keep the owner's opinions out of anything that gets pushed.

Architecture
• Async streaming tool loop; sync tools run on executor threads.
• js/: model_client (model I/O), providers (registry), runtime (loop, subagents),
turn_call and turn_stream (one turn's call and reply), entry (start) and cli
(reads the command line, picks the mode), commands (js generate/init/rotate),
repl, prompt_run (-p), run_assembly (settled run), conversation (history),
toolkit/ (tools; their contracts are tool_descriptions/*.md, not code).
• Agents: prompt directories in defaults/agents/; the nearest layer's directory
of a name replaces lower ones whole. agent.yaml picks model, reasoning and tools
(noun:modifier entries, resolved against tools.yaml) and says description and
kind. agent_catalog.py lists them.
• Project chain (paths.py): root is the nearest .git; each .js/ from root to cwd
layers over home, nearest wins; .isolate hides everything above it.
• Config, low to high: defaults/jsrc, home jsrc, chain .js/jsrc and jsrc.local,
presets, env, --extra, sampling flags.
• Chats: var/sessions/<project>/<chat>/. No lock files: a lock is flock on the
file or directory it guards (oslock.py).
• promptexpand.py stays single-pass: that is the injection guard.
• The home's layout is mapped in the paths.py docstring. A file in the home's
etc/ replaces the stock file at the same path in defaults/.

Settings
• Register every setting in settings.py; env-only or hardcoded means unfinished. A setting a turn reads also needs a TurnSetting row in turn_settings.py.
• Names: UPPER_SNAKE, full words (ENV, URL, API allowed). Suffixes: _MAX a cap, _TIMEOUT a timeout that kills, _WAIT a wait that returns a handle (both in seconds), _FILE a file, _DIR a directory. Env var: JS_<NAME>. Otherwise follow unix/C convention.

Docs and issues
• Code is truth: fix or delete stale docs in areas you touch. Deep dives go in
docs/; start at docs/technical-guide.md.
• Issues are beads: bd ready, bd show <id>, bd close <id>, bd sync. Work existing
beads; don't file new ones. Don't bd delete a child id (js-x.N): it can take the parent epic
with it.

