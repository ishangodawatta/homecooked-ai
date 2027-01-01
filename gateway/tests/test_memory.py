"""Request bodies must go when their calls end, without the garbage collector.

It runs by the number of objects made, whatever their size, so a few failed calls
could hold far more than MAX_HELD_MB, which no longer counts them.
"""

import asyncio
import contextlib
import gc
import socket
import tracemalloc

import httpx2
import pytest

from conftest import Caller, until

CHAT, JOBS = "/v1/chat/completions", "/v1/jobs"
CALLS, SIZE = 10, 8 * 1024 * 1024
BROKEN_STREAM = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                 b"Transfer-Encoding: chunked\r\n\r\n5\r\ndata:\r\nnot a length\r\n")


@contextlib.contextmanager
def no_collector():
    """Turn the garbage collector off. Gives a function that tells how many bytes
    made since then are still held."""
    enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    tracemalloc.start()
    try:
        yield lambda: tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
        if enabled:
            gc.enable()
        gc.collect()


@contextlib.asynccontextmanager
async def raw_backend(h, answer):
    """Give `h` a backend that takes every call and sends the bytes in `answer`, then
    nothing more. If it is None, connections are refused."""
    async def serve(reader, writer):
        with contextlib.suppress(ConnectionError):
            writer.write(answer)
            while await reader.read(65536):  # until the gateway hangs up
                pass
        writer.close()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))  # without listening, it refuses connections
        server = None if answer is None else await asyncio.start_server(serve, sock=sock)
        h.gw.config.backends["backend"].url = "http://127.0.0.1:%d/v1" % sock.getsockname()[1]
        try:
            async with httpx2.AsyncClient() as h.gw.client:
                yield
        finally:
            if server:
                server.close()


@pytest.mark.parametrize("case, status, answer, limits", [
    ("backend down", 502, None, {}),
    ("run limit", 504, b"", {"max_run": 0.2}),
    ("silent backend", 504, b"", {"backend_timeout": 0.2}),
    ("unknown model", 404, None, {}),
    ("queue full", 503, None, {}),
    ("queue timeout", 503, None, {"max_wait": 0.05}),
    ("caller leaves", 499, b"", {}),
    ("cancelled", None, b"", {}),
    ("failed job", 202, None, {}),
    ("broken stream", 200, BROKEN_STREAM, {}),
])
async def test_failed_calls_do_not_keep_their_bodies(h, capsys, case, status, answer, limits):
    for name, seconds in limits.items():
        object.__setattr__(h.gw.settings, name, seconds)  # the settings are frozen
    slot, key = h.gw.scheduler.slots["backend"], h.key()
    body = {"model": "other" if case == "unknown model" else "m1", "messages": [],
            "stream": case == "broken stream", "pad": "x" * SIZE}
    refused = case.startswith("queue")
    if refused:
        await h.gw.scheduler.acquire("backend", 0, 1)
        # With a backend free, a call is not refused before its body has been read.
        h.gw.scheduler.add_backend("idle", 1)
        if case == "queue full":
            h.gw.scheduler.max_queue = 0
    app = h.app

    async def keep_no_exception(*call):  # as the web server; the caller's task would
        with contextlib.suppress(BaseException):
            await app(*call)

    h.app = keep_no_exception
    async with raw_backend(h, answer):
        with no_collector() as held:
            for _ in range(CALLS):
                caller = Caller(h, JOBS if case == "failed job" else CHAT, key, body)
                if case in ("caller leaves", "cancelled"):
                    await until(lambda: slot.running == 1, timeout=10)
                    await asyncio.sleep(0.05)  # into the call to the backend
                    caller.leave() if case == "caller leaves" else caller.task.cancel()
                await asyncio.wait_for(caller.task, 10)
                assert caller.status == status
                await until(lambda: all(job.finished for job in h.gw.jobs.values()), timeout=10)
            with contextlib.suppress(TimeoutError):  # closed connections take a moment
                await until(lambda: held() < SIZE)
            left = held()
    with capsys.disabled():
        print(f"\n{case}: {left} bytes held after {CALLS} calls of {SIZE} bytes")
    assert left < SIZE  # not even one
    # Each slot and share was given back, and only once, and each call has its line.
    assert slot.running == refused and h.gw.memory.held == 0
    assert len(h.log_lines) == (0 if case == "cancelled" else CALLS)
    if case not in ("cancelled", "failed job"):
        assert all(f"status={status} " in line for line in h.log_lines)
    if case == "failed job":
        assert {job.error["code"] for job in h.gw.jobs.values()} == {"backend_unavailable"}
