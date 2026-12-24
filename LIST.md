# What is left, in order

The notes named in brackets are in /home/ronald_rump/.js/home/defaultagent/deslop/jobs/

1. /rewind, /say, /echo, /xecho, hooks with patterns and { } (rewind.md)
2. The bugs from the review below: all but the cut-off reply (goes with 3) and read/patch (wait for the file tools). In the same job its "Can be deleted" and "Wrong text".
3. Error handling: retry, switch or stop, Hermes' phrase list with credit; IMAGE_MODEL fallback; the cut-off reply lost at turn_call.py:275 (retry.md)
4. grok_search works on grok-4.7-build-fast. Left: offer it only when a login's model list has the Grok model, looked up as each chat starts and never remembered; when it is not offered, the start banner says so once: "grok_search disabled: no login lists grok-4.7-build-fast". An answer made without searching is an error that says so. An error names the broken part: the proxy, the Grok login on it, or the model. Any login with a Grok model that can search will do, not only one named cpa. Find out first: does the proxy drop Grok from its list when the Grok login expires?
5. Top and bottom bar: no solid navy, quiet like the rest of the screen; the teal agent line goes away by itself; terminal title is the chat's title. The owner has a second complaint about the bar still to say. Mock first.
6. js and the REPL taken apart
7. Decided by the owner: Pi's read, write and edit replace js's read, write and patch, in Rust. Being built and measured by another agent outside the repo; land it when its numbers are in. The read and patch bugs below go away with it. js is to end up all Rust, after it is pared down.
   After it: fetch and browse become one fetch: plain first, a real browser when the page comes back empty or blocked or the model asks for it. browser_probe stays and takes the screenshots.
   Names and texts, in the same go: patch becomes edit; docs_search becomes context7, with a short text that says when to use it; grok_search's text names the moments to use it unasked, not only when the user says "grok"; terminal_session and terminal_snapshot become ptyd. Before, week of Dec 18: docs_search used in 17% of the chats that had it, grok_search in 15%. Count again a week after.
8. Kernel and toolbox: rewrite, pictures first (kernel.md), or out; the owner decides
9. Trash: gomi behind rm (trash.md)
10. --cap and --leg (cap.md)
11. Cleanup of 18 areas (cleanup.md), messages, comments (comments.md)
12. JS Mark for both boxes; Antigravity subagents through agy

Waiting on the owner
- Cooldown for fallbacks: wanted or not
- New js on yoda; the push
- TYPESAFE_API_KEY here, for the opinionated-code scoring
- His defaultagent, then it becomes the stock one
- Mocks from Neon, Astra and Opus

# From the review of the 20 most-patched functions

Eight agents read the functions and their fix history on 2026-12-23. Every bug below was rerun on 55702fcd on 2026-12-24 and still happens; line numbers are from that commit. Nothing here has been fixed. A fix marked "untried" is a proposal.

Most of these are a second copy of logic that missed a fix made to the first.

Bugs, most likely to be met first
- [ ] terminal_session stop and a hook's timeout leave programs running. `timeout 15 sleep 15` was still alive after both. They kill the process group only (toolkit/terminal.py:160, hookexec.py:83 and :153). shell got the fix in 669f5127: `_signal_tree` (capped_process.py:315) kills the whole session. Share that one. Untried.
- [ ] A line typed to a finished subagent in its window runs outside the task tree: `list` says done, `kill` says nothing to stop, `send` starts a job that fails with "worker session is already running". The window keeps its own `resume` (toolkit/subagents.py:627) beside `_resumed` (:1080). Send typed lines through `_resumed`. Untried; mind unsaved chats and the slot limit.
- [ ] After /model in a subagent's window the request still sends the launch effort, while the chat record and the tree say the new one (`reasoning_effort_override`, toolkit/subagents.py:597, observer.py:129 and :211).
- [ ] A swarm agent hangs when its own subagent calls `ask`: the question stays unread until a cancel. `_until_done_or_told` (toolkit/subagents.py:1224) takes depth 0 to mean the main agent, and a swarm agent is depth 0 too. Testing `_results_come_back(context)` there is untried; the swarm would then also have to hand over `task_jobs.completion_notes`.
- [ ] `js --compact` on a chat open in another js ignores the lock, and that js's next save fails with ESTALE. cli.py:244 has its own copy of `conversation.compact_and_say` (:252). Call that one, take the lock first, refuse with `CHAT_OPEN_ELSEWHERE`. Untried.
- [ ] A cut-off reply is lost when the resend with a larger cap is rate-limited until retries end. turn_call.py:275 keeps the reply only for errors that are not retryable; the `delay is None` case (:288) should return it too. Untried.
- [ ] A message sent mid-turn over ACP is saved without `steered`, so it counts as the start of a turn and compaction takes it for the request (acp_turn.py:242). Set the mark once in `runtime._take_steer` (:521). Untried; no compaction was run to see the damage.
- [ ] Settings files can pick the wrong provider, silently. Home `MODEL: alpha/m` with a project `PROVIDER: beta`, or a project `BASE_URL` and `API_KEY`, still goes to alpha. Home `BASE_URL` with a project `PROVIDER: beta` sends beta's key to the home URL. `-m` and `/set` are right, because they go through `routing.resolve`; files use a second rule, `one_layer` (setting_layers.py:259). One `Ask` per settings layer would replace it. Low priority: it needs a project settings file, env or --extra. Untried.
- [ ] With $HOME itself on PATH, the jailed shell can list the home (73 entries against 2) (jail.py:558).

