"""Web search, library docs, and rendered-page tools.

Five search backends and one reader, kept as separate tools so each agent's
agent.yaml can name exactly the surface it needs. Every backend
reads its API key from a setting or the environment at call time and fails with a plain
ERROR string when the key is missing, so a surface can carry a tool the
current shell cannot use without breaking registry assembly. grok_search
asks the model GROK_SEARCH_MODEL names on a login that lists it.
"""

from __future__ import annotations

import contextlib
import functools
import http.client
import ipaddress
import json
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from .. import (
    atomic,
    logins as _logins,
    messages as msgs,
    model_roles,
    paths,
    providers,
    routing,
    settings as _settings,
)
from ..capped_process import CappedProcessResult, run_capped
from ..routing import ModelRoute
from ..tool_binaries import resolve_binary
from .core import Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation
from .results import truncate
from .sanitize import text_or_default

# A header that carries a credential, by its name.
_CREDENTIAL_HEADER = re.compile(r"auth|cookie|token|key|secret|credential", re.IGNORECASE)


def credentials(headers: Mapping[str, str]) -> set[str]:
    """The names in ``headers`` that carry a credential."""
    return {name for name in headers if _CREDENTIAL_HEADER.search(name)}


def same_server(url: str, other: str) -> bool:
    """Whether credentials sent to ``url`` may go to ``other``: the same
    scheme, host and port, or the https of a plain http host."""
    (scheme, host, port), there = (
        (part.scheme, part.hostname, part.port or {"http": 80, "https": 443}.get(part.scheme))
        for part in map(urllib.parse.urlsplit, (url, other)))
    return there in ((scheme, host, port), ("https", host, 443 if port == 80 else port))


@functools.cache
def _tls_context() -> Any:
    """urllib's own TLS context, made once: making one reads every CA certificate."""
    return urllib.request.HTTPSHandler()._context


class Connections:
    """The connections of one tool call, which `stop` can end from another
    thread, whether they are connecting, in the TLS handshake or waiting for
    the server."""

    def __init__(self) -> None:
        self.stopped = False
        # The host last connected to: a redirect's, when it led to another.
        self.host = ""
        # A second handle on each socket: the connection's own changes hands
        # when TLS wraps it.
        self._sockets: list[socket.socket] = []

    def _connect(self, address: tuple[str, int], timeout: Any = None, _source: Any = None) -> socket.socket:
        """`socket.create_connection`, each socket kept before it connects."""
        host, port = address
        self.host = host if port in (80, 443) else f"{host}:{port}"
        error = OSError("getaddrinfo returns an empty list")
        for family, kind, proto, _name, target in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
            sock = socket.socket(family, kind, proto)
            self._sockets.append(sock.dup())
            try:
                if self.stopped:
                    raise OSError("cancelled")
                sock.settimeout(timeout)
                sock.connect(target)
                return sock
            except OSError as exc:
                error = exc
                sock.close()
        raise error

    def opening(self, cls: type[http.client.HTTPConnection]) -> Any:
        """``cls``, made to connect by `_connect`."""
        def connection(*args: Any, **kwargs: Any) -> http.client.HTTPConnection:
            made = cls(*args, **kwargs)
            made._create_connection = self._connect
            return made
        return connection

    def stop(self) -> None:
        """Shut every connection down, and each opened from now on."""
        self.stopped = True
        for sock in list(self._sockets):
            with contextlib.suppress(OSError):  # not connected yet, or no longer
                sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        for sock in self._sockets:
            sock.close()


@contextlib.contextmanager
def connections(context: ToolContext) -> Iterator[Connections]:
    """The connections of one tool call, stopped when its turn is cancelled."""
    made = Connections()
    try:
        with context.stoppable(made.stop):
            yield made
    finally:
        made.close()


