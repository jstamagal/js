<!--if:described-->
{{AGENT_DESCRIPTION}}

<!--endif-->
<!--if:kind_chat-->
`{{AGENT_ID}}` is a chat agent: its prompt talks with the operator, not with an agent that delegates to it.

<!--endif-->
<!--if:kind_benchmark-->
`{{AGENT_ID}}` is a benchmark agent: its prompt is written for `--bench` runs, not for delegated work.

<!--endif-->
<!--if:kind_stage-->
`{{AGENT_ID}}` is a pipeline stage: it turns one brief into one output for the program that runs it.

<!--endif-->
Run the `{{AGENT_ID}}` agent as a subagent. Provide one or more task strings; the agent loads its own persona and selected tool surface. Where results come to you on their own (the main agent), the call returns the subagents' handles at once and they run while you work; their result comes to you in a `<js-reminder>` when they finish, so do not wait for it: carry on, or end your turn. Elsewhere the call waits for their result unless `background` is true. Watch, pause, stop and talk to them, and to any subagent they start, with the `task` tool's list, poll, pause, resume, kill and send actions.

<!--parameters-->

### tasks

One or more clear, detailed task prompts to run in parallel.

### labels

A few words per task, in task order, naming what each subagent is for. Its subagent lines, its window, the task tree and the operator's agents view show it; the subagent is not sent it.

### model

Model for the subagent(s) and everything they start, same string as --model. Set it only when the operator names one; omit otherwise: they run on the agent's agent.yaml model, else on yours.

### reasoning

Reasoning effort for the subagent(s) and everything they start: minimal, low, medium, high, xhigh or max. Set it only when the operator names one; omit otherwise.

### background

Where results come to you on their own (the main agent), ignored: calls always return the handles at once. Elsewhere (inside a subagent, or a main agent nothing hands results to): true returns the handles at once while the subagents run; false (the default) waits for their result.
