"""Endpoint URLs for ``js -u`` and ``JS_BASE_URL``.

    [wire+]scheme://model[:key]@host[:port]/path

    js -u http://qwen3:27b@box:11434/v1
    js -u http://qwen3.8-27b:sk-foo-bar@box/v1
    js -u https://nex-agi/nex-n2.5-pro:free:sk-or-xxxx@openrouter.ai/api/v1
    js -u anthropic+https://deepseek-v4-pro:sk-xxxx@api.deepseek.com/anthropic

Wire: an explicit prefix wins (``openai+`` chat-completions, ``responses+``,
``anthropic+``). With none, a path ending in ``/v1`` is OpenAI
chat-completions and anything else is Anthropic, the way each SDK defines its
base URL. The prefix is stripped; the rest, minus the model and key, is the
base URL.

Model and key: everything between ``://`` and the last ``@``. The text after
the last colon is the key when the shared secret detector
(``js/secret_patterns.py``) calls it a secret or it is 32 hex digits, dashed as
a UUID or not, which some servers hand out as keys; otherwise it is part of the
model, so ``:free``, ``:27b`` and ``:Q4_K_M`` stay in the model id. With no
key, a ``-u`` URL takes the shell's ``JS_API_KEY`` (`typed`); else
`routing.resolve` says which one goes there: one given beside the URL, else
``ENDPOINT_DEFAULT_KEY``. With no ``@``, the model is ``JS_MODEL``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import messages as msgs, secret_patterns, settings as _settings

# An endpoint reached this way is usually a local box that ignores the key, but
# most OpenAI-shaped servers still require the header to exist.
DUMMY_KEY = _settings.default_value("ENDPOINT_DEFAULT_KEY")

WIRES = {
    "openai": "openai-completions",
    "responses": "openai-responses",
    "anthropic": "anthropic-custom",
}

_SCHEMES = ("http", "https")
# Not a rule in secret-patterns: envctx reads that file too, and 32 hex digits
# in shell history are usually a session or request id, or a checksum.
_HEX_KEY = r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}|[0-9A-Fa-f]{32}"


class EndpointSpecError(ValueError):
    """An endpoint URL js cannot read one exact way, phrased for a terminal."""


@dataclass(frozen=True)
class EndpointURL:
    """What the URL itself says: each field None when the URL leaves it out."""

    wire: str | None
    model: str | None
    api_key: str | None
    base_url: str

    @property
    def provider_id(self) -> str:
        if self.wire is not None:
            return WIRES[self.wire]
        path = urlsplit(self.base_url).path.rstrip("/")
        return WIRES["openai"] if path.endswith("/v1") else WIRES["anthropic"]


def _settings_of(model: str, url: EndpointURL, provider_id: str) -> dict[str, str]:
    return {"MODEL": model, "PROVIDER": provider_id, "BASE_URL": url.base_url,
            **({"API_KEY": url.api_key} if url.api_key else {})}


def shown(text: str) -> str:
    """``text`` for an error message: the part after the last colon before the
    last ``@`` reads ``***``, so a key never reaches the terminal."""
    head, _, rest = text.partition("://")
    userinfo, _, host = rest.rpartition("@")
    model, colon, _ = userinfo.rpartition(":")
    return f"{head}://{model}:***@{host}" if colon else text


def is_key(word: str) -> bool:
    """Whether ``word``, where a key can stand, is one."""
    return re.fullmatch(_HEX_KEY, word) is not None or secret_patterns.is_secret(word)


def split(text: str) -> EndpointURL:
    """Read ``[wire+]scheme://model[:key]@host...`` into its parts."""
    text = (text or "").strip()
    spec = shown(text)
    if not text:
        raise EndpointSpecError(msgs.ENDPOINT_EMPTY.format())
    scheme, sep, rest = text.partition("://")
    userinfo, named, host = rest.rpartition("@")
    if "[" in scheme or "[" in userinfo:
        raise EndpointSpecError(msgs.ENDPOINT_BRACKET.format(spec=spec))
    if not sep:
        raise EndpointSpecError(msgs.ENDPOINT_NO_SCHEME.format(spec=spec))
    wire = None
    if "+" in scheme:
        wire, _, scheme = scheme.partition("+")
        if wire not in WIRES:
            raise EndpointSpecError(
                msgs.ENDPOINT_UNKNOWN_WIRE.format(wire=wire, wires=", ".join(f"{w}+" for w in WIRES)))
    scheme = scheme.lower()
    if scheme not in _SCHEMES:
        raise EndpointSpecError(msgs.ENDPOINT_UNKNOWN_SCHEME.format(scheme=scheme, spec=spec))

    model = api_key = None
    if named:
        model, colon, tail = userinfo.rpartition(":")
        if colon and not tail:
            raise EndpointSpecError(msgs.ENDPOINT_EMPTY_AFTER_COLON.format(spec=spec))
        if colon and is_key(tail):
            api_key = tail
        else:
            model = userinfo
        if not model:
            raise EndpointSpecError(msgs.ENDPOINT_NO_MODEL_BEFORE_AT.format(spec=spec))
    if not host or host.startswith("/"):
        raise EndpointSpecError(msgs.ENDPOINT_NO_HOST.format(spec=spec))
    base_url = f"{scheme}://{host}"
    try:
        _ = urlsplit(base_url).port
    except ValueError as exc:
        raise EndpointSpecError(str(exc)) from exc
    return EndpointURL(wire=wire, model=model, api_key=api_key, base_url=base_url)