Do not fix these in place; the file tools below may replace the code
- [ ] `read` gives 25 KB of a long file and then points at a temp copy, because its 2,000-line page is larger than the 50 KB a result may carry (toolkit/fs.py:387). `pi_read` pages correctly.
- [ ] `patch` refuses a file with a form feed or U+2028 (toolkit/patch.py:327). `read` takes any file named .png for an image (toolkit/fs.py:147).

Fixed since the review: idle compaction no longer reports a skip twice.

Can be deleted
- [ ] The repeat-search memo in `fs_search` and `**rg_flags`: it saves about 1.5 ms and sends the whole result again. `_stat_stamp`, `search_cache`, `invalidate_search_cache`, SEARCH_DEDUPLICATE. Keep `ToolContext.changed`.
- [ ] `handler_factory` (screen.py:816), `configure` (swarm_run.py:297, :639): only tests pass them. `KeysPane.shown` (screen.py:1208): nothing reads it.
- [ ] `last_incomplete_reason`, `compacted_during_turn`, `tokens_until_compaction` on ToolContext: written, read only by tests.
- [ ] The `sampling` argument the REPL passes to a turn (repl.py:753, :1367): the turn works out the same values. The sampling settings and flags stay.
- [ ] The line-by-line read tracking behind FILE_REQUIRE_READ, off by default. Keep `changed_since_read`: it is what stops one agent overwriting another's change.
- `ToolContext.subagent_worker`: only tests set it, in place of a real run. The plan that needed it is deleted.

Wrong text
- [ ] SEARCH_DEDUPLICATE's help says a repeat returns a short note. It returns everything.
- [ ] shell-and-net.md:139 in the js-tools skill says browse is not jailed. It is.
- [ ] settings_ui.json says a deleted example tool comes back. Since 549f0c64 it does not.

Tool changes under discussion
- read, write, edit: a Rust version matching Pi 1.11.0 is written and compared, not yet in the repo. Code: ~/Projects/pi-files, comparison in its parity/ (unpack cases/*.json.zst into parity/, build with cargo build --release, then bash all.sh NAME...). Run again from there on 2026-12-24 with the same result.
  - Result, 2026-12-24: 49,353 calls through real Pi 1.11.0 and the Rust program, replies and saved files compared. 12 differ: 11 are image contents, which the Rust version only names, and one is /proc/cpuinfo, which changes by itself.
  - Edits of one file started together wait for each other, as in Pi: 0 of 1,200 lost.
  - Milliseconds on a 1,375-line file, js now / Pi / Rust inside a process / Rust started for each call: whole read 0.67 / 0.41 / 0.04 / 0.53, exact edit 0.47 / 0.58 / 0.42 / 0.58, loose edit 2.78 / 1.42 / 0.46 / 0.73, write 0.45 / 0.39 / 0.38 / 0.55.
  - Not in it: opening and resizing images, the diff Pi shows on screen, js's jail and its check for files changed since they were read.
  - icu_normalizer is locked to 2.3.0 (Unicode 17, as in Node 26.15); 2.4 differs from Pi on 71 characters.
- js's own Pi tools, same calls: `pi_read` and `pi_write` behave as Pi 1.7.0 does, apart from error wording. `pi_edit` has not since 9018348d, which made it follow `patch`: Pi rewrites the lines of a loose match in plain quotes and dashes, js keeps the file's own. 1.11.0 also takes file names exactly as written, a leading @ included.
- What Pi's tools lack and js has: refusing to overwrite a file changed since it was read, PDFs, notebooks, refusing binaries, refusing to edit invalid UTF-8 (Pi damages it), skills offered by path, files re-attached after compaction.
- Speed is not a reason for Rust: a read or an edit takes 0.3 to 0.5 ms in Python now, about what starting a process costs.
- fetch and browse could be one tool. browser_probe tests pages rather than reading them; browse's screenshots duplicate it.
- js-term and js-sessions: copy the built programs to tools/bin and find them with `resolve_binary`. terminal.py:45 and session_binary.py:33 name rust/target/release instead. Every installed release shares one tools/bin, so an older js would get newer programs.

Waiting on the owner, added
- Kernel and toolbox: item 8 says rewrite; taking the kernel out has also come up. If it goes, does the toolbox go with it?
- edit: decided, Pi's. Open: does js keep refusing to overwrite a file that changed since it was read? Pi does not have it.