class _OnConnections(urllib.request.HTTPHandler, urllib.request.HTTPSHandler, urllib.request.HTTPRedirectHandler):
    """Opens http and https URLs on the request's `Connections`. A redirect
    to another server leaves the request's credentials behind."""

    def __init__(self) -> None:  # HTTPSHandler's own makes a TLS context at once
        urllib.request.AbstractHTTPHandler.__init__(self)

    def http_open(self, req: Any) -> Any:
        return self.do_open(req.connections.opening(http.client.HTTPConnection), req)

    def https_open(self, req: Any) -> Any:
        return self.do_open(req.connections.opening(http.client.HTTPSConnection), req, context=_tls_context())

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.connections = req.connections
            if not same_server(req.full_url, newurl):
                for name in credentials(new.headers):
                    del new.headers[name]
        return new


@functools.lru_cache(maxsize=1)
def _opener(proxies: tuple[tuple[str, str], ...]) -> urllib.request.OpenerDirector:
    """What opens every tool call's URLs, while the environment names ``proxies``."""
    return urllib.request.build_opener(urllib.request.ProxyHandler(dict(proxies)), _OnConnections())


def urlopen(request: Any, timeout: float, opened: Connections) -> Any:
    """`urllib.request.urlopen` on ``opened``."""
    request.connections = opened
    return _opener(tuple(urllib.request.getproxies().items())).open(request, timeout=timeout)


def _http_body(
    url: str,
    *,
    context: ToolContext,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    secrets: tuple[str | None, ...] = (),
    retry_without_auth: bool = False,
    timeout: float,
) -> bytes | str:
    """Fetch a response body, or an ERROR string with ``secrets`` taken out.
    ``retry_without_auth`` asks once more without the Authorization header
    when the server refuses the key (401, 403)."""
    data = None
    all_headers = {"User-Agent": context.user_agent, **(headers or {})}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        all_headers.setdefault("Content-Type", "application/json")

    def redacted(detail: str) -> str:
        for secret in filter(None, secrets):
            detail = detail.replace(secret, "[REDACTED]")
        return detail

    with connections(context) as opened:
        while True:
            req = urllib.request.Request(url, data=data, headers=all_headers, method=method)
            try:
                with urlopen(req, timeout, opened) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if retry_without_auth and exc.code in (401, 403) and "Authorization" in all_headers:
                    del all_headers["Authorization"]
                    continue
                detail = ""
                with contextlib.suppress(Exception):
                    detail = redacted(exc.read().decode("utf-8", errors="replace"))
                return f"ERROR: HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}: {detail[:200]}"
            except Exception as exc:  # noqa: BLE001
                return "ERROR: cancelled" if opened.stopped else f"ERROR: {type(exc).__name__}: {redacted(str(exc))}"


def _http_json(url: str, **request: Any) -> dict[str, Any] | str:
    """One JSON-object round-trip, ``request`` as `_http_body` takes it.
    Returns a mapping, or an ERROR string."""
    body = _http_body(url, **request)
    if isinstance(body, str):
        return body
    host = urllib.parse.urlparse(url).netloc
    try:
        parsed = json.loads(body)
    except ValueError:
        return f"ERROR: non-JSON response from {host}"
    if not isinstance(parsed, dict):
        return f"ERROR: expected a JSON object from {host}"
    return parsed


def _key(name: str, context: Any) -> str | None:
    return (getattr(context, name.lower()) or "").strip() or None


def unavailable(tool_name: str, context: ToolContext) -> str | None:
    """The ERROR line of a search tool that ``context`` has no API key, no model
    or no login for, or None."""
    setting = {"serper_search": "SERPER_API_KEY", "grok_search": "GROK_SEARCH_MODEL"}.get(tool_name)
    if setting and _key(setting, context) is None:
        return f"ERROR: {tool_name} needs {setting}, which is not set, so it is not on this agent's tools."
    off = grok_lookup(context).off() if tool_name == "grok_search" else None
    return f"ERROR: {off.words()}" if off is not None else None


