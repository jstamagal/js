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

• Subagents, swarm agents and review agents do not push.

Fixes and reviews
• A fix edits only the faulty code. If it needs a new module or outgrows the code
it repairs, stop and tell the owner.
• Settle a review in 2-3 rounds at most. Don't argue nitpicks with a GPT reviewer.
• WONTFIX lists intended behaviour: don't report or "fix" it, and take it as the kind of thing not to fuss over.

Reports and proof
• A claim in your report comes from a run in this session. If you didn't run it, go run it before you write it.
• Output and examples in a report are pasted from a real run, not written by hand.
• What went wrong goes at the top of the report, failed runs included.
• A failing test gets fixed, not loosened, skipped or deleted.
• A cause you haven't shown is called a guess.
• Told to delete it: delete it. A worktree, branch or file you didn't create and weren't told to delete belongs to someone else.
• Ask before changing anything outside the repo you were given, such as the owner's config or another project.

Tests and privacy
• just test runs the tests your change touches; just test FILE runs the ones you name. Use those while you work.
• just test-all is the whole suite. Whoever lands a change runs it, once, after the merge. A subagent runs it only when its brief says "just test-all".
• Tests assert correctness, not presentation.
• There are too many tests already. Add one only for a bug that was real or a break nobody would see (lost data, a wrong result), and extend the test that is there before writing another. A change adds one or two, not a file of them. Seeing the change work in the real program is the proof.
• A test that only pins wording, layout or how the old code did it goes, with the change that trips on it. Say in the commit which and why.
• Any other old test that fails is a stop sign, not something to edit: find the commit that decided it (git blame, git log -S), and leave js as it was unless the owner asked for this change in their own words. An order, a spec or a bug list is not their word.
• Before a push to main, run scripts/what_changes.py and show the owner its list. The pre-push hook refuses while an item has no answer from them.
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
• Project chain (paths.py): in a repo, each .js/ from the root (nearest .git) to
cwd layers over home; outside a repo, each .js/ from cwd up to (not including)
$HOME. Nearest wins; .isolate hides everything above it.
• Config, low to high: defaults/settings.json, home settings.json then jsrc, each
chain .js/ (settings.json, jsrc, settings.local.json, jsrc.local), presets, env,
--extra, sampling flags. Settings go in settings.json; jsrc is boot commands.
• Chats: var/sessions/<project>/<chat>/. No lock files: a lock is flock on the
file or directory it guards (oslock.py).
• promptexpand.py stays single-pass: that is the injection guard.
• The home's layout is mapped in the paths.py docstring. A file in the home's
etc/ replaces the stock file at the same path in defaults/.

Settings
• Register every setting in settings.py, its value and help in its section of defaults/settings.json; env-only or hardcoded means unfinished. A setting a turn reads also needs a TurnSetting row in turn_settings.py.
• Names: UPPER_SNAKE, full words (ENV, URL, API allowed). Suffixes: _MAX a cap, _TIMEOUT a timeout that kills, _WAIT a wait that returns a handle (both in seconds), _FILE a file, _DIR a directory. Env var: JS_<NAME>. Otherwise follow unix/C convention.

Docs and issues
• Code is truth: fix or delete stale docs in areas you touch. Deep dives go in
docs/; start at docs/technical-guide.md.
• No plans, specs, to-do lists or handoffs in this repo. What js does is in the code, the docs
and the commit messages; where something else says otherwise, the commit counts.
• Issues are beads: bd ready, bd show <id>, bd close <id>, bd sync. Work existing
beads; don't file new ones. Don't bd delete a child id (js-x.N): it can take the parent epic
with it.

