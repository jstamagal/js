"""Connections to media endpoints: what a response reports, artifact downloads, cancelling."""
from __future__ import annotations

import contextlib
import ipaddress
import json
import socket
import threading
from decimal import Decimal
from urllib.request import getproxies

import httpcore2
import httpx2


def cost_ticks(data):
    """The cost a response reports in `usage.cost_in_usd_ticks` (xAI; 10**10 ticks to the dollar), else None."""
    usage = data.get("usage") if isinstance(data, dict) else None
    ticks = usage.get("cost_in_usd_ticks") if isinstance(usage, dict) else None
    return ticks if type(ticks) is int and ticks >= 0 else None


def dollars(ticks):
    whole, _, frac = format(Decimal(ticks).scaleb(-10).normalize(), "f").partition(".")
    return f"${whole}.{frac.ljust(2, '0')}"


class Charged(ValueError):
    """A failed request whose response reports a charge."""

    def __init__(self, ticks, where, detail):
        self.ticks = ticks
        if "moderat" in detail.lower():
            first = f"the provider's content filter rejected the result after generating it ({where}: {detail})"
        else:
            first = f"endpoint returned {where}: {detail}"
        super().__init__(f"{first}\nthe provider reported charging {dollars(ticks)} for it")


def error_detail(data, context=None):
    error = data.get("error")
    if isinstance(error, dict):
        code, message = error.get("code") or data.get("code"), error.get("message")
    else:
        code, message = data.get("code"), error or data.get("message")
    parts = [str(part) for part in (code, message) if part]
    detail = ": ".join(parts) if parts else json.dumps(data, ensure_ascii=False)[:2000]
    return f"{context}: {detail}" if context else detail


def refusal(data, where):
    """Charged for a failure body that reports a cost, else None."""
    ticks = cost_ticks(data)
    return Charged(ticks, where, error_detail(data)) if ticks is not None else None


class Refused(ValueError):
    """A request the endpoint refused, with what `provider_errors` reads of a failure."""

    def __init__(self, response, body):
        super().__init__(f"endpoint returned HTTP {response.status_code}: {response.text[:2000]}")
        self.response, self.status_code, self.body = response, response.status_code, body


def checked(response):
    if response.is_error:
        body = response.text
        with contextlib.suppress(ValueError):
            body = response.json()
        raise refusal(body, f"HTTP {response.status_code}") or Refused(response, body)
    response.raise_for_status()
    return response


def resolved_addresses(url):
    try:
        answers = socket.getaddrinfo(url.raw_host.decode("ascii"), url.port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(ipaddress.ip_address(answer[4][0]) for answer in answers))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot resolve artifact host: {url}") from exc
    if not addresses:
        raise ValueError(f"cannot resolve artifact host: {url}")
    return addresses


def public_address(address):
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        elif address.is_site_local or address in ipaddress.IPv6Network("64:ff9b::/96"):
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved)


def record_peer(response):
    # Capture the peer while the response still holds its connection.
    stream = response.extensions.get("network_stream")
    if stream is not None:
        try:
            peer = stream.get_extra_info("server_addr")
        except OSError:
            return
        if peer:
            response.extensions["generate_peer"] = (ipaddress.ip_address(peer[0]), peer[1])


def local_endpoint(response):
    address, port = response.extensions.get("generate_peer", (None, None))
    origin = response.url
    if address is None or public_address(address) or port != endpoint_port(origin):
        return False
    # A proxy's TCP peer can also be on the local network.
    proxies = getproxies()
    try:
        for key in (origin.scheme, "all"):
            if proxy := proxies.get(key):
                proxy_url = httpx2.URL(proxy if "://" in proxy else "http://" + proxy)
                if port == endpoint_port(proxy_url) and address in resolved_addresses(proxy_url):
                    return False
        return address in resolved_addresses(origin)
    except ValueError:
        return False


def endpoint_port(url):
    return url.port or {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}.get(url.scheme)


class Network:
    """The connections of one run, for stopping it from another thread.

    `client` makes an httpx2 client whose connections this backend opens;
    `abort` shuts their sockets down, so a request blocked on one fails at
    once, and every connection asked for after it fails. Closing a client
    does not do this: a socket closed while another thread reads it leaves that
    read waiting for the server.
    """

    def __init__(self):
        self.aborted = threading.Event()
        # A duplicate of each connection's socket: TLS takes the descriptor
        # of the socket it wraps, and a shutdown through a duplicate ends both.
        self._sockets = []

    def client(self, **kwargs):
        client = httpx2.Client(event_hooks={"response": [record_peer]}, **kwargs)
        # httpx2 takes no network backend, so each pool's is set here, the
        # proxies' mounted from the environment included.
        for transport in (client._transport, *client._mounts.values()):
            pool = getattr(transport, "_pool", None)
            if isinstance(pool, httpcore2.ConnectionPool):
                pool._network_backend = self
        return client

    def connect_tcp(self, *args, **kwargs):
        stream = httpcore2.SyncBackend().connect_tcp(*args, **kwargs)
        self._sockets.append(stream.get_extra_info("socket").dup())
        if self.aborted.is_set():
            stream.close()
            raise httpcore2.ConnectError("cancelled")
        return stream

    def abort(self):
        self.aborted.set()
        for sock in list(self._sockets):
            with contextlib.suppress(OSError):  # the server hung up already
                sock.shutdown(socket.SHUT_RDWR)

    def close(self):
        for sock in self._sockets:
            sock.close()


def public_get(client, url, headers, network):
    addresses = resolved_addresses(url)
    if not all(public_address(address) for address in addresses):
        raise ValueError(f"artifact URL resolves to a non-public address: {url}")

    # Use the checked IP for TCP and the URL hostname for HTTP and TLS.
    request = client.build_request("GET", url, headers=headers,
                                   extensions={"sni_hostname": url.raw_host.decode("ascii")})
    request.headers["Host"] = url.netloc.decode("ascii")
    # No proxy from the environment, but the certificates it names.
    with network.client(timeout=client.timeout, trust_env=False, verify=httpx2.create_ssl_context()) as direct:
        for address in addresses:
            request.url = url.copy_with(host=str(address))
            try:
                response = direct.send(request, follow_redirects=False)
                break
            except (httpx2.ConnectError, httpx2.ConnectTimeout):
                if address == addresses[-1]:
                    raise
        request.url = url
        client.cookies.extract_cookies(response)
        return response


def download(client, url, source, headers, network):
    origin = source.url
    dest = origin.join(url)
    local = local_endpoint(source)
    # Compare each hop to the endpoint so its custom headers stay on its origin.
    for _ in range(10):
        if dest.scheme not in {"http", "https"} or not dest.host or dest.userinfo:
            raise ValueError(f"invalid artifact URL: {dest}")
        same_origin = (dest.scheme, dest.host, dest.port) == (origin.scheme, origin.host, origin.port)
        request_headers = headers if same_origin else {}
        if local:
            response = client.get(dest, headers=request_headers, follow_redirects=False)
        else:
            response = public_get(client, dest, request_headers, network)
        if not response.is_redirect:
            return checked(response).content
        dest = dest.join(response.headers["location"])
    raise ValueError(f"too many artifact redirects: {dest}")