def serper_search(
    query: str,
    num: int | None = 8,
    context: ToolContext | None = None,
) -> str:
    assert context is not None
    query = text_or_default(query).strip()
    if not query:
        return "ERROR: query is required"
    if off := unavailable("serper_search", context):
        return off
    key = _key("SERPER_API_KEY", context)
    reply = _http_json(
        "https://google.serper.dev/search",
        method="POST",
        headers={"X-API-KEY": key},
        payload={"q": query, "num": num or 8},
        secrets=(key,),
        timeout=context.fetch_timeout_s,
        context=context,
    )
    if isinstance(reply, str):
        return reply
    box = reply.get("answerBox") or {}
    parts = [f"answer box: {answer}"] if (answer := box.get("answer") or box.get("snippet")) else []
    for i, hit in enumerate(reply.get("organic") or [], 1):
        parts.append("\n".join(filter(None, (f"{i}. {hit.get('title', '')}", hit.get("link"), hit.get("snippet")))))
    return truncate("\n\n".join(parts) or "no results", context)


# Seconds from the start of the lookup in which the logins list their models, and
# the part of them a first request waits when no silent login is known for a Grok.
_GROK_LOOKUP_S = 2.0
_GROK_BRIEF_S = 0.3


class GrokLookup:
    """Which logins list one of ``models``, asked once as a chat starts.
    Whether the agent has grok_search is settled by its first request: the
    tools are the start of the chat's cached prompt. A later list is one more
    login to try."""

    def __init__(self, models: tuple[str, ...], user_agent: str) -> None:
        self.models, self.user_agent = models, user_agent
        self.lists: dict[str, list[str]] = {}
        self.routes: dict[str, ModelRoute] = {}
        self.silent: set[str] | None = None  # None: the logins are not read yet
        self.offered: bool | None = None
        self.heard = threading.Event()
        self.begun = time.monotonic()
        threading.Thread(target=self._run, daemon=True).start()

    def _left(self, seconds: float) -> float:
        return max(0.0, self.begun + seconds - time.monotonic())

    def _run(self) -> None:
        def ask(name: str, route: ModelRoute) -> None:
            listed = _http_json(_grok_url(route, "models"), headers=_grok_headers(route), secrets=(route.api_key,),
                                timeout=_GROK_LOOKUP_S, context=ToolContext(user_agent=self.user_agent))
            if isinstance(listed, dict):
                self.lists[name] = [model.get("id") for model in listed.get("data") or [] if isinstance(model, dict)]
            self.silent.discard(name)
            if not self.silent or name in dict(self._places_of(self.models[0], self.routes)):
                self.heard.set()

        try:
            routes = self.routes = _grok_logins(self.models)
            self.silent = set(routes)
            for login in routes.items():
                threading.Thread(target=ask, args=login, daemon=True).start()
            if routes:
                self.heard.wait(self._left(_GROK_LOOKUP_S))
        finally:
            self.heard.set()
        path, known = _grok_known()
        now = (known & routes.keys()) - self.lists.keys() | {name for name, _ in self.places()}
        if now != known:
            with contextlib.suppress(OSError):
                atomic.write(path, "\n".join(sorted(now)).encode())

    def _places_of(self, entry: str, routes: Mapping[str, ModelRoute]) -> list[tuple[str, str]]:
        return [(name, model) for name, model in model_roles.placed(entry, dict(self.lists))
                if name in routes and _may_ask(entry, name, routes[name])]

    def places(self, routes: Mapping[str, ModelRoute] | None = None) -> list[tuple[str, str]]:
        """Each login of ``routes``, or of those asked, with one of the models
        that it lists, in the order of the models."""
        routes = self.routes if routes is None else routes
        return [place for entry in self.models if self.lists for place in self._places_of(entry, routes)]

    def settle(self) -> None:
        """Settle whether the chat has grok_search, for a request that is about to go out."""
        if not self.heard.wait(self._left(_GROK_BRIEF_S)) and not self.places():
            # A list kept with the login can be cut down to a few models, or old.
            known = _grok_known()[1] | {name for entry in self.models
                                        for name, _ in model_roles.placed(entry, model_roles.cached_lists())}
            if self.silent is None or self.silent & known:
                self.heard.wait(self._left(_GROK_LOOKUP_S))
        if self.offered is None:
            self.offered = bool(self.places())

    def off(self) -> msgs.Said | None:
        """Why there is no grok_search, or None. Unsettled, it waits for every login."""
        if self.offered is None:
            self.heard.wait()
            self.settle()
        return None if self.offered else self.why_not()

    def why_not(self) -> msgs.Said:
        """The line that says why no login gives grok_search."""
        paid = _grok_routes(self.models).keys() - _grok_logins(self.models).keys()
        return (msgs.GROK_BY_NAME.said(login=min(paid), model=self.models[0]) if paid else
                msgs.GROK_OFF.said(model=self.models[0]))


