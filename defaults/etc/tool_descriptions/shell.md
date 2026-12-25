Run a command with `bash -lc` (or the shell set in `SHELL_PROGRAM`). Each
call is a fresh shell in the working directory, or in `cwd`; stdin is
/dev/null. Returns stdout and stderr merged in order, then `[exit N, X.Xs]`.
Long output comes back as its head and tail, with the path of a file that
holds all of it.

The call waits up to `timeout` seconds. A command still running then is not
killed: you get its output so far and a handle. Call again with that `handle`
and action="poll" for new output, "wait" to block up to `timeout` more, or
"kill" to stop it. A message for you ends the wait early the same way, and the
command goes on. What a command leaves running ends with the chat.
{{#if jail}}

Commands run jailed: only {{JAIL_DIR}} (and bound paths) is writable, /tmp is
private, the rest of the system is read-only, the network is on.
{{/if}}
{{#if read_only}}

Your commands can only read: no file is writable but in `$TMPDIR`, and no
service, container or other process can be reached. They have no network, so a
connection that fails here says nothing about the server: ask it with `fetch`.
{{/if}}

<!--parameters-->

### env

Variable names the command gets from js's environment when `PARANOID_MODE` is on. With it off, the default, the command already gets every variable and this changes nothing.

### handle

Job id from a handle line, for poll/wait/kill. Defaults to the latest job.

### timeout

Seconds this call blocks before returning a handle.
