"""Streaming HTTP teardown through the actual provider SDKs."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import socket
import ssl
import subprocess
from contextlib import suppress

import ai
import pytest

from js import chat_completions, logins, model_client, owning_loop, routing, stream_transport


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("cancel", [False, True])
def test_sdk_closes_unfinished_response_body(provider, cancel, caplog):
    async def drive():
        connections = set()
        handlers = set()
        loop_errors = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

        async def serve(reader, writer):
            connections.add(writer)
            handlers.add(asyncio.current_task())
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                content_length = next(
                    int(line.split(b":", 1)[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                )
                await reader.readexactly(content_length)
                if provider == "openai":
                    chunks = [
                        {
                            "id": "audit",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": "audit",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": "OK"},
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": "audit",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": "audit",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        },
                        {
                            "id": "audit",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": "audit",
                            "choices": [],
                            "usage": {
                                "prompt_tokens": 10,
                                "completion_tokens": 1,
                                "total_tokens": 11,
                            },
                        },
                    ]
                    body = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
                    body += b"data: [DONE]\n\n"
                else:
                    events = [
                        {
                            "type": "message_start",
                            "message": {
                                "id": "audit",
                                "type": "message",
                                "role": "assistant",
                                "model": "audit",
                                "content": [],
                                "stop_reason": None,
                                "stop_sequence": None,
                                "usage": {"input_tokens": 10, "output_tokens": 0},
                            },
                        },
                        {
                            "type": "content_block_start",
                            "index": 0,
                            "content_block": {"type": "text", "text": ""},
                        },
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": "OK"},
                        },
                        {"type": "content_block_stop", "index": 0},
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                            "usage": {"output_tokens": 1},
                        },
                        {"type": "message_stop"},
                    ]
                    body = b"".join(
                        b"event: "
                        + e["type"].encode()
                        + b"\ndata: "
                        + json.dumps(e).encode()
                        + b"\n\n"
                        for e in events
                    )
                # Terminator arrives but HTTP body stays unfinished until client closes.
                # One request per connection: the client may not keep it for the next.
                length = len(body) if provider == "anthropic" and not cancel else 999999
                writer.write(
                    b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: text/event-stream\r\nContent-Length: "
                    + str(length).encode() + b"\r\n\r\n" + body
                )
                await writer.drain()
                await reader.read()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()
                connections.discard(writer)
                handlers.discard(asyncio.current_task())

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        base_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        try:
            # Build the provider's SDK client once before the bounded calls. The
            # first construction in a process imports the SDK and probes the
            # platform; that cold start is not what the bounds below measure.
            warm = model_client.resolve_model(
                "audit", provider_id=provider, provider_base_url=base_url,
                provider_api_key="fixture",
            )
            if provider == "anthropic":
                assert warm.provider.sdk_client is not None
            await warm.provider.aclose()
            for _ in range(6):

                def text(_chunk):
                    if cancel:
                        raise asyncio.CancelledError()

                call = model_client.stream_model_async(
                    model_id="audit",
                    provider_id=provider,
                    provider_base_url=base_url,
                    provider_api_key="fixture",
                    messages=[ai.user_message("hello")],
                    tools=None,
                    max_output_tokens=32,
                    reasoning_effort=None,
                    on_text=text,
                )
                if cancel:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(call, 5)
                else:
                    result = await asyncio.wait_for(call, 5)
                    assert result.text == "OK"
                # Inspect before GC: actual lower byte iterators must already be closed.
                lower = [
                    g
                    for g in loop._asyncgens
                    if g.ag_frame and "httpcore2/" in g.ag_code.co_filename
                ]
                assert lower == []
            gc.collect()
            await asyncio.sleep(0)
            await loop.shutdown_asyncgens()
            if handlers:
                await asyncio.wait_for(asyncio.gather(*list(handlers)), 3)
            assert connections == set()
            assert loop_errors == []
        finally:
            server.close()
            await server.wait_closed()
            for writer in connections:
                writer.close()
            if handlers:
                await asyncio.gather(*list(handlers), return_exceptions=True)
            loop.set_exception_handler(previous)

    # Garbage an earlier test left behind is finalized now, not inside the
    # window below, where its asyncio errors would be counted against this test.
    gc.collect()
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        asyncio.run(drive())
    assert caplog.records == []


def test_owned_iterator_closes_transport_even_if_iterator_teardown_fails():
    class Body:
        closed = 0

        async def __aiter__(self):
            try:
                yield b"first"
                yield b"second"
            finally:
                raise ValueError("cleanup failure")

        async def aclose(self):
            self.closed += 1

    async def drive():
        body = Body()
        owned = stream_transport._OwnedCoreStream(body)
        assert await anext(owned) == b"first"
        with pytest.raises(ValueError, match="cleanup failure"):
            await owned.aclose()
        assert body.closed == 1
        await owned.aclose()
        assert body.closed == 1

    asyncio.run(drive())


def test_model_calls_on_one_loop_share_one_http_client_per_login_route():
    openai = ("openai", "openai", None, "synthetic-key", ())
    anthropic = ("anthropic", "anthropic", None, "synthetic-key", ())

    async def clients():
        first = model_client._shared_http_client(openai)
        again = model_client._shared_http_client(openai)
        other = model_client._shared_http_client(anthropic)
        await model_client.close_shared_http_clients()
        return first, again, other

    first, again, other = asyncio.run(clients())
    later, _again, _other = asyncio.run(clients())
    assert first is again and first is not other
    assert first.is_closed and later is not first
    assert model_client._shared_http_client(openai) is None  # off a loop


def test_calls_still_waiting_when_their_loop_ends_are_cancelled_not_failed():
    ends: list[type[BaseException]] = []

    async def wait_on_the_model(url):
        try:
            await model_client._shared_http_client(("openai", "openai", None, "synthetic-key", ())).get(url)
        except BaseException as exc:
            ends.append(type(exc))
            raise

    async def turn(url):
        calls = [asyncio.create_task(wait_on_the_model(url)) for _ in range(6)]
        await asyncio.wait(calls, timeout=0.5)

    with socket.create_server(("127.0.0.1", 0)) as silent, owning_loop.owned_loop() as runner:
        runner.run(turn(f"http://127.0.0.1:{silent.getsockname()[1]}/"))
    assert ends == [asyncio.CancelledError] * 6


def test_model_http_cookies_stay_on_their_login_route(monkeypatch):
    import httpx2

    def response(request):
        return httpx2.Response(200, headers={"Set-Cookie": "sample=first; Path=/"})

    def mock_client():
        return httpx2.AsyncClient(transport=httpx2.MockTransport(response))

    monkeypatch.setattr(chat_completions, "new_http_client", mock_client)

    base_url = "https://proxy.test/v1"
    for name in ("first-proxy", "second-proxy"):
        logins.save_login(logins.Login(
            provider_id=name, sdk_provider_id="openai", provider_base_url=base_url,
            provider_api_key="synthetic-login-key",
        ))

    def model(model_id, provider_id, key):
        route = routing.require(routing.resolve([routing.Ask("flag", model=model_id, provider_id=provider_id, api_key=key)]))
        return model_client.resolve_model(
            route.model, provider_id=route.provider_id, provider_base_url=route.base_url,
            provider_api_key=route.api_key, provider_headers=route.headers,
        )

    async def drive():
        try:
            first = model("first-model", "first-proxy", "synthetic-generic")
            shared = model("second-model", "first-proxy", "synthetic-generic")
            other_login = model("first-model", "second-proxy", "synthetic-generic")
            other_key = model("first-model", "first-proxy", "synthetic-other")
            assert first.provider.api_key == shared.provider.api_key == "synthetic-generic"
            assert other_login.provider.api_key == "synthetic-generic"
            assert other_key.provider.api_key == "synthetic-other"
            client = model_client._http_client(first)
            await client.get(base_url)
            assert model_client._http_client(shared) is client
            assert client.build_request("GET", base_url).headers.get("cookie") == "sample=first"
            for separate in (other_login, other_key):
                assert model_client._http_client(separate).build_request(
                    "GET", base_url,
                ).headers.get("cookie") is None
        finally:
            await model_client.close_shared_http_clients()

    asyncio.run(drive())


def test_client_pool_tracks_effective_login_headers_and_excludes_request_defaults():
    def client(headers, session):
        model = model_client.resolve_model(
            "fixture", provider_id="opencode-go", provider_base_url="https://proxy.test/v1",
            provider_api_key="synthetic", provider_headers=headers,
            request_defaults={"x-opencode-session": session},
        )
        return model_client._http_client(model)

    async def drive():
        try:
            first = client({"X-Account": "a", "x-account": "b"}, "one")
            assert client({"X-Account": "b"}, "two") is first
            assert client({"x-account": "b", "X-Account": "a"}, "three") is not first
        finally:
            await model_client.close_shared_http_clients()

    asyncio.run(drive())


def test_an_open_client_goes_by_the_ca_certificates_there_are_now(tmp_path, monkeypatch):
    import httpx2

    for name in ("other", "server"):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", tmp_path / f"{name}.key",
                        "-out", tmp_path / name, "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                       capture_output=True, check=True)
    trusted = tmp_path / "ca.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(trusted))
    served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    served.load_cert_chain(tmp_path / "server", tmp_path / "server.key")

    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
        writer.close()

    async def drive():
        async with await asyncio.start_server(answer, "127.0.0.1", 0, ssl=served) as server:
            url = f"https://localhost:{server.sockets[0].getsockname()[1]}/"
            for sdk in ("openai", "anthropic"):
                client = model_client._shared_http_client((sdk, sdk, url, "synthetic-key", ()))
                trusted.write_bytes((tmp_path / "other").read_bytes())
                with pytest.raises(httpx2.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                    await client.get(url)
                trusted.write_bytes((tmp_path / "server").read_bytes())
                assert (await client.get(url)).status_code == 204
                trusted.unlink()
                assert (await client.get(url)).status_code == 204
            await model_client.close_shared_http_clients()

    asyncio.run(drive())


def test_concurrent_requests_on_one_client_see_only_their_own_hooks():
    import httpx2

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda request: httpx2.Response(200, text="ok")))
    seen: dict[str, list[str]] = {"a": [], "b": []}

    async def call(name: str, count: int) -> None:
        async def tag(request):
            seen[name].append(request.url.path)

        async with stream_transport.own_responses(client, request_hooks=(tag,)):
            for _ in range(count):
                await client.get(f"http://x/{name}")
                await asyncio.sleep(0)

    async def drive():
        await asyncio.gather(call("a", 3), call("b", 5))
        await client.get("http://x/none")
        await client.aclose()

    asyncio.run(drive())
    assert seen == {"a": ["/a"] * 3, "b": ["/b"] * 5}
