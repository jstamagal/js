Read a web page the way a browser sees it, JavaScript included.

Use this when you have a URL and want its content: docs pages, blog posts,
dashboards, single-page apps. It drives obscura, a self-contained browser
engine, so pages that build themselves in JavaScript come back with their
rendered content where a plain HTTP request returns an empty shell. Rendered
dumps use a fixed five-second post-load settle window; changes scheduled later
than that may be absent.

Parameters:
- `url` (required): the page to read. Private, loopback, and link-local IP
  literals are allowed automatically. Hostnames keep obscura's private-network
  guard even when their names resemble a private address, so
  `http://localhost.example.com/` is still blocked.
- `dump` (default `markdown`): what to return.
  - `markdown` — readable content with links kept. Relative hrefs are rewritten
    absolute against the page URL, so every link in the output is fetchable.
    In-page anchors starting with `#` are left alone.
  - `text` — plain text, no link targets.
  - `html` — the rendered DOM after scripts have run, not the served source.
  - `links` — one link per line as URL, tab, anchor text.
  - `original` — the raw HTTP response body decoded as UTF-8 text, bypassing the
    browser layer. Valid UTF-8 whitespace and line endings are preserved, but
    invalid bytes are replaced. Use `fetch(save=...)` when exact bytes matter.
  - `assets` — one JSON object per line for every sub-resource the rendered page
    references: scripts, stylesheets, images, iframes, media, embeds.
  - `cookies` — the whole cookie jar as JSON, including HttpOnly cookies that
    page scripts cannot see.
- `screenshot` (optional): a `.png` path to save a picture of the settled page.
  obscura returns EITHER a picture OR a dump, never both — when you pass this,
  the result is the `SCREENSHOT path=... size=... bytes` line and nothing else,
  and `dump` is ignored. To get the page text as well, call browse a second time
  without `screenshot`.

Choosing a dump:
- Reading a page for its content: `markdown`.
- Harvesting every outbound URL to decide what to read next: `links`.
- Inspecting markup, attributes, or a specific element: `html`.
- Inspecting a textual JSON API or source response: `original`. For a verbatim
  download, use `fetch(save=...)`.
- Auditing what a page loads, or replaying its resources yourself: `assets`.

Status:
- obscura reports no HTTP status of its own — it renders a 404 page as ordinary
  content. So browse asks obscura for the status separately and, when it is 400
  or above, leads the result with
  `ERROR: HTTP <code> from <url>; the page below is the error response`
  followed by the page. The body is kept, because an error page is sometimes
  what you wanted to read. A page whose status could not be learned is returned
  with no such line.

Limits:
{{#if read_only}}
- Here it only reads: no `screenshot`.
{{/if}}
- No POST, no request headers, no request body. Reads only.
- WebGL and canvas pixel operations are not supported.

{{#if fetch}}
When not to use:
- Use `fetch` for API calls that need a method, headers, or a request body —
  this tool cannot send them.
{{/if}}

{{#if browser_probe}}
- Use `browser_probe` when the question is whether clicking something changed
  what is on screen, or whether WebGL works. This tool reads text; that one
  looks.
{{/if}}

Uses the managed `tools/bin/obscura` binary installed by `just install`. Before
installation it falls back to `obscura` on PATH and reports a plain ERROR when
neither exists.

<!--parameters-->

### dump

What to return: readable markdown, plain text, rendered HTML, the link list, the raw response body decoded as UTF-8 text, the sub-resource URLs, or the cookie jar.

### screenshot

Optional .png path to save a picture of the settled page.

### url

Page to read.