def _grok_known() -> tuple[Path, set[str]]:
    """The file of the logins that listed a Grok when they last answered, and
    those. They only say whom a first request waits for: the tool is there by
    today's lists alone."""
    path = paths.cache_root() / "grok-logins"
    return path, set(path.read_text(encoding="utf-8").splitlines()) if path.exists() else set()


# One lookup for the chat of this process and its subagents.
_grok_lookup = functools.cache(GrokLookup)


def grok_lookup(source: Any) -> GrokLookup | None:
    """The lookup for ``source``, a Config or a ToolContext, begun if it was
    not; None with GROK_SEARCH_MODEL empty. That names a model or a role."""
    setting = _key("GROK_SEARCH_MODEL", source)
    if setting is None:
        return None
    roles = model_roles.table(getattr(getattr(source, "config", source), "settings", None))
    role = model_roles.role_name(setting, roles)
    return _grok_lookup(role and model_roles.entries(role, roles) or (setting,), source.user_agent)


def _grok_routes(models: tuple[str, ...]) -> dict[str, ModelRoute]:
    """The address and key of each saved login, and of XAI_API_KEY for one of
    ``models`` that says `xai/`. A login with no
    address of its own is Anthropic's or OpenAI's API."""
    named = any(model_roles.names_login(entry, "xai") for entry in models)
    names = {*_logins.load_logins(), *(["xai"] if named and _logins.env_key(providers.get_provider("xai")) else [])}
    routes = {name: routing.resolve([routing.Ask(routing.CONFIG, provider_id=name)]) for name in names}
    return {name: route for name, route in routes.items() if route.base_url}


def _grok_logins(models: tuple[str, ...]) -> dict[str, ModelRoute]:
    """Those that may be asked for one of ``models``."""
    return {name: route for name, route in _grok_routes(models).items() if any(_may_ask(entry, name, route) for entry in models)}


def _may_ask(entry: str, name: str, route: ModelRoute) -> bool:
    """xAI's own API costs money by the call: only an ``entry`` that names its login gets there."""
    host = urllib.parse.urlsplit(route.base_url).hostname or ""
    return not f".{host}".endswith(".x.ai") or model_roles.names_login(entry, name)


def _grok_url(route: ModelRoute, path: str) -> str:
    return f"{route.base_url.strip().rstrip('/').removesuffix('/v1')}/v1/{path}"


def _grok_headers(route: ModelRoute) -> dict[str, str]:
    return {**route.headers, "Authorization": f"Bearer {(route.api_key or '').strip()}"}


def grok_search(
    question: str,
    allowed_domains: list[str] | None = None,
    excluded_domains: list[str] | None = None,
    x_search: bool | None = True,
    context: ToolContext | None = None,
) -> str:
    assert context is not None
    question = text_or_default(question).strip()
    if not question:
        return "ERROR: question is required"
    web_tool: dict[str, Any] = {"type": "web_search"}
    filters = {name: domains for name, domains in (
        ("allowed_domains", allowed_domains), ("excluded_domains", excluded_domains)) if domains}
    if filters:
        web_tool["filters"] = filters
    search_tools: list[dict[str, Any]] = [web_tool]
    if x_search is not False:
        search_tools.append({"type": "x_search"})
    payload: dict[str, Any] = {"input": question, "tools": search_tools}
    if off := unavailable("grok_search", context):
        return off
    failed: list[str] = []
    lookup = grok_lookup(context)
    routes = _grok_logins(lookup.models)
    for name, model in lookup.places(routes):
        answer = _ask_grok(routes[name], {"model": model, **payload}, context)
        if not answer.startswith("ERROR: "):
            return truncate("\n\n".join([answer, *(f"[tried first: {error}]" for error in failed)]), context)
        if answer == "ERROR: cancelled":
            return answer
        failed.append(answer.removeprefix("ERROR: "))
    return "ERROR: " + ("; then ".join(failed) or "the login grok_search ran on is gone")


