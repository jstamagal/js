# The screen

## Colours

- **Red means an error and nothing else.** Yellow is an aside. A search that finds nothing is not an error. Built: branch `tool-row-states` (three states: ok, an answer of "no" in the warning colour with words such as `no match`, error).
- js's stock error red (`#FF0000`) is right for errors. A theme `dark-soft` was made in `~/.js/config/themes/` (softer ok green and warning yellow).
- `COLOUR` and `COLOR` both accepted. Built: branch `colour-spelling`.
- Settings show their choices (`/fset CODE_STYLE` lists 20 dark and 30 light styles; the stock `default` is a light style on a dark terminal). Built: branch `value-choices`.

## Code blocks

Drawn by the `rich` library as a full-width panel with a blank padded line above and below (`js/display.py`). `CODE_STYLE` only changes colours. Wanted, not built: only as wide as its longest line, no background fill, no padding lines, each a setting.

## Folding (Ctrl-O)

- Was 1.3 s per press in a one-hour chat, 30 s later the same day, because every fold recounted every block. Built: branch `long-chat` (about 6 ms at any length).
- Ctrl-O flips every foldable block in the window. Wrong: it should open the one being looked at. In progress: branch `fold-one`.

## Reading back

PageUp moves a whole screen, so a reply that straddles two pages cannot be put whole on one screen without typing junk lines to nudge it. Wanted, not built (instructions for it were sent to a coder and withdrawn): scroll by a line and by half a screen; a key that puts the top of the last reply at the top of the screen; new output arriving must not move the view while scrolled up.

## What the owner should not see

An agent's own bookkeeping (`task` list, poll and the like) printed in full, and drawn more than once. He needs to see that a call was made, nothing more. In progress: branch `quiet-bookkeeping`.

## Subagents on screen (built, on `integration`)

Kernel output stays in the subagent's window; notices name the parent and the task; notices wait for a streaming reply to finish; windows close when their agent ends; cap 100; `/window` shows a tree; `/window help OP`; display settings changed with `/set` reach agents already running.

## Tools that need a way to show colour

Tool output has its colours stripped before it is drawn, so an agent cannot show a colour sample in the REPL. `/demo` (branch `render-gallery`) is the answer for looking at a theme.

## Messages

Every message should say which thing, what is wrong, why, and what to do. 70 of about 1,830 reworded on branch `message-wording`; a list of ones that need more than wording is in that coder's report.
