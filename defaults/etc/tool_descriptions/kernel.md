Run Python cells in one IPython process that lives as long as the session:
what a cell defines, imports or opens is there for every later cell.

`!command` runs a shell command in a cell, and `lines = !command` keeps its
output; a command that fails adds `[exit N]`. Files are read and changed with
plain Python. `await` works at the top level, `asyncio.run` does not: the
cell already runs on an event loop.

The result is what the cell printed, the value of its last line, and the
traceback when it failed. `DEFINED` then names what the cell added, and
`NAMESPACE` every function and class defined so far, so give a function a name
and call it again instead of sending its code again.

Pictures come back as pictures, if you can see them: a matplotlib figure, a
PIL image, or the bytes of an image file, `open("plot.png", "rb").read()`, as
the last line or through `display(...)`. An `IMAGE <path>` line names the file
each is kept in.

A cell that takes longer than the call waits goes on, and the result ends with
`HANDLE <n> RUNNING`. Call again with action="poll" for what it printed since,
"wait" to block until it ends, or "interrupt" to stop it, which keeps
everything defined. A `wait` that runs out its `timeout` interrupts the cell
too; one a message for you ends early leaves it running. The kernel runs one
cell at a time.
{{#if cell_tools}}

Your other tools can be called from a cell, with the same arguments, and
return their text: {{CELL_TOOLS}}. A call that fails raises `tools.ToolError`.
Use them there to work on many files or results at once and print only what
matters.
{{/if}}

Cells run in js's own Python, whose packages you have.
{{#unless jail}}
Add one with `!uv pip install --python {sys.executable} NAME` after `import sys`.
{{/unless}}
A project with an environment of its own is run with that one:
`!.venv/bin/python ...`.
{{#if jail}}

The kernel runs jailed: only {{JAIL_DIR}} (and bound paths) is writable, /tmp
is private, the rest of the system is read-only, the network is on.
{{/if}}
{{#if toolbox}}

The kernel ends with the session, and what it holds is gone. `toolbox` keeps
functions for good: load the saved ones first, and save what works.
{{/if}}
{{#unless toolbox}}

The kernel ends with the session, and what it holds is gone: write what has to
last to a file.
{{/unless}}

<!--parameters-->

### code

The Python to run. Empty: only the `NAMESPACE` line.

### handle

The cell to poll, wait for or interrupt. Defaults to the running one, else the last.

### timeout

Seconds this call blocks. A run then returns a handle, a wait interrupts the cell.

### restart

End the kernel and start a new one, with nothing defined. For a cell that does not stop on interrupt.
