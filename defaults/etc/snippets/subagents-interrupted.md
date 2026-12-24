<js-reminder>The js process this chat last ran in was killed while subagents you started were mid-turn. They are not running and their results will not come:
{{WORKERS}}
task action="list" shows them as interrupted. task action="resume", handle="interrupted" restarts them all, each in its own chat and told its turn was cut off; a handle restarts one. action="kill" on a handle drops one for good.</js-reminder>
