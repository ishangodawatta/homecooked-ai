"""Streamed answers over real sockets, between the caller, gateway and backend.

A body made here must be finite and must await something between its pieces: a
closed connection takes any number of writes at once, so an endless body that
never waits would run for ever.
"""

import asyncio
import contextlib
import gzip
import json
import socket
from urllib.parse import urlsplit

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from conftest import serving, until
from homecooked_ai import app as gateway_app
from homecooked_ai.server import Connection

CHAT = "/v1/chat/completions"
BODY = {"model": "m1", "messages": [], "stream": True}
END = b"0\r\n\r\n"  # the last chunk of a whole answer


@contextlib.asynccontextmanager
async def gateway(h, answer):
    """Serve the gateway, with `answer` as its backend's chat endpoint. Gives its
    address and its open connections."""
    backend = Starlette(routes=[Route(CHAT, answer, methods=["POST"])])
    async with (asyncio.timeout(20), serving(backend) as (url, _),
                httpx.AsyncClient() as h.gw.client):
        h.gw.config.backends["backend"].url = f"{url}/v1"
        async with serving(h.app, http=Connection) as (address, server):
            yield address, server.server_state.connections


@contextlib.asynccontextmanager
async def raw_call(h, address):
    """Send a streaming call and give a function that reads up to n bytes of the
    answer. Unlike an HTTP client, it takes nothing until it is called."""
    loop, url, body = asyncio.get_running_loop(), urlsplit(address), json.dumps(BODY).encode()
    with socket.socket() as sock:
        sock.setblocking(False)
        await loop.sock_connect(sock, (url.hostname, url.port))
        await loop.sock_sendall(
            sock, f"POST {CHAT} HTTP/1.1\r\nHost: gw\r\nAuthorization: Bearer {h.key('raw')}\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        assert await loop.sock_recv(sock, 12) == b"HTTP/1.1 200"
        yield lambda n: loop.sock_recv(sock, n)


async def test_caller_that_stops_reading_loses_its_slot(make, tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", 0.5)
    lock = tmp_path / "gpu.lock"
    lock.touch()
    h = await make(lock_file=str(lock))
    ended = asyncio.Event()

    async def more_than_fits(request: Request):
        async def body():
            try:
                for _ in range(1000):  # 50 MB; the buffers on the way hold a few
                    yield b"SECRET-OUTPUT" * 4096
                    await asyncio.sleep(0.001)
            finally:
                ended.set()
        return StreamingResponse(body(), media_type="text/event-stream")

    async with (gateway(h, more_than_fits) as (address, connections),
                raw_call(h, address) as read):
        slot = h.gw.scheduler.slots["backend"]
        assert slot.running == 1 and h.gw.lock._holders == 1
        await until(lambda: slot.running == 0, timeout=5)
        assert h.gw.lock._holders == 0 and h.gw.memory.held == 0
        assert not h.gw.lock.held_elsewhere()
        await asyncio.wait_for(ended.wait(), 2)  # the backend may stop its work
        await until(lambda: not connections)  # nor does the gateway keep unsent bytes
        # The caller cannot take what it did get for a whole answer.
        tail = b""
        with contextlib.suppress(ConnectionError):
            while chunk := await read(65536):
                tail = (tail + chunk)[-len(END):]
        assert tail != END
    line, = h.log_lines
    assert "status=200" in line and "stream=true" in line and "SECRET" not in line


async def test_slow_but_steady_reader_gets_it_all(h, monkeypatch):
    """At 640 kB a second and a limit of 1 s, it would be cut off if one write
    could wait for 1 MB to be read, as with Linux's usual send buffer."""
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", 1)
    size, piece = 4 * 1024 * 1024, bytes(range(256)) * 256

    async def long(request: Request):
        async def body():
            for _ in range(size // len(piece)):
                yield piece
                await asyncio.sleep(0)
        return StreamingResponse(body(), media_type="text/event-stream")

    async with gateway(h, long) as (address, _), raw_call(h, address) as read:
        got, tail = 0, b""
        while tail != END and (chunk := await read(32 * 1024)):
            got += len(chunk)
            tail = (tail + chunk)[-len(END):]
            await asyncio.sleep(0.05)
        assert tail == END and got > size


async def test_slow_model_does_not_end_the_stream(h, monkeypatch):
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", 0.1)

    async def slow(request: Request):
        async def body():
            for word in (b"data: a\n\n", b"data: b\n\n"):
                await asyncio.sleep(0.4)
                yield word
        return StreamingResponse(body(), media_type="text/event-stream")

    async with gateway(h, slow) as (address, _), httpx.AsyncClient() as caller:
        r = await caller.post(address + CHAT, json=BODY, headers=h.auth(h.key()))
    assert r.content == b"data: a\n\ndata: b\n\n"


@pytest.mark.parametrize("always", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_answers_of_a_compressing_backend_are_readable(h, stream, always):
    """A backend that compresses if asked to, or `always`, whatever it is asked."""
    text = b'data: {"usage": {"prompt_tokens": 42, "completion_tokens": 7}}\n\n'
    asked = []

    async def compressing(request: Request):
        asked.append(request.headers.get("accept-encoding"))
        if always or "gzip" in (asked[-1] or ""):
            return Response(gzip.compress(text), headers={"content-encoding": "gzip"})
        return Response(text)

    async with gateway(h, compressing) as (address, _), httpx.AsyncClient() as caller:
        r = await caller.post(address + CHAT, json={**BODY, "stream": stream},
                              headers=h.auth(h.key()))
    assert r.content == text and "content-encoding" not in r.headers
    assert asked == ["identity"]
    if stream:
        assert "tokens_in=42 tokens_out=7" in h.log_lines[-1]