# What CLIProxyAPI, or xAI behind it, answers when it has no Grok login that works.
_GROK_LOGIN_BROKEN = re.compile(r"HTTP 429|auth_unavailable|auth_not_found|no auth available|bad-credentials|OAuth2")


def _ask_grok(route: ModelRoute, payload: dict[str, Any], context: ToolContext) -> str:
    """The answer of one Grok with its sources, or an ERROR that names the part that broke."""
    reply = _http_json(
        _grok_url(route, "responses"),
        method="POST",
        headers=_grok_headers(route),
        payload=payload,
        secrets=(route.api_key,),
        timeout=context.grok_search_timeout,
        context=context,
    )
    model = f"the model {payload['model']} on login {route.provider_id}"
    if isinstance(reply, str):
        if reply == "ERROR: cancelled":
            return reply
        own_api = providers.get_provider(route.provider_id).kind_id == "xai"
        proxy = f"{'xAI' if own_api else 'the proxy'} (login {route.provider_id})"
        broke = (f"the Grok login on {proxy}" if _GROK_LOGIN_BROKEN.search(reply) else
                 model if re.match("ERROR: HTTP 4(?!0[13])", reply) else proxy)
        return f"ERROR: {broke} failed: {reply.removeprefix('ERROR: ')}"
    items = reply.get("output") or []
    said = [part for item in items if item["type"] == "message" for part in item.get("content") or []]
    texts = [text for part in said if (text := (part.get("text") or "").strip())]
    urls = list(dict.fromkeys(note["url"] for part in said for note in part.get("annotations") or [] if note.get("url")))
    status = str(reply.get("status") or "")
    if not texts:
        error = reply.get("error")
        detail = f": {error.get('message') or error}" if isinstance(error, dict) else (f": {error}" if error else "")
        return f"ERROR: {model} gave no answer (status {status or 'unknown'}){detail}"
    searches = (reply.get("usage") or {}).get("num_server_side_tools_used")
    # A web_search_call or the like is a search: the request has no other tools.
    if not (searches or urls or any(item["type"].endswith("_call") and item.get("status") != "failed" for item in items)):
        return f"ERROR: {model} answered without searching, so its answer is left out"
    parts = ["\n\n".join(texts)]
    if urls:
        parts.append("sources:\n" + "\n".join(f"{i}. {link}" for i, link in enumerate(urls, 1)))
    footer = [f"status {status}"] if status and status != "completed" else []
    if isinstance(searches, int):
        footer.append(f"{searches} server-side searches")
    if footer:
        parts.append(f"[{', '.join(footer)}]")
    return "\n\n".join(parts)


# Context7's search is best-effort keyword matching: a query that is not a real
# library still comes back with a real but unrelated project. Its `score` is an
# unbounded relevance number (live payloads run from hundreds to thousands), so
# it cannot say whether a hit is the requested library. The name can: a hit is
# only presented when the whole requested name matches the hit's own project
# name — an id path segment or its title — as a whole word.
def _context7_words(text: str) -> list[str]:
    """The lowercased alphanumeric words of a name, separators and punctuation gone."""
    return re.findall(r"[a-z0-9]+", text.lower())


def _context7_plausible(library: str, result: dict[str, Any]) -> bool:
    """Whether a hit goes by the name ``library``: its id, one of the id's path
    segments, its title, or a word of them."""
    name = "".join(_context7_words(library))
    forms = map(_context7_words, (result["id"], *result["id"].split("/"), result.get("title") or ""))
    return bool(name) and any(name in ("".join(words), *words) for words in forms)


