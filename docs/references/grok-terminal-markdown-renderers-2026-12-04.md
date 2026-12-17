# Grok search: small terminal Markdown renderers (2026-12-04)

## Question

Find me a small, human-oriented terminal Markdown renderer I can use as the whole output path of a chat CLI, in place of Python's rich (Python first; Go or Rust fine if it can be called as a library or filter). Requirements:
- Renders Markdown to ANSI: headings, bold and italic, lists, quotes, inline code, links and tables, kept simple.
- Code blocks: each line printed whole and never wrapped, no padding or indent spaces that end up in a copy, syntax colour by ANSI only. A background drawn with erase-to-end-of-line (ESC[K) instead of spaces is a bonus.
- Prose wraps on words, but never inside code, URLs or paths.
- Works on streamed text, rendering block by block as it arrives.
- Few dependencies, small codebase, still maintained or simple enough to vendor.

Search GitHub, GitLab, PyPI, crates.io and pkg.go.dev, including small and old repos with few stars. For each candidate give the repo link, language, size (lines and dependencies), last commit date, how it handles long code lines and indentation (quote the code or README as proof), and whether it supports streaming.

## Answer (grok-4.7 with web_search, via CLIProxyAPI)

I'll look across GitHub, GitLab, PyPI, crates.io, and pkg.go.dev for small Markdown-to-ANSI renderers that can stream and keep code lines copy-clean.Streamdown already claims copy-clean long code lines. I’ll check that claim in the source and compare a few other small renderers the same way.The distinctive part is copy-clean code lines. I’ll open the source of the closest matches and quote how each one wraps or pads fences.None of the small renderers I found matches every constraint. The closest Python fit is **Streamdown**, but even its “copy-clean” mode still pads each code line with spaces. Nothing I opened paints a code background with erase-to-end-of-line (`ESC[K`).

## Closest: Streamdown (Python)

[https://github.com/day50-dev/Streamdown](https://github.com/day50-dev/Streamdown)

- **Language:** Python. Library (`Streamdown().render()`) and `sd` filter.
- **Size:** `streamdown/sdlib.py` is 51,964 bytes, about 1,380 lines, plus a few plugins. Runtime dependencies: `pygments`, `appdirs`, `toml`, `wcwidth`, `pylatexenc` (optional `term-image`).
- **Last push:** 2026-10-27 (v0.36.9). Actively maintained.
- **Streaming:** yes. It reads a byte at a time and emits on newlines, including inside an open fence. Headings, lists, quotes, inline code, links, and tables are all rendered.

**Code lines.** Defaults are the opposite of what you want (`PrettyBroken = true`, `PrettyPad = true`). The README says to turn both off:

> Set `PrettyBroken` and `PrettyPad` to False … to make Streamdown ensure code is always cleanly mouse copyable.
>
> `PrettyPad` … makes copy/paste have artifacts.
>
> `PrettyBroken` … will break the copy/paste assurance above.

With `PrettyBroken` false, a long line is returned as one piece and not sliced:

```python
def code_wrap(text_in):
    if not Style.PrettyBroken and state.WidthWrap and len(text_in) > state.full_width():
        return (0, [text_in])
    # otherwise hard-slices every `mywidth` characters, not on words
    res = [text[:mywidth]]
    for i in range(mywidth, len(text), mywidth):
        res.append(text[i : i + mywidth])
```

The emitter then drops the two-space gutter, but still fills the row with spaces:

```python
pre = [state.space_left(listwidth=True), '  '] if Style.PrettyBroken else ['', '']
...
yield f"{pre[0]}{Style.Codebg}{pre[1]}{code_line}{FORMATRESET}{' ' * max(0, margin)}{BGRESET}"
```

Those trailing spaces are real characters, so a mouse copy still picks them up. There is no `ESC[K`. Prose is wrapped on whitespace and CJK boundaries, and a token longer than the width (a URL or a path) is moved whole onto the next line rather than cut. Default `Margin = 2` also indents the prose.

Usable as the whole output path of a chat CLI if you set `PrettyBroken`, `PrettyPad`, and `Margin` off and accept the trailing-space pad, or vendor it and replace that `' ' * margin` with `\x1b[K`.

## Also worth a look

**md2ansi** — [https://github.com/Open-Technology-Foundation/md2ansi](https://github.com/Open-Technology-Foundation/md2ansi)

- Python, one file, **no dependencies**. `md2ansi.py` is 47,241 bytes, about 1,280 lines. Last push 2025-10-01. **Archived 2026-05-14.** GPL-3.0. 2 stars.
- Inside a fence it appends the source line with color and never calls `wrap_text`, so a long line is printed whole and no gutter or pad spaces are added:

```python
if in_code_block:
    ...
    result.append(f"{COLOR_CODEBLOCK}{clean_line}{ANSI_RESET}")
```

- Prose uses `wrap_text`, which splits on spaces and does **not** cut a word that is longer than the width, so a spaceless URL or path stays intact. Headings, bold, italic, lists, quotes, inline code, links, and tables are there.
- Syntax color is hand-rolled ANSI for Python and Bash only; everything else is one color. Not Pygments.
- **Not a streamer.** `md2ansi(lines)` takes the whole line list. A pipe works, but it does not render block by block as chunks arrive.
- No code background and no `ESC[K`.

**markrender** — [https://github.com/Praneeth-Gandodi/markrender](https://github.com/Praneeth-Gandodi/markrender)

- Python, about 1,500 lines across the package. Dependencies: `pygments`, `emoji`. Last push 2026-10-30. 0 stars. Real streaming API (`render(chunk)` / `finalize()`), and code lines are highlighted one at a time without wrapping.
- It always prefixes code, so a copy is not clean. Line numbers are on by default; with them off it still writes two spaces:

```python
def _write_code_line(self, line):
    highlighted = self.formatter.format_code_line(line, self.state.code_language)
    if self.line_numbers:
        output = f' {formatted}  {highlighted}'
    else:
        output = f'  {highlighted}'
```

- `--code-background` is an SGR background on the text, not `ESC[K`, and it does not pad with spaces. **Prose is not wrapped at all** — a paragraph line is written as it arrived.

**mdflow** — [https://github.com/cjccjj/mdflow](https://github.com/cjccjj/mdflow)

- C library and filter, not Python. Last push 2026-09-11. No runtime dependencies. True incremental render (no full-document buffer). Headings, emphasis, lists, quotes, links, tables, and a small five-style ANSI highlighter.
- Code tokens are written straight through `emit_code_token` / `write_output` with no wrap and no padding loop in that path, so long lines should copy as source. I did not find an `ESC[K` fill.
- **Not small.** `src/md4cs.c` is 328 KB and `src/md4cs-ansi.c` is 128 KB. Fine as a subprocess filter, a poor vendoring target.

**mdvl** — [https://github.com/axiros/mdvl](https://github.com/axiros/mdvl)

- Python, zero dependencies, `mdvl.py` is 20 KB. Last push **2022-01-28**. The README’s “around 100 sloc” is stale. Fenced code is pulled out before wrapping and printed without a highlighter. Prose goes through `textwrap.fill`, whose default `break_long_words=True` **will split URLs and paths**. Not a streamer. No tables in the usual sense.

## Ruled out for this job

| Project | Why it misses |
|---|---|
| [mdANSI](https://github.com/huangmingche/mdANSI) (Rust) | Code wrapping is on unless you pass `--no-code-wrap`. Box borders. Syntect is heavy. Streaming is real. |
| [markdansi](https://github.com/steipete/Markdansi) (TypeScript) | `codeWrap` defaults to true and `codeBox` defaults to true, so fences are framed. Streamer exists. Not Python/Go/Rust. |
| glow / glamour, mdcat, rich, md2term, richify | Either they wrap or pad code, they take over the screen, or they are Rich itself. |

**Practical pick:** use Streamdown as the chat output path with `PrettyBroken=false`, `PrettyPad=false`, and `Margin=0`, and change the code-line pad from `' ' * margin` to `\x1b[K` if the copy has to be clean. If you will not patch, **md2ansi** is the only small Python renderer that already prints each code line whole and unpadded, and you would have to drive it yourself on paragraph and fence boundaries because it does not stream.
