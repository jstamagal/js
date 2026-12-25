Run a program in a terminal and keep it running between calls: a TUI, a REPL,
an editor, a pager, an installer, anything that prompts. It is a real terminal
(^C, job control, `/dev/tty`, mouse and password prompts work), and you get
its screen as text or as a picture.
{{#if shell}}
`shell` is for commands that only run and print.
{{/if}}

- `start` runs `command` through a shell and shows the screen. A running
  session of the same name is stopped first.
- `do` sends `actions` in order, waits, and shows the rows that changed.
  Without `actions` it only waits.
- `view` shows the screen now, without waiting.
- `screenshot` returns the screen as a PNG, for colour, layout, borders and
  clipping. It does not wait either.
- `stop` ends the program and everything it started, daemons too.
- `list` names the running sessions and what each is doing.

`start` and `do` wait until the program settles: no output for a moment, and
it is blocked reading input. A program waiting on the network looks settled
too, so for slow work give `until` something that shows it finished. A message
for you ends the wait early; the program goes on.

The first line of an answer says what is in the foreground, the size, the
cursor (row,col), and why the wait ended: "waiting for input", "timed out ...",
"exit 0". Rows count from 1. `highlights` is text that stands out, usually the
selected item or the focused field; `styles` is coloured and bold text.

{{#if repl}}
A session ends with js; a subagent's ends with its turn.
{{/if}}
{{#unless repl}}
Finish with a session before you answer: js may end then, and the session with
it.
{{/unless}}
{{#if jail}}
The program runs in the same jail as every command.
{{/if}}

<!--parameters-->

### session

Name of the session, for running several at once.

### actions

Steps with one field each. `text` is typed as it is, a newline is Enter. `key` is one chord, `keys` a list of them: `enter`, `tab`, `esc`, `backspace`, `up`, `pgdn`, `f5`, `ctrl-c`, `alt-x`, `shift-tab`, or one character. `paste` pastes. `click` takes `row` and `col`, or `text` that is on the screen. `scroll`, `resize`, `signal` (INT, TERM, ... to the foreground program) and `pause_ms` do what they say.

### until

What to wait for instead of settling, one of: `text` or `regex` on the screen (with `gone`: until it is gone), `exit`, `foreground` (a program's name), `quiet_ms` without output. The line you typed is on the screen too, so match what only the output shows; `^` and `$` match at each row.

### timeout_ms

The longest `start` and `do` wait.

### view

`do`: `diff` (default), `full`, or `none` for the first line alone. `view`: `full` (default), `diff`, or `scrollback`, the text that scrolled off.

### search

With `view=scrollback`: only the lines this regex matches.

### cols

Width at `start`, with `rows` the height; `resize` in `actions` changes them later.

### path

Where `screenshot` also puts its `.png`. Without it the file is in the chat's directory; the answer names it.
