"""Keeps the whole test suite off the internet: only this machine can be reached.

A test that forgets its stand-in then fails here, instead of sending something to a real
provider. Programs that a test starts are NOT covered: they are processes of their own, so
such a test must keep its program off the internet itself.
"""

import asyncio
import ipaddress
import socket
import sys

_OWN_NAME = socket.gethostname()
try:
    # This machine's addresses in its own network. One test checks that nothing listens there.
    _OWN_ADDRESSES = {found[4][0] for found in socket.getaddrinfo(_OWN_NAME, None)}
except OSError:
    _OWN_ADDRESSES = set()


def _is_this_machine(host):
    host = host.decode("ascii", "replace") if isinstance(host, bytes) else host
    if host in (None, "", "localhost", _OWN_NAME) or host in _OWN_ADDRESSES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _refuse_other_machines(event, arguments):
    if event == "socket.getaddrinfo":
        host = arguments[0]
    elif event in ("socket.gethostbyname", "socket.gethostbyaddr"):
        host = arguments[0]
    elif event in ("socket.connect", "socket.sendto") and isinstance(arguments[1], tuple):
        host = arguments[1][0]
    else:
        return
    if not _is_this_machine(host):
        # An OSError, so the code under test sees an ordinary network failure.
        raise OSError(f"the test suite may not reach {host!r}")


# Python calls this before each of these steps, whichever library takes them. It cannot be
# removed again, and a test that replaces a socket function does not switch it off.
sys.addaudithook(_refuse_other_machines)

if sys.platform == "win32":
    # On Windows, asyncio connects without the step that Python reports.
    _connect = asyncio.ProactorEventLoop.sock_connect

    async def _sock_connect(self, sock, address):
        _refuse_other_machines("socket.connect", (sock, address))
        return await _connect(self, sock, address)

    asyncio.ProactorEventLoop.sock_connect = _sock_connect
