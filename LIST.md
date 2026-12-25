# What is left in js

The only list. One line is one job, and the line goes when the job has landed.

## Being built tonight

- **Hooks:** an `on` handler can wait for certain words and run several commands. New with it: `/say`, `/echo`, `/xecho`. `l-hooks`
- **`/rewind`:** take the chat back a message, or only the last tool call. `l-rewind`
- **When a model fails:** js reads what the server said, then tries again, takes the next model, or stops. `l-errors`
- **Grok search:** offered only when one of your logins can do it. `docs_search` becomes `context7`. `l-grok`
- **File tools:** Pi's `read`, `write` and `edit`, in Rust, replace js's own. `l-files`
- **One web tool:** `fetch` also opens a real browser when a page needs one; `browse` goes. `l-fetch`
- **`ptyd`:** one tool for programs that keep running in a terminal, in place of two. `l-ptyd`
- **Long jobs:** `--cap` tells the agent how much time or how many tokens it has left; `--leg` keeps every request under a size. `l-cap`
- **js in the browser:** `js web`, for your own machine or the home network, without a login. `l-web`
- **Kernel:** the Python session agents work in, taken out and written new. It shows the model pictures. `l-kernel`
- **Esc and Ctrl-C:** exactly as in Claude Code. `l-esc`
- **Settings files:** one typing mistake costs that one entry, not the whole file. `l-settings`
- **Keys:** a key only goes to the server it was given for, whichever file names it. `l-route`
- **`/fset`:** one format for each kind of line, such as every error, not one for each sentence. `l-shapes`
- **Right numbers:** tokens, speed, cost and time are what they say. `l-numbers`
- **Memory:** a chat that stays open for days stays small. `l-memory`
- **Updating:** an older js and its home come through `git pull && just install` whole. `l-upgrade`
- **Subagents' windows:** typing to a finished subagent, `/model` there, and questions inside a swarm all work. `l-subs`
- **Chats:** `js --last` opens your own last chat, and `js --compact` leaves a chat alone that is open elsewhere. `l-chats`
- **Jail:** two ways to see or move things outside the folder given to `js -C` are closed. `l-jail`
- **Dead code** and wrong help texts go. `l-dead`

## Waiting for the owner's word

- **Toolbox.** Agents can save a Python function they wrote and use it again in a later chat. js puts one example in, and nothing ever leaves. Example: an agent saves `parse_log` in May, nobody uses it again, and it is still offered in December. **Should it start empty, and should a tool that nobody uses drop out, after how many days?**
- **js and its window apart.** Today the agent and the window you type in are one program, so closing or restarting the window stops the work. Apart, a window would only show the work, also from another computer. Example: the connection drops during a long job; you connect again and it is still running. A plan comes first. **When you close the window, does the work go on, or does it ask?**
- **One kind of agent.** Subagents and swarm agents are started, listed and stopped in different ways. The plan, after the second version of Codex's subagents, is one kind with a name that stays reachable when it has finished. Example: you write to a reviewer that ended an hour ago, and it goes on where it was. **Is the plan right, and does it come before or after the split above?**
- **Trash for `rm`.** What an agent deletes in js's shell is gone. With this it would go to a trash that empties itself, without the agent noticing; build folders and very large files would still go at once. Example: an agent removes the wrong folder, and you get it back with one command. **Do you want it?**
- **Handlebars in prompt files.** js has its own signs for values and commands in prompts, and no way to say "only if". Handlebars is a common way to write both, and models know it. Example: `{{#unless subagent}}Hand long jobs to a subagent.{{/unless}}` keeps that line from subagents. It is built, on the branch `handlebars`; `js convert` changes old prompt files, once. [How it looks](docs/specs/handlebars.md). **Take it in, or drop it?**
- **The stock agent.** The owner writes a `defaultagent` of his own, and it then becomes the one js ships. [A draft](docs/specs/08-newjs-agent.md).
- **How opinionated is js's code?** A score for each part, by TypeSafe's Jev. It waits for a `TYPESAFE_API_KEY` on this computer.

## Next, the most useful first

1. **Idle chats shrink with every model.** After an hour without a message js shortens a long chat, so that going on is cheap. Today it does this only for Claude.
2. **A prompt for each model maker.** An agent can have one prompt for Claude and one for GPT, and js takes the one for the model that runs. Only the mechanism. It is built as part of the branch `handlebars`; if that is dropped, this part is taken out and kept.
3. **Prices in `js --list-models`:** what each model costs, and what is left of an opencode-go plan.
4. **Tab for more commands:** it offers names after `/agent` and `/model`, but not yet after `/skill`, `/session`, `/window`, `/agents` and `/tools`.
5. **The texts, later:** stock prompts written to each maker's own advice, and every comment in the code checked against what the code does.
6. **Subagents on Antigravity,** through its own program `agy`. Last.
7. **Count the search tools again,** a week after their new names and texts: in the week of December 18 `docs_search` was used in 17% of the chats that had it, `grok_search` in 15%.
8. **js all in Rust,** after it is pared down. Decided by the owner.
