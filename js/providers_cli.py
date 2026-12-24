"""`js providers`: every provider js knows, and where its key comes from."""
from __future__ import annotations

import argparse

from . import listings, logins, messages as msgs, providers


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js providers", description=msgs.PROVIDERS_DESCRIPTION.words())
    p.add_argument("--json", action="store_true", help=msgs.PROVIDERS_OPT_JSON.words())
    return p


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    found = rows()
    if args.json:
        return listings.print_json(found)
    width = max(len(row["id"]) for row in found)
    source_width = max(len(row["source"]) for row in found)
    for row in found:
        print(f"{row['id'].ljust(width)}  {row['source'].ljust(source_width)}  {row['name']}")
    return 0


def rows() -> list[dict]:
    """``source`` is `login` (saved), `env` (a variable of the provider's is
    set), `registry` (known, nothing set) or `custom` (a saved login of a
    name js does not know)."""
    saved = logins.load_logins()
    known = providers.login_providers()
    found = []
    for provider in known:
        env_configured = providers.first_env(provider.api_key_env + provider.base_url_env + provider.model_env) is not None
        source = "login" if provider.id in saved else ("env" if env_configured else "registry")
        found.append({"id": provider.id, "name": provider.display_name, "source": source})
    for provider_id in sorted(set(saved) - {provider.id for provider in known}):
        found.append({"id": provider_id, "name": provider_id, "source": "custom"})
    return found
