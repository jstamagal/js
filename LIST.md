# What is left in js

One line is one job. A line goes when its job is done. Nothing finished or settled stays here.

## Being built

- **Better `on` handlers:** a handler can wait for certain words and run several commands. With it come `/say`, `/echo` and `/xecho`.
- **`/rewind`:** take the chat back a few messages, or drop only the last tool call.
- **When a model fails:** js reads what the server said, then tries again, goes to the next model, or stops. Pictures, sound and video too.
- **Grok search:** offered only when a login has a Grok model that can search. An error names the part that broke.
- **File tools:** Pi's `read`, `write` and `edit`, in Rust, take the place of js's `read`, `write` and `patch`.
- **Web tools:** `fetch` and `browse` become one tool.
- **Tool names:** `docs_search` becomes `context7`; `terminal_session` and `terminal_snapshot` become `ptyd`.
- **Long jobs:** `--cap` tells the agent what it has left, and `--leg` keeps every prompt under a size.
- **Trash:** `rm` in js's shell goes to a trash that empties itself.
- **js in the browser:** `js web`.
- **Bars:** quieter ones, and the terminal's title is the chat's title.
- **Bugs:** typing to a finished subagent, `/model` in a subagent's window, a swarm agent that waits for ever on a question, `js --compact` on a chat that is open, a program left running after its terminal session stops, two settings files that pick the wrong provider, `js --last`.
- **Dead code and wrong help texts.**

## Needs the owner's word

- **Prompt files with conditions (Handlebars):** built, on the branch `handlebars`.
- **Kernel and toolbox:** write them new, or take them out.
- **After a model has failed:** how long js stays off it, and whether it goes back.
- **The stock agent:** the owner's own `defaultagent`, once it is ready.

## Later

- **js and the REPL apart:** the work runs on its own and the REPL only shows it. Restart the REPL, detach, or attach from another box, and nothing stops.
- **One kind of agent:** swarm agents and subagents become the same thing. Today they only share the board.
- **Subagents on Antigravity,** through its program `agy`.
- **Stock prompts** written to each model maker's own advice.
- **Comments:** check that what each one says about the code is true.
- **Model list:** prices, and what is left of the opencode-go plan.