def context7(
    library: str,
    topic: str | None = "",
    tokens: int | None = 4000,
    context: ToolContext | None = None,
) -> str:
    assert context is not None
    library = text_or_default(library).strip()
    if not library:
        return "ERROR: library is required"
    key = _key("CONTEXT7_API_KEY", context)
    headers = {"Authorization": f"Bearer {key}"} if key is not None else {}

    found = _http_json(
        "https://context7.com/api/v1/search?query=" + urllib.parse.quote(library),
        headers=headers,
        secrets=(key,),
        retry_without_auth=True,
        timeout=context.fetch_timeout_s,
        context=context,
    )
    if isinstance(found, str):
        return found
    matches = [result for result in found.get("results") or [] if _context7_plausible(library, result)]
    if not matches:
        return f"no library on context7 matches {library!r}"
    library_id = max(matches, key=lambda hit: (hit.get("score") or 0, bool(hit.get("verified")), hit.get("trustScore") or 0))["id"]

    params = {"type": "txt", "tokens": str(tokens or 4000)}
    topic = text_or_default(topic).strip()
    if topic:
        params["topic"] = topic
    doc_url = f"https://context7.com/api/v1{library_id}?" + urllib.parse.urlencode(params)
    body = _http_body(
        doc_url,
        headers=headers,
        secrets=(key,),
        retry_without_auth=True,
        timeout=context.fetch_timeout_s,
        context=context,
    )
    if isinstance(body, str):
        return body
    text = body.decode("utf-8", errors="replace")
    about = library_id + (f", topic: {topic}" if topic else "")
    if not text.strip():
        return f"ERROR: context7 returned empty docs for {about}"
    return truncate(f"[context7 {about}]\n{text}", context)


def _is_private_ip_literal(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname
    try:
        return ipaddress.ip_address(host or "").is_private
    except ValueError:
        return False


def _redacted_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return "[invalid URL]"
    if ":" in host:
        host = f"[{host}]"
    if port is not None:
        host = f"{host}:{port}"
    return urllib.parse.urlunsplit(parsed._replace(netloc=host, query="", fragment=""))


_BROWSE_DUMPS = ("markdown", "text", "html", "links", "original", "assets", "cookies")
_BROWSE_SETTLE_SECONDS = 5

# obscura emits hrefs exactly as the page authored them, so `[Login](/login)` reaches
# the model with nothing to resolve against. Rewriting them against the fetched URL is
# what makes the link list actionable instead of decorative. In-page anchors are left
# alone on purpose — they carry a "same page" signal that a full URL destroys.
_MD_LINK = re.compile(r"(\[[^\]]*\])\(([^)\s]+)((?:\s+\"[^\"]*\")?)\)")
_MD_LINKED_IMAGE = re.compile(r"(\[!\[[^\]]*\]\([^\n)]*\)\])\(([^)\s]+)((?:\s+\"[^\"]*\")?)\)")


def absolutize(markdown: str, base_url: str) -> str:
    def _fix(match: re.Match[str]) -> str:
        label, target, title = match.group(1), match.group(2), match.group(3)
        if target.startswith("#") or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target):
            return match.group(0)
        return f"{label}({urllib.parse.urljoin(base_url, target)}{title})"

    return _MD_LINKED_IMAGE.sub(_fix, _MD_LINK.sub(_fix, markdown))


def _obscura(argv: list[str], context: ToolContext, **options: Any) -> CappedProcessResult:
    """Run obscura as every tool's command runs: under `js -C` in the jail,
    so a file:// page, and what it reads, is what the jail shows. Its worker
    program is beside it."""
    return run_capped(argv, context, cwd=str(context.cwd), extra_ro=(Path(argv[0]).parent,), **options)


