# js-term

js's terminal engine: one terminal session per process, driven over JSON
lines on stdin and stdout. It is [ptyd](https://github.com/jstamagal/ptyd)'s
`session` mode (`ptyd::stdio`) built without ptyd's MCP server: the program
runs on a PTY as the leader of its own session (^C, ^Z, job control and
`/dev/tty` work), Ghostty's VT core (libghostty-vt) emulates the screen and
answers terminal queries, waits judge "settled" from the kernel (the
foreground group asleep reading input, output quiet), and screenshots are
drawn with a real font. ptyd's repo is the source of truth for the engine;
`rust/Cargo.lock` pins the commit js ships, and `cargo update -p ptyd
--manifest-path rust/Cargo.toml` moves it.

Build: `just rust-build` (or `just install`). Ghostty builds with Zig 0.15.2
only; `scripts/ghostty-zig.sh` finds it or fetches it once into
`~/.local/share/zig`. js finds it in `tools/bin` as
`js-term-<hash of rust/'s sources>` (`js/toolkit/terminal.py`). Without it
js starts `js/toolkit/terminal_plain.py`, the same contract in Python without
the mouse, the kitty keyboard, the recording and the picture.

## The contract with js

js starts one `js-term` per `start` of its `ptyd` tool, in its own process
session, with stderr to `engine.log` in the session's directory. Each request
is one line; each gets one reply line, in order:

    {"start": {"argv", "command", "cwd", "env", "name", "cols", "rows", "dir", "until", "timeout_ms"}}
    {"do": {"actions", "until", "timeout_ms", "view"}}
    {"wait": {"until", "timeout_ms", "view"}}
    {"view": {"mode", "lines", "search"}}
    {"screenshot": {"path"}}
    {"status": {}}
    {"stop": {"signal"}}

- `argv` is what runs: under `-C` js's jail command (`jail.wrap`) around
  `$SHELL -c COMMAND`. `env` is its whole environment; the engine sets
  `TERM=xterm-256color`, `COLORTERM`, `COLUMNS` and `LINES` over it.
- `dir` takes the session's asciicast (`session.cast`); js puts it under the
  chat's `probes/terminal/`.
- `actions` are ptyd's: one of `text`, `key`, `keys`, `paste`, `click`,
  `scroll`, `resize`, `signal`, `pause_ms` each. `until` is `null` (settle)
  or one of `{"regex", "gone"}`, `{"text", "gone"}`, `{"exit": true}`,
  `{"foreground"}`, `{"quiet_ms"}`. `view` is `diff`, `full` or `none`.
- A reply is `{"ok", "text", "exit"}`: `text` is the screen as the model
  reads it (or the error), `exit` how the program ended, null while it runs.
  `start` adds `pid` (the session leader), `screenshot` adds `path`.
- `stop`, or the end of stdin, stops the program (the signal, then KILL) and
  the engine exits.
