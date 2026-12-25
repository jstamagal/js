from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import replace
from urllib.parse import urlsplit

from . import endpoint_uri, logins, routing, setting_values


def resolve(*, asks, url, explicit_model, default_model, values, missing, media=False, source=routing.CONFIG,
            fallback=()):
    """The route of a model beside the chat's, or of the endpoint ``url``.
    ``asks`` is what the chat or the settings ask of theirs, ``values`` the
    settings themselves, ``fallback`` what takes over from ``default_model``."""
    model = explicit_model or default_model
    if url:
        endpoint = endpoint_uri.typed(url, os.environ)
        if explicit_model and endpoint.model and explicit_model != endpoint.model:
            raise ValueError("the explicit model and the model embedded in its endpoint URL disagree")
        model = explicit_model or endpoint.model or default_model
        if not model:
            raise ValueError(missing)
        own = os.getenv("ELEVENLABS_API_KEY") if media and urlsplit(endpoint.base_url).hostname == "api.elevenlabs.io" else None
        return routed((*asks, routing.Ask(
            routing.FLAG, model=model, provider_id=endpoint.provider_id, base_url=endpoint.base_url,
            api_key=endpoint.api_key, whole=True, apart=True,
            stand_in=own or values.get("ENDPOINT_DEFAULT_KEY"))), values)
    if not model:
        raise ValueError(missing)
    if media and model.startswith("elevenlabs/") and not logins.get_login("elevenlabs"):
        return routing.ModelRoute(model.split("/", 1)[1], "elevenlabs", "https://api.elevenlabs.io/v1",
                                  os.getenv("ELEVENLABS_API_KEY"),
                                  headers=setting_values.parse_header_lines(values.get("EXTRA_HEADERS")))
    ask = routing.Ask(source if explicit_model else routing.CONFIG, model=model, strict=True, apart=True,
                      fallback=() if explicit_model else fallback)
    return routed((*asks, ask), values)


def routed(asks: Iterable[routing.Ask], values: dict) -> routing.ModelRoute:
    """The route ``asks`` lead to now, with the headers of ``values``."""
    route = routing.require(routing.resolve(asks, fetch=True))
    if route.base_url and endpoint_uri.is_endpoint_form(route.base_url):
        endpoint = endpoint_uri.split(route.base_url)
        route = replace(route, base_url=endpoint.base_url, api_key=endpoint.api_key or route.api_key,
                        provider_id=endpoint.provider_id)
    return replace(route, headers={**route.headers, **setting_values.parse_header_lines(values.get("EXTRA_HEADERS"))})
