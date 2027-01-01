"""Answers over real sockets, between the caller, gateway and backend.

A body made here must be finite and must await something between its pieces: a
closed connection takes any number of writes at once, so an endless body that
never waits would run for ever.
"""

import asyncio
import contextlib
import gc
import gzip
import json
import re
import socket
import tracemalloc
from urllib.parse import urlsplit

import httpx2
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from conftest import Caller, serving, until
from homecooked_ai import app as gateway_app
from homecooked_ai.server import Connection

CHAT = "/v1/chat/completions"
BODY = {"model": "m1", "messages": [], "stream": True}
WHOLE = {**BODY, "stream": False}
END = b"0\r\n\r\n"  # the last chunk of a whole answer


@contextlib.asynccontextmanager
async def gateway(h, answer):
    """Serve the gateway, with `answer` as its backend's chat endpoint. Gives its
    address and its open connections."""
    backend = Starlette(routes=[Route(CHAT, answer, methods=["POST"])])
    async with (asyncio.timeout(20), serving(backend) as (url, _),
                httpx2.AsyncClient() as h.gw.client):
        h.gw.config.backends["backend"].url = f"{url}/v1"
        async with serving(h.app, http=Connection) as (address, server):
            yield address, server.server_state.connections


@contextlib.asynccontextmanager
async def raw_call(h, address, path=CHAT, body=BODY, key=None):
    """Send a call, streaming unless `body` says otherwise, or a GET if it is None.
    Gives a function that reads up to n bytes of the answer. Unlike an HTTP client,
    it takes nothing until it is called."""
    loop, url = asyncio.get_running_loop(), urlsplit(address)
    method = "GET" if body is None else "POST"
    body = b"" if body is None else json.dumps(body).encode()
    with socket.socket() as sock:
        sock.setblocking(False)
        await loop.sock_connect(sock, (url.hostname, url.port))
        await loop.sock_sendall(
            sock, f"{method} {path} HTTP/1.1\r\nHost: gw\r\n"
                  f"Authorization: Bearer {key or h.key('raw')}\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        del body  # for tests that measure memory
        assert await loop.sock_recv(sock, 12) == b"HTTP/1.1 200"
        yield lambda n: loop.sock_recv(sock, n)


@pytest.mark.parametrize("write_seconds, max_run, cut", [(0.5, 1800, "caller"), (30, 1, "limit")])
async def test_caller_that_stops_reading_loses_its_slot(
        make, tmp_path, monkeypatch, write_seconds, max_run, cut):
    """At the limit on one write, or at that on the whole run if it comes first."""
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", write_seconds)
    lock = tmp_path / "gpu.lock"
    lock.touch()
    h = await make(lock_file=str(lock))
    object.__setattr__(h.gw.settings, "max_run", max_run)  # the settings are frozen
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
    assert line.endswith(f" cut={cut}")


async def answer_line(h, status=200, stream=False, cut="") -> int:
    """Wait for the one line of an answer that has ended, cut short by `cut` if that
    is given. Gives its bytes_out."""
    await until(lambda: h.log_lines)
    line, = h.log_lines
    assert f"status={status} stream={str(stream).lower()}" in line and "SECRET" not in line
    assert line.endswith(f" cut={cut}") if cut else " cut=" not in line
    return int(re.search(r" bytes_out=(\d+)", line)[1])


async def finished_job(h, key) -> str:
    """Run a job to its end and give the path to collect it from."""
    r = await h.client.post("/v1/jobs", json=WHOLE, headers=h.auth(key))
    job = h.gw.jobs[r.json()["id"]]
    await until(lambda: job.finished, timeout=10)
    assert job.status == "succeeded"
    return f"/v1/jobs/{job.id}"


@pytest.mark.parametrize("job", [False, True])
async def test_caller_that_stops_reading_does_not_keep_a_whole_answer(h, monkeypatch, job):
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", 0.5)
    size, key = 16 * 1024 * 1024, h.key()  # the buffers on the way hold a few MB at most

    async def large(request: Request):
        return JSONResponse({"text": "x" * size})

    async with gateway(h, large) as (address, connections):
        call = (await finished_job(h, key), None) if job else (CHAT, WHOLE)
        tracemalloc.start()  # a job's result is kept on purpose, so count from here
        try:
            async with raw_call(h, address, *call, key) as read:
                assert h.gw.scheduler.slots["backend"].running == 0
                await until(lambda: not connections, timeout=5)
                gc.collect()
                assert tracemalloc.get_traced_memory()[0] < size / 4
                # The caller can tell that the answer is not whole.
                got = 0
                with contextlib.suppress(ConnectionError):
                    while chunk := await read(65536):
                        got += len(chunk)
                assert got < size
                if not job:  # collecting a job is not logged
                    head = 1000  # more than the headers, which `got` includes
                    assert got - head < await answer_line(h, cut="caller") < size
        finally:
            tracemalloc.stop()


async def test_caller_that_leaves_during_a_whole_answer(h):
    """It is noticed at once, not after WRITE_SECONDS."""
    size = 16 * 1024 * 1024

    async def large(request: Request):
        return Response(b"x" * size)

    async with gateway(h, large) as (address, connections):
        async with raw_call(h, address, body=WHOLE) as read:
            await read(65536)
            assert connections
            assert h.gw.scheduler.slots["backend"].running == 0  # nor does it wait for this
        await until(lambda: not connections, timeout=5)
        assert 0 < await answer_line(h, cut="caller") < size


async def test_caller_that_leaves_before_the_last_event(h):
    """It has read all that was sent, and only the end is missing."""
    start = b"data: SECRET-OUTPUT\n\n"

    async def unfinished(request: Request):
        async def body():
            yield start
            await asyncio.sleep(15)  # cancelled when the gateway hangs up
            yield b"data: [DONE]\n\n"
        return StreamingResponse(body(), media_type="text/event-stream")

    async with gateway(h, unfinished) as (address, _):
        async with raw_call(h, address) as read:
            got = b""
            while start not in got:
                assert (piece := await read(65536))
                got += piece
            assert not h.log_lines
        assert await answer_line(h, stream=True, cut="caller") == len(start)


class StallsAtTheEnd(Caller):
    """Takes the whole body, but not the end of the answer."""

    taken = 0

    async def _send(self, message: dict) -> None:
        if message["type"] == "http.response.body" and not message.get("more_body"):
            await asyncio.Event().wait()
        await super()._send(message)
        self.taken += len(message.get("body", b""))


@pytest.mark.parametrize("stream", [True, False])
async def test_answer_that_lost_only_its_end_is_marked(h, monkeypatch, stream):
    """Its bytes_out is the full size, so nothing else in the line can tell."""
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", 0.1)
    # The fake backend echoes `pad`, so a whole answer is sent in several pieces.
    body = {**BODY, "stream": stream, "pad": "SECRET" * 20_000}
    caller = StallsAtTheEnd(h, CHAT, h.key(), body)
    await asyncio.wait_for(caller.task, 5)
    assert caller.status == 200
    assert await answer_line(h, stream=stream, cut="caller") == caller.taken > 0


@pytest.mark.parametrize("stream", [True, False])
async def test_answer_that_is_cancelled(h, stream):
    """As when the gateway's event loop is stopped."""
    caller = Caller(h, CHAT, h.key(), {**BODY, "stream": stream}, stall="http.response.body")
    await until(lambda: caller.status == 200)
    assert h.gw.scheduler.slots["backend"].running == stream  # only a stream keeps its slot
    caller.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller.task
    assert h.gw.scheduler.slots["backend"].running == 0
    sent = await answer_line(h, stream=stream, cut="shutdown")
    assert stream or sent == 0


async def test_stream_that_the_gateway_fails_to_pass_on(h, monkeypatch):
    def fail(*_):
        raise RuntimeError("SECRET-OUTPUT")

    monkeypatch.setattr(gateway_app.StreamUsage, "feed", fail)
    caller = Caller(h, CHAT, h.key(), BODY)
    with pytest.raises(RuntimeError):
        await caller.task
    await answer_line(h, stream=True, cut="gateway")


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("stream", [True, False])
async def test_complete_answer_has_no_marker(h, stream, fmt):
    h.gw.log.fmt = fmt

    async def fixed(request: Request):
        return Response(b"SECRET-OUTPUT" * 10_000)

    async with gateway(h, fixed) as (address, _), httpx2.AsyncClient() as caller:
        r = await caller.post(address + CHAT, json={**BODY, "stream": stream},
                              headers=h.auth(h.key()))
        assert len(r.content) == 130_000
        await until(lambda: h.log_lines)
    line, = h.log_lines
    assert "130000" in line and "SECRET" not in line
    assert " cut=" not in line and '"cut"' not in line


async def test_whole_answers_arrive_unchanged(h):
    """Of sizes about the gateway's piece size, all on one connection."""
    answer = b""

    async def fixed(request: Request):
        return Response(answer, status_code=400, media_type="application/x-any")

    key = h.key()
    async with gateway(h, fixed) as (address, connections), httpx2.AsyncClient() as caller:
        for size in (0, 1, 65535, 65536, 65537, 131072, 1_000_001):
            answer = (bytes(range(256)) * (size // 256 + 1))[:size]
            r = await caller.post(address + CHAT, json=WHOLE, headers=h.auth(key))
            assert r.status_code == 400 and r.content == answer
            assert r.headers["content-type"] == "application/x-any"
            assert r.headers["content-length"] == str(size)
            assert "transfer-encoding" not in r.headers
            assert len(connections) == 1
            assert await answer_line(h, 400) == size
            h.log_lines.clear()


@pytest.mark.parametrize("stream", [True, False])
async def test_idle_connection_does_not_keep_the_request_body(h, stream):
    """uvicorn keeps the last request's state until the next one or for 5 seconds."""
    size, key = 8 * 1024 * 1024, h.key()
    body = {**BODY, "stream": stream, "pad": "x" * size}
    end = END if stream else b"{}"

    async def short(request: Request):
        async for _ in request.stream():  # and keep none of it
            pass
        if stream:
            return StreamingResponse(iter([b"data: [DONE]\n\n"]))
        return Response(end)

    async with gateway(h, short) as (address, connections):
        tracemalloc.start()  # `body` is there already, so it does not count
        try:
            async with raw_call(h, address, body=body, key=key) as read:
                answer = b""
                while not answer.endswith(end):
                    assert (piece := await read(65536))
                    answer += piece
                await answer_line(h, stream=stream)
                gc.collect()
                held, most = tracemalloc.get_traced_memory()
                assert connections  # still open, so this is the case meant
                assert h.gw.memory.held == 0
                assert most > size and held < size / 4
        finally:
            tracemalloc.stop()


async def test_large_job_result_arrives_unchanged(h):
    result, key = {"text": "\u00e9 x" * 100_000}, h.key()

    async def large(request: Request):
        return JSONResponse(result)

    async with gateway(h, large) as (address, _), httpx2.AsyncClient() as caller:
        path = await finished_job(h, key)
        r = await caller.get(address + path, headers=h.auth(key))
    assert r.status_code == 200 and r.json()["result"] == result
    assert r.headers["content-type"] == "application/json"
    assert r.headers["content-length"] == str(len(r.content))


@pytest.mark.parametrize("stream", [True, False])
async def test_slow_but_steady_reader_gets_it_all(h, monkeypatch, stream):
    """At 640 kB a second and a limit of 1 s, it would be cut off if one write
    could wait for 1 MB to be read, as with Linux's usual send buffer."""
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", 1)
    size, piece = 4 * 1024 * 1024, bytes(range(256)) * 256
    whole = piece * (size // len(piece) - 1) + piece[:-4] + b"LAST"

    async def long(request: Request):
        if not stream:
            return Response(whole)

        async def body():
            for _ in range(size // len(piece)):
                yield piece
                await asyncio.sleep(0)
        return StreamingResponse(body(), media_type="text/event-stream")

    async with (gateway(h, long) as (address, _),
                raw_call(h, address, body={**BODY, "stream": stream}) as read):
        answer, end = bytearray(), END if stream else b"LAST"
        while not answer.endswith(end) and (chunk := await read(32 * 1024)):
            answer += chunk
            await asyncio.sleep(0.05)
        assert answer.endswith(END if stream else b"\r\n\r\n" + whole)
        assert len(answer) > size


async def test_slow_model_does_not_end_the_stream(h, monkeypatch):
    monkeypatch.setattr(gateway_app, "WRITE_SECONDS", 0.1)

    async def slow(request: Request):
        async def body():
            for word in (b"data: a\n\n", b"data: b\n\n"):
                await asyncio.sleep(0.4)
                yield word
        return StreamingResponse(body(), media_type="text/event-stream")

    async with gateway(h, slow) as (address, _), httpx2.AsyncClient() as caller:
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

    async with gateway(h, compressing) as (address, _), httpx2.AsyncClient() as caller:
        r = await caller.post(address + CHAT, json={**BODY, "stream": stream},
                              headers=h.auth(h.key()))
    assert r.content == text and "content-encoding" not in r.headers
    assert asked == ["identity"]
    if stream:
        assert "tokens_in=42 tokens_out=7" in h.log_lines[-1]
