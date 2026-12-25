# JS Mark scores

Each line is one js measured whole on one CPU: every mark, the mean of its runs
and their spread. 100 is that CPU's baseline, js at 0d9fbf24; 200 is twice as
fast. Compare lines of the same CPU. `others` is the most of the machine that
other programs took during a run: over 10% the line says noisy and is worth
little. `just jsmark` adds the line ([how](../../docs/jsmark.md)).

The lines of 9d9fe389 and cb1db265 do not compare with the later ones: they are
of fewer runs and cases, against a first baseline whose Agent times were about
2.4 times too long, so their Agent Mark and JS Mark are too high.

The file tools of f8ccb92b are other tools than those before it, so its file cases
are not the same work: without them 0c20a24b is 262 and f8ccb92b 787.

| measured | commit | CPU | REPL | Tool | Agent | CLI | Prompt | JS Mark | others | change |
|---|---|---|---|---|---|---|---|---|---|---|
| 2026-12-24 | 9d9fe389 | ryzen-9600x | 222 ±23 | 173 ±7 | 685 ±4 | 333 ±6 | 198 ±3 | **260 ±10** | 6% | scripts/claude2js copies a Claude Code chat into js |
| 2026-12-24 | cb1db265 | ryzen-9600x | 249 ±2 | 192 ±6 | 882 ±26 | 336 ±3 | 194 ±1 | **288 ±3** | 3% | Merge the PENDING.md work: bugs, model names, one command table, agent switch, T3 Code and Zed |
| 2026-12-24 | 0d9fbf24 | ryzen-9600x | 110 ±4 | 103 ±7 | 100 ±1 | 101 ±3 | 100 ±1 | **104 ±2** | 4% | test_board: the burst timing excludes a garbage collection of earlier tests' leftovers; uninstall's comment in order |
| 2026-12-25 | 0c20a24b | ryzen-9600x | 321 ±4 | 199 ±6 | 382 ±5 | 363 ±6 | 196 ±1 | **283 ±1** | 5% | LIST.md: where the Rust read, write and edit are now |
| 2026-12-25 | f8ccb92b | ryzen-9600x | 2393 ±13 | 364 ±18 | 515 ±9 | 795 ±18 | 336 ±3 | **826 ±13** | 6% | CHANGELOG: Esc, Ctrl-C and Ctrl-D as in Claude Code |