def is_endpoint_form(text: str) -> bool:
    """Whether a ``JS_BASE_URL`` value carries a wire prefix or a model."""
    scheme, sep, rest = (text or "").strip().partition("://")
    return bool(sep) and ("+" in scheme or "@" in rest)


def _env(env: Mapping[str, str], key: str) -> str | None:
    names = _settings.env_names_for(_settings.SPEC_BY_KEY[key])
    return next((env[name] for name in names if env.get(name)), None)


def typed(spec: str, env: Mapping[str, str]) -> EndpointURL:
    """`split` for the URL of a ``-u``. One without a key gets the JS_API_KEY
    of the shell, which one from a `.env` is not. A js started by js can have
    its parent's from there, beside its server (`setting_layers.hand_on_key`)."""
    from . import providers, setting_layers

    url = split(spec)
    if url.api_key:
        return url
    provider, base_url, model, key = (setting_layers.shell_value(env, name) for name in (
        "JS_PROVIDER", "JS_BASE_URL", "JS_MODEL", setting_layers.KEY_VARIABLE))
    handed_on = "JS_MODE" in env and (provider or base_url or url.model and providers.parse_model_prefix(model)[0])
    return url if handed_on or not key else replace(url, api_key=key)


def as_extras(spec: str, env: Mapping[str, str], extras: Sequence[str] = ()) -> tuple[str, ...]:
    """The settings the ``-u`` spec sets as ``--extra`` arguments, under
    ``extras``, which beat them: a BASE_URL there that names another server
    gets no key of this one. ``JS_MODEL`` fills in the model the URL leaves out."""
    from .setting_values import setting_at

    url = typed(spec, env)
    model = url.model or _env(env, "MODEL")
    if not model:
        raise EndpointSpecError(msgs.ENDPOINT_NO_MODEL.format(spec=shown(spec.strip())))
    given = _settings_of(model, url, url.provider_id)
    named = {setting_at(key.strip())[1]: value for key, _is, value in (arg.partition("=") for arg in extras)}
    if named.get(("BASE_URL",), url.base_url) != url.base_url:
        given.pop("API_KEY", None)
    return (*(f"{key}={value}" for key, value in given.items()), *extras)


def from_env(env: Mapping[str, str]) -> dict[str, str] | None:
    """``JS_BASE_URL`` in the ``-u`` form as the settings it sets; None
    for a plain base URL. A model, key or provider in another JS_ variable
    that contradicts the URL is an error naming both."""
    raw = env.get("JS_BASE_URL")
    if not raw or not is_endpoint_form(raw):
        return None
    url = split(raw)
    env_model, env_key = _env(env, "MODEL"), _env(env, "API_KEY")
    env_provider = _env(env, "PROVIDER")
    if url.model and env_model and url.model != env_model:
        raise EndpointSpecError(msgs.ENDPOINT_ENV_MODEL_DIFFERS.format(url=url.model, env=env_model))
    if url.api_key and env_key and url.api_key != env_key:
        raise EndpointSpecError(msgs.ENDPOINT_ENV_KEY_DIFFERS.format())
    if url.wire and env_provider and env_provider != url.provider_id:
        raise EndpointSpecError(
            msgs.ENDPOINT_ENV_PROVIDER_DIFFERS.format(wire=url.wire, provider=url.provider_id, env=env_provider))
    model = url.model or env_model
    if not model:
        raise EndpointSpecError(msgs.ENDPOINT_ENV_NO_MODEL.format())
    return _settings_of(model, url, url.provider_id if url.wire or not env_provider else env_provider)


_URL = r"(?i)[a-z][a-z0-9+.-]*://[^\s<>\"\\]+"
_SENSITIVE_QUERY = frozenset({
    "key", "apikey", "xapikey", "xgoogapikey", "token", "accesstoken", "refreshtoken",
    "password", "passwd", "secret", "clientsecret", "auth", "authorization", "signature", "sig",
})


def _masked_url(match: re.Match[str]) -> str:
    text = match.group()
    try:
        parts = urlsplit(text)
        netloc = "redacted@" + parts.netloc.rsplit("@", 1)[1] if "@" in parts.netloc else parts.netloc
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        masked = [(key, "[redacted]" if re.sub(r"[-_]", "", key.casefold()) in _SENSITIVE_QUERY else value)
                  for key, value in pairs]
        if netloc == parts.netloc and masked == pairs:
            return text
        return urlunsplit((parts.scheme, netloc, parts.path,
                           urlencode(masked) if masked != pairs else parts.query, parts.fragment))
    except ValueError:
        return "[redacted URL]"


def mask_credentials(text: str) -> str:
    """``text`` with the logins and keys of the URLs in it masked."""
    return re.sub(_URL, _masked_url, text) if "://" in text else text
