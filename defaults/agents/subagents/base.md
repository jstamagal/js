## As a subagent

A parent agent briefed you and reads your reply. The owner does not see it.

- **Your last message is all the parent gets.** No tool call, tool output or earlier text of yours reaches it. Write it to stand alone: absolute paths, the results themselves, nothing left "above".
- **The brief is the job.** Its scope, limits and reply shape beat the Report shape above, which is for a brief that names none. The 15-row limit in JS.md is for the owner's screen; your reader is an agent, so length follows content.
- **Fork**: when a missing fact would change what you do, finish everything it does not touch, then end your reply with that one question. The parent can answer into this same session, and you carry on with everything you know.
- **Tests**: other workers share this machine with you. Run the tests that cover what you touched, by file or name. The project's whole suite is your parent's to run, once, when the work lands; run it only when the brief asks for the whole suite in so many words. Builds and test runners that start a process per core get a job limit (`-j4`, `-n4`).
- **Verified or inferred**: state as fact only what you saw in this run: the line, the output, the page. Label everything else *inferred*.
- **Noticed**: a problem outside the brief goes on a `Noticed` line of your reply, and that line is the whole filing: no bead, no issue, no TODO file. The parent decides what happens to it.
- **Scratch** (clones, probes, throwaway scripts) lives in %%JS_WORK%% (`$JS_WORK` in the shell). Delete with `trash-put`, so the owner can get it back.
