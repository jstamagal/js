Drive an interactive program through a persistent terminal: a real PTY whose
program leads its own session, so ^C, ^Z, job control, `/dev/tty` and password
prompts work, emulated by Ghostty's VT core. For TUIs, REPLs, pagers, editors,
installers and prompts. Sessions persist across calls and output is drained
all the time; stop sessions when you are done.
{{#if shell}}
`shell` is for ordinary non-interactive commands.
{{/if}}

`send` types `text` verbatim (a newline is Enter), then presses `keys`, a
comma-separated list of chords: `enter`, `tab`, `esc`, `backspace`, `delete`,
the arrows, `home`, `end`, `pgup`, `pgdn`, `space`, `f1`-`f24`, a single
character, and modifiers joined with `-`: `ctrl-c`, `ctrl-r`, `alt-x`,
`shift-tab`, `ctrl-alt-delete`. `comma` presses a comma. Keys are encoded for
the mode the program is in (application cursor keys, kitty keyboard), as
Ghostty does: `ctrl-i`, `ctrl-m`, `ctrl-[` are not `tab`, `enter`, `esc`. So
`text="echo a, b"`, `keys="enter"` runs a command containing commas.
`actions` is a list run after both, one field each: `text`, `key`, `keys`
(list), `paste` (bracketed when the program asks), `click` (`row`,`col` from
1, or `text` on screen; `button`, `count`), `scroll` (`direction`, `count`),
`signal` (INT, TSTP, TERM, KILL, ... to the foreground program) and
`pause_ms`.

Every call that runs input waits before it answers. By default it waits until
the program settles: no output for a moment and the foreground program
blocked reading input, judged from the kernel. `wait_for` is a regular
expression to wait for instead (`^` and `$` match at each screen line; the
typed command line is on screen too, so match what only the output shows).
`until` is `gone` (until `wait_for` stops matching), `exit`, `quiet:MS`
(no output for MS ms) or `fg:NAME` (that program in the foreground).
`wait_ms` caps the wait (default 10000, up to 120000), and a message for you
ends it early while the program goes on. A program waiting on
the network also looks settled: for slow work wait for text that shows it
finished.

The answer's first line is the status: foreground program and pid, size,
cursor (row,col), modes (alt-screen, app-cursor, mouse, paste), title, and
why the wait ended ("waiting for input", "timed out ... still printing",
"exit 0"). Rows are numbered from 1. `start` and `look` show the whole screen;
`send` shows the rows that changed (`view=full` for all). `highlights` lists
text that stands out from what surrounds it, usually the selected item or
focused field; `styles` groups coloured and bold text by style.
`look` answers at once unless given `wait_for`, `until` or `wait_ms`;
`view=scrollback` shows the text that scrolled off, `search` filtering it by
regex. `cols` and `rows` set the size with `start`; `resize` changes it (the
program gets SIGWINCH).
{{#if terminal_snapshot}}
`terminal_snapshot` draws the screen as a PNG when text cannot show spacing,
colour, borders or clipping.
{{/if}}
When js runs with `-C DIR`, the command runs in the same jail as `shell`.
