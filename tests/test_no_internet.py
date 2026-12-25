"""The block in tests/conftest.py. The addresses belong to nobody: they are for examples."""

import asyncio
import socket

import pytest

OUTSIDE = "192.0.2.1"
BLOCKED = "the test suite may not reach"


@pytest.mark.parametrize("host", ["api.groq.com", b"api.groq.com", "example.com", OUTSIDE])
def test_no_other_machine_can_be_looked_up(host):
    with pytest.raises(OSError, match=BLOCKED):
        socket.getaddrinfo(host, 443)


@pytest.mark.parametrize("connect", ["connect", "connect_ex"])
def test_no_other_machine_can_be_connected_to(connect):
    # An address in numbers needs no lookup, so it must be stopped at this step.
    with socket.socket() as outside, pytest.raises(OSError, match=BLOCKED):
        outside.settimeout(1)
        getattr(outside, connect)((OUTSIDE, 443))


def test_nothing_can_be_sent_to_another_machine_without_a_connection():
    with socket.socket(type=socket.SOCK_DGRAM) as outside, pytest.raises(OSError, match=BLOCKED):
        outside.sendto(b"x", (OUTSIDE, 53))


def test_asyncio_cannot_connect_to_another_machine():
    # The model client uses asyncio, which has a way of its own on Windows.
    async def connect():
        await asyncio.wait_for(asyncio.open_connection(OUTSIDE, 443), 1)

    with pytest.raises(OSError, match=BLOCKED):
        asyncio.run(connect())


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_this_machine_can_be_reached(host):
    async def connect(port):
        _reader, writer = await asyncio.open_connection(host, port)
        writer.close()

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        socket.create_connection((host, port), timeout=5).close()
        asyncio.run(connect(port))