def _obscura_status(binary: str, url: str, timeout: float, context: ToolContext) -> int | None:
    """The HTTP status browse is about to render, asked with the same identity
    that will render it.

    obscura reports no status on the render path -- it exits 0 on a 404 and
    hands back the error page's body as ordinary content, so a model asking
    browse to read a page got "404 page / error body" and no signal. Its batch
    mode does report it: `fetch --file -` prints one JSON line per URL carrying
    the real status.

    Asking obscura rather than urllib is the whole point of this function. The
    pinned build is the `stealth` release asset, which does TLS impersonation on
    top of a browser fingerprint. A urllib probe presented a Python TLS
    handshake and a js-agent user agent while Chromium rendered the page -- two
    identities, and a bot-detection edge (Cloudflare, Datadome, PerimeterX)
    answers them differently. That is how a page that rendered perfectly got
    stamped ERROR: HTTP 403. Same binary and same flags means both requests
    carry obscura's fingerprint, never js's.

    The two obscura paths are still not byte-identical: measured against a local
    server, the raw batch fetch sends an X11/Linux Chrome UA and the render
    sends a Windows Chrome UA of the same major version. Both are real browser
    identities with the stealth TLS profile behind them, which is the property
    that decides the verdict.

    Non-fatal by construction: any failure returns None, the render still
    happens, and the caller reports the status as unknown.
    """
    argv = [binary]
    if _settings.knob_attr(context, "browse_stealth", "BROWSE_STEALTH"):
        argv.append("--stealth")
    if _settings.knob_attr(context, "browse_allow_private_network", "BROWSE_ALLOW_PRIVATE_NETWORK") and _is_private_ip_literal(url):
        argv.append("--allow-private-network")
    argv += ["fetch", "--file", "-", "--timeout", str(max(1, int(timeout)))]
    try:
        with tempfile.TemporaryFile() as urls:
            urls.write(f"{url}\n".encode())
            urls.seek(0)
            done = _obscura(argv, context, timeout=timeout + 5, cap=65536, stdin=urls)
    except Exception:  # noqa: BLE001 -- missing binary, timeout, anything
        return None
    for line in reversed(done.stdout.decode("utf-8", errors="replace").splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and isinstance(record.get("status"), int):
            return int(record["status"])
    return None


def browse(
    url: str,
    dump: str | None = "markdown",
    screenshot: str | None = None,
    context: ToolContext | None = None,
) -> str:
    assert context is not None
    url = text_or_default(url).strip()
    if not url:
        return "ERROR: url is required"
    parsed_url = urllib.parse.urlparse(url)
    if parsed_url.scheme == "file":
        # A local page is a file read; under `js -C` the jail decides it.
        context.resolve_path(urllib.request.url2pathname(parsed_url.path))
    binary = resolve_binary("obscura")
    if binary is None:
        return "ERROR: obscura is not installed (expected in tools/bin or on PATH)"
    dump = text_or_default(dump, "markdown").strip().lower() or "markdown"
    if dump not in _BROWSE_DUMPS:
        return f"ERROR: dump must be one of {', '.join(_BROWSE_DUMPS)}"
    process_timeout = int(context.browse_timeout_s)
    obscura_timeout = max(1, process_timeout - 1)
    # --stealth is global, so it goes before the subcommand. js never names
    # itself to a site: obscura owns the identity, and on the stealth build that
    # is a coherent browser fingerprint plus TLS impersonation. Overriding its
    # user agent from here would contradict the TLS handshake it presents, which
    # is precisely the mismatch bot detection looks for.
    argv = [binary]
    if context.browse_stealth:
        argv.append("--stealth")
    argv += ["fetch", "--dump", dump, "--timeout", str(obscura_timeout)]
    if dump != "original":
        # obscura's adaptive default can call a page quiescent while a timer is
        # still pending. A fixed window captures common delayed SPA updates and
        # gives browse a concrete, documented readiness boundary.
        argv += ["--wait", str(_BROWSE_SETTLE_SECONDS)]
    shot_path: Path | None = None
    screenshot = text_or_default(screenshot, "").strip()
    if screenshot:
        # No extension check: obscura always writes PNG whatever the file is
        # called, and js detects images by magic bytes, not by suffix. Rejecting
        # `shot.jpg` would cost a turn and buy nothing.
        shot_path = context.resolve_path(screenshot, write=True)
        shot_path.parent.mkdir(parents=True, exist_ok=True)
        argv += ["--screenshot", str(shot_path)]
    if _settings.knob_attr(context, "browse_allow_private_network", "BROWSE_ALLOW_PRIVATE_NETWORK") and _is_private_ip_literal(url):
        argv.append("--allow-private-network")
    argv.append(url)
    # Learn the status before rendering. Skipped for a screenshot-only call,
    # which returns no page text for a status to qualify.
    status = (
        None
        if shot_path is not None
        else _obscura_status(binary, url, min(10.0, float(process_timeout)), context)
    )
    try:
        if shot_path is not None:
            context.changed(shot_path)
            # Success is `shot_path.exists()`, which a stale file would
            # otherwise answer for obscura.
            shot_path.unlink(missing_ok=True)
        result = _obscura(argv, context, timeout=process_timeout, cap=context.max_tool_result_bytes)
    except subprocess.TimeoutExpired:
        return f"ERROR: browse timed out after {process_timeout} seconds fetching {_redacted_url(url)}"
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {type(exc).__name__}: {exc}"
    stdout = result.stdout.decode("utf-8", errors="replace")
    stderr = result.stderr.decode("utf-8", errors="replace").strip()
    if result.returncode != 0:
        return f"ERROR: obscura exited {result.returncode}: {stderr[-300:] or stdout[-300:]}"
    if shot_path is not None:
        # obscura's --screenshot short-circuits the dump: it writes the PNG and emits
        # nothing on stdout, and -o writes no file either (measured on obscura 0.2.0).
        # Say so, rather than returning a bare path and letting the caller read the
        # missing page text as "this page is empty".
        if not shot_path.exists():
            return f"ERROR: obscura exited 0 but wrote no screenshot at {shot_path}"
        return (
            f"SCREENSHOT path={shot_path} size={shot_path.stat().st_size} bytes\nobscura returns either a picture or a dump, never both. Call browse again without screenshot to read this page's content."
        )
    if dump != "original":
        stdout = stdout.strip()
    if dump == "markdown":
        stdout = absolutize(stdout, url)
    if result.stdout_truncated:
        stdout = truncate(stdout, context, cut=True)
    body = stdout or "(empty page)"
    if status is not None and status >= 400:
        # The body is kept: a 404 page sometimes IS what the caller wanted to
        # read. But it leads with ERROR so the runtime marks the result as an
        # error and the model cannot mistake an error page for the document.
        return f'ERROR: HTTP {status} from {_redacted_url(url)}; the page below is the error response\n{body}'
    return body


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "serper_search",
            load_description("serper_search"),
            serper_search,
            {
                "query": {"type": "string"},
                "num": {"type": "integer", "minimum": 1, "maximum": 100, "default": 8},
            },
            required=("query",),
            read_only=True,
            presentation=Presentation(key=("query",), counts="web"),
        ),
        Tool(
            "grok_search",
            load_description("grok_search"),
            grok_search,
            {
                "question": {"type": "string"},
                "allowed_domains": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
                "excluded_domains": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
                "x_search": {"type": "boolean", "default": True},
            },
            required=("question",),
            read_only=True,
            presentation=Presentation(key=("question",), counts="web"),
        ),
        Tool(
            "context7",
            load_description("context7"),
            context7,
            {
                "library": {"type": "string"},
                "topic": {"type": "string"},
                "tokens": {"type": "integer", "minimum": 500, "default": 4000},
            },
            required=("library",),
            read_only=True,
            presentation=Presentation(key=("topic",), counts="web"),
        ),
        Tool(
            "browse",
            load_description("browse"),
            browse,
            {
                "url": {"type": "string", "description": load_parameter_description('browse', 'url')},
                "dump": {
                    "type": "string",
                    "enum": list(_BROWSE_DUMPS),
                    "default": "markdown",
                    "description": (
                        load_parameter_description('browse', 'dump')
                    ),
                },
                "screenshot": {
                    "type": "string",
                    "description": load_parameter_description('browse', 'screenshot'),
                },
            },
            required=("url",),
            # Each call is its own obscura process; only a screenshot writes a file.
            read_only_when=lambda args: not text_or_default(args.get("screenshot")).strip(),
            presentation=Presentation(key=("url",), counts="page"),
        ),
    )
