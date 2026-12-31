"""The web server's connections, set up so that a stalled caller can be noticed."""

from __future__ import annotations

import asyncio
import socket

from uvicorn.protocols.http.auto import AutoHTTPProtocol

# Bytes the kernel may hold for a caller, before its own doubling. Linux lets
# this grow to megabytes, and then takes no more until about a third is free: a
# caller reading steadily at 30 kB a second would look stalled for 30 seconds.
SEND_BUFFER = 256 * 1024


class Connection(AutoHTTPProtocol):
    def connection_made(self, transport: asyncio.Transport) -> None:
        super().connection_made(transport)
        sock = transport.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
        # For TimedWrites, as request.state. Closing would wait for the caller
        # to take what is still unsent; this drops it. uvicorn keeps the open
        # connections in a set.
        self.app_state = {**self.app_state, "drop_connection": transport.abort,
                          "connected": lambda: self in self.connections}
