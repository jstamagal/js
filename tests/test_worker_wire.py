"""The hub's and a worker's wire (`js.worker_wire`): lines come out whole
however the socket cuts them, a line over the cap is refused on both ends,
and a type a side does not know is ignored."""

import asyncio
import socket

import pytest

from js import worker_wire as wire


def test_lines_cut_anywhere_come_out_whole():
    line = wire.encode({"t": "ops", "seq": 1, "ops": [["append", "héllo\n"]]}) + wire.encode({"t": "status"})
    framer = wire.Framer()

    got = [message for i in range(len(line)) for message in framer.feed(line[i:i + 1])]

    assert got == [{"t": "ops", "seq": 1, "ops": [["append", "héllo\n"]]}, {"t": "status"}]


def test_a_line_over_the_cap_is_dropped_whole_and_the_next_one_read():
    framer = wire.Framer(line_max=64)
    big = b'{"t":"ops","ops":"' + b"x" * 200 + b'"}\n'

    got = []
    for start in range(0, len(big), 50):
        got += framer.feed(big[start:start + 50])
        assert len(framer._buffer) <= 64
    got += framer.feed(b'{"t":"status"}\n')

    assert got == [wire.Refused("over the wire's 64 bytes", len(big) - 1), {"t": "status"}]


def test_a_line_that_is_not_a_typed_object_is_refused():
    got = wire.Framer().feed(b'not json\n[1]\n{"no":"type"}\n\n{"t":"ok"}\n')

    assert [type(item) for item in got] == [wire.Refused] * 3 + [dict]
    assert got[-1] == {"t": "ok"}


def test_a_message_over_the_cap_is_not_sent():
    with pytest.raises(wire.WireError, match="over the wire's 64"):
        wire.encode({"t": "result", "text": "x" * 100}, line_max=64)


async def _pair(handlers_a=None, handlers_b=None, **kwargs):
    left, right = socket.socketpair()
    a = wire.Channel(*await asyncio.open_connection(sock=left), handlers=handlers_a, **kwargs)
    b = wire.Channel(*await asyncio.open_connection(sock=right), handlers=handlers_b, **kwargs)
    return a, b, asyncio.create_task(a.serve()), asyncio.create_task(b.serve())


def test_unknown_types_are_ignored_and_an_unknown_request_gets_an_error():
    async def scenario():
        seen = []

        async def known(message):
            seen.append(message["t"])
            return {"echo": message.get("value")}

        a, b, *serving = await _pair(handlers_b={"known": known})
        await a.send("from_a_newer_js", value=1)
        assert await a.request("known", value=2) == {"t": "reply", "id": 1, "echo": 2}
        with pytest.raises(wire.WireError, match="unknown request type 'later'"):
            await a.request("later")
        await a.close()
        await asyncio.wait_for(asyncio.gather(*serving), 5)
        return seen

    assert asyncio.run(scenario()) == ["known"]


def test_oversized_from_a_peer_is_reported_and_the_channel_goes_on():
    async def scenario():
        refused = []
        a, b, *serving = await _pair(handlers_b={}, on_refused=refused.append, line_max=128)
        # Written past `send`, which would refuse it.
        a.writer.write(b'{"t":"x","pad":"' + b"y" * 500 + b'"}\n')
        with pytest.raises(wire.WireError, match="unknown request type 'ping'"):
            await a.request("ping")
        await a.close()
        await asyncio.wait_for(asyncio.gather(*serving), 5)
        return refused

    refused = asyncio.run(scenario())
    assert [item.why for item in refused] == ["over the wire's 128 bytes"]


def test_a_request_fails_when_its_channel_closes_first():
    async def scenario():
        hold = asyncio.Event()

        async def slow(_message):
            await hold.wait()

        a, b, *serving = await _pair(handlers_b={"slow": slow})
        pending = asyncio.create_task(a.request("slow"))
        await asyncio.sleep(0.05)
        await b.close()
        with pytest.raises(wire.WireError, match="closed before the reply"):
            await asyncio.wait_for(pending, 5)
        await asyncio.wait_for(asyncio.gather(*serving), 5)

    asyncio.run(scenario())
