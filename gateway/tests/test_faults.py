"""What a failing backend does to the log, the queue and other callers.

Each test runs the real `serve` command as its own process, against a raw-socket
backend, and looks at everything the process writes.
"""

import asyncio
import contextlib
import itertools
import json
import os
import re
import signal
import socket
import subprocess
import sys
import zlib

import httpx2
import pytest

from conftest import until
from homecooked_ai import app as gateway_app
from homecooked_ai.keys import KeyStore

CHAT = "/v1/chat/completions"
PROMPT, ANSWER = "PROMPT-MARKER", b"ANSWER-MARKER"
END = b"0\r\n\r\n"  # the last chunk of a whole answer
STREAM = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
CHUNKED = STREAM + b"Transfer-Encoding: chunked\r\n"
FIRST = b"data: first\n\n"


def chunk(data: bytes) -> bytes:
    return b"%x\r\n%s\r\n" % (len(data), data)


class Backend:
    """Answers each POST with the bytes in `answer`, then those in `trickle`, one item
    every `pause` seconds, then waits for the gateway to hang up, unless `hangs_up`.
    GET lists the model m1."""

    def __init__(self):
        self.answer, self.hangs_up = b"", False
        self.trickle, self.pause = (), 0.1
        self.heads: list[bytes] = []
        self.bodies: list[bytes] = []  # of the POSTs
        self.open = 0  # connections with an answer that the gateway has not closed

    async def serve(self, reader, writer):
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            head = await reader.readuntil(b"\r\n\r\n")
            self.heads.append(head)
            if head.startswith(b"GET"):
                body = b'{"data": [{"id": "m1"}]}'
                writer.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: who=poll\r\nConnection: close\r\n"
                             b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
            else:
                size = int(re.search(rb"(?i)content-length: (\d+)", head)[1])
                self.bodies.append(await reader.readexactly(size))
                self.open += 1
                trickle = self.trickle
                try:
                    writer.write(self.answer)
                    await writer.drain()
                    for piece in trickle:
                        await asyncio.sleep(self.pause)
                        writer.write(piece)
                        await writer.drain()
                    if not self.hangs_up:
                        await reader.read(1)
                finally:
                    self.open -= 1
        writer.close()


class Served:
    def __init__(self, port, keys, out):
        self.port, self.out = port, out
        self.keys = [keys.add("one"), keys.add("two")]

    async def call(self, body=None, path=CHAT, key=0) -> bytes:
        """The whole answer as it came over the socket."""
        data = b"" if body is None else json.dumps(
            {"messages": [{"role": "user", "content": PROMPT}], **body}).encode()
        async with asyncio.timeout(10):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(f"{'GET' if body is None else 'POST'} {path} HTTP/1.1\r\nHost: gw\r\n"
                         f"Connection: close\r\nAuthorization: Bearer {self.keys[key]}\r\n"
                         f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            answer = await reader.read()
            writer.close()
            return answer

    async def status(self) -> dict:
        return json.loads((await self.call(path="/status")).partition(b"\r\n\r\n")[2])

    async def is_idle(self):
        """The slot and the lock are free, each given back once."""
        for _ in range(100):
            status = await self.status()
            if not status["busy"]:
                break
            await asyncio.sleep(0.02)
        assert [b["running"] for b in status["backends"]] == [0] * len(status["backends"])
        assert not status["lock"]["held_elsewhere"]

    def log(self) -> str:
        """All the process has written; checked for what must never be there."""
        text = self.out.read_text()
        for secret in (PROMPT, ANSWER.decode(), *self.keys):
            assert secret not in text
        assert "Traceback" not in text
        return text


@contextlib.asynccontextmanager
async def serve(tmp_path, config="", **settings):
    """A backend and a gateway in front of it. `config` may name {backend}."""
    backend = Backend()
    server = await asyncio.start_server(backend.serve, "127.0.0.1", 0)
    url = "http://127.0.0.1:%d/v1" % server.sockets[0].getsockname()[1]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "config.toml").write_text(config.replace("{backend}", url))
    (tmp_path / "lock").touch()
    out = tmp_path / "out"
    gw = Served(port, KeyStore(str(tmp_path / "keys.json")), out)
    env = {"PATH": os.environ["PATH"], "GATEWAY_PORT": str(port), "BACKEND_URL": url,
           "KEYS_FILE": str(tmp_path / "keys.json"), "LOCK_FILE": str(tmp_path / "lock"),
           "CONFIG_FILE": str(tmp_path / "config.toml"), "LOG_LEVEL": "debug", **settings}
    with out.open("wb") as f:
        process = subprocess.Popen([sys.executable, "-m", "homecooked_ai.cli", "serve"],
                                   env=env, cwd=tmp_path, stdout=f, stderr=subprocess.STDOUT)
    gw.process = process
    try:
        async with asyncio.timeout(10):
            while True:
                with contextlib.suppress(OSError):
                    if b" 200 " in await gw.call(path="/health"):
                        break
                assert process.poll() is None, out.read_text()
                await asyncio.sleep(0.05)
        yield gw, backend
    finally:
        process.kill()
        process.wait()
        server.close()


_zip = zlib.compressobj(wbits=31)  # gzip
# All of FIRST can be read from this, and what follows is never valid: the next
# block would begin with ANSWER, whose length fields do not match.
ZIPPED_START = _zip.compress(FIRST) + _zip.flush(zlib.Z_SYNC_FLUSH)
BROKEN_STREAMS = {
    "malformed chunk": (CHUNKED + b"\r\n" + chunk(FIRST) + ANSWER + b"\r\n", False),
    "broken connection": (CHUNKED + b"\r\n" + chunk(FIRST) + b"ff\r\n" + ANSWER, True),
    "bad compressed data": (CHUNKED + b"Content-Encoding: gzip\r\n\r\n" + chunk(ZIPPED_START)
                            + chunk(ANSWER) + END, False),
}


@pytest.mark.parametrize("fault", BROKEN_STREAMS)
async def test_broken_stream_leaves_no_content_in_the_log(tmp_path, fault):
    async with serve(tmp_path) as (gw, backend):
        backend.answer, backend.hangs_up = BROKEN_STREAMS[fault]
        answer = await gw.call({"model": "m1", "stream": True})
        assert answer.startswith(b"HTTP/1.1 200") and FIRST in answer
        assert not answer.endswith(END)  # it cannot pass for a whole one
        await gw.is_idle()
        await until(lambda: backend.open == 0)
        lines = gw.log().splitlines()
        request, = [line for line in lines if " request " in line]
        assert "status=200 stream=true" in request and request.endswith(" cut=backend")
        error, = [line for line in lines if " error " in line]
        assert re.search(r"type=httpx2\S*\.\w+Error\b.* at=homecooked_ai/app\.py:\d+", error)


NOT_ASCII = "KEY-MARKER-\u00e9"
# Address, key and the kind of exception, if it is one that no working server gives.
BAD_BACKENDS = [("http://localhost:port/v1", "", "httpx2.InvalidURL"),
                ("http://127.0.0.1:99999/v1", "", "OverflowError"),
                ("http://a..b/v1", "", ""),
                ("http://", "", r"\S+"),
                ("localhost:1/v1", "", "httpx2.UnsupportedProtocol"),
                ("{backend}", NOT_ASCII, "UnicodeEncodeError")]


@pytest.mark.parametrize("url, secret, kind", BAD_BACKENDS)
async def test_mistyped_backend_harms_no_other(tmp_path, url, secret, kind):
    config = "".join(f'[[backends]]\nname = "{name}"\nurl = "{at}"\napi_key_env = "{key}"\n'
                     f'[[models]]\nname = "{name}"\nbackend = "{name}"\n'
                     for name, at, key in (("bad", url, "BAD_KEY"), ("good", "{backend}", "NO_KEY")))
    async with serve(tmp_path, config, BAD_KEY=secret) as (gw, backend):
        for stream in (False, True):
            answer = await gw.call({"model": "bad", "stream": stream})
            assert answer.startswith(b"HTTP/1.1 502"), (stream, gw.out.read_text())
            error = json.loads(answer.partition(b"\r\n\r\n")[2])["error"]
            assert (error["type"], error["code"]) == ("server_error", "backend_unavailable")
        await gw.is_idle()
        assert [b["up"] for b in (await gw.status())["backends"]] == [False, True]
        assert "KEY-MARKER" not in gw.log() and url not in gw.log()
        errors = [line for line in gw.log().splitlines() if " error " in line]
        if kind:  # one from the health check, one from each call
            assert len(errors) == 3
            for line in errors:
                assert re.search(rf" type={kind} .*at=homecooked_ai/app\.py:\d+", line), line
        else:
            assert not errors


async def test_backend_cookies_are_not_kept(tmp_path):
    async with serve(tmp_path) as (gw, backend):
        backend.answer = (b"HTTP/1.1 200 OK\r\nSet-Cookie: who=one; Path=/\r\n"
                          b"Connection: close\r\nContent-Length: 2\r\n\r\n{}")
        for key in (0, 1):
            assert b" 200 " in await gw.call({"model": "m1"}, key=key)
        posts = [head.lower() for head in backend.heads if head.startswith(b"POST")]
        assert len(posts) == 2 and not any(b"\r\ncookie:" in head for head in posts)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("letters", [0, 300_000])
async def test_backend_is_told_the_length_of_the_body(tmp_path, stream, letters):
    """Not sent in chunks, which some backends do not read."""
    call = {"model": "m1", "stream": stream, "pad": "\u00e9" * letters}
    async with serve(tmp_path) as (gw, backend):
        backend.answer = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
        assert (await gw.call(call)).startswith(b"HTTP/1.1 200")
        await gw.is_idle()
        head, = [head.lower() for head in backend.heads if head.startswith(b"POST")]
        body, = backend.bodies
        assert re.findall(rb"\r\ncontent-length: *(\d+)", head) == [b"%d" % len(body)]
        assert b"\r\ntransfer-encoding:" not in head
        # All of it: a length too small would leave the end of the JSON out.
        assert json.loads(body) == {"messages": [{"role": "user", "content": PROMPT}], **call}


@pytest.mark.parametrize("stream", [True, False])
async def test_any_content_type_is_passed_on(tmp_path, stream):
    """One that Latin-1 cannot hold once decoded, so the bytes must stay as they are."""
    kind = 'application/x-any; name="\u2026"'.encode()
    async with serve(tmp_path) as (gw, backend):
        backend.answer = (b"HTTP/1.1 200 OK\r\nContent-Type: " + kind
                          + b"\r\nContent-Length: 2\r\n\r\n{}")
        answer = await gw.call({"model": "m1", "stream": stream})
        await gw.is_idle()
        assert answer.startswith(b"HTTP/1.1 200") and b"content-type: " + kind in answer
        assert " error " not in gw.log()


async def test_shutdown_waits_for_a_whole_answer_to_be_read(tmp_path):
    body = ANSWER * 1024 * 1024  # the buffers on the way hold a few MB at most
    async with serve(tmp_path) as (gw, backend), asyncio.timeout(20):
        backend.answer = whole(body)
        reader, writer = await asyncio.open_connection("127.0.0.1", gw.port)
        writer.write(f"POST {CHAT} HTTP/1.1\r\nHost: gw\r\nAuthorization: Bearer {gw.keys[0]}\r\n"
                     "Content-Length: 15\r\n\r\n".encode() + b'{"model": "m1"}')
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        await gw.is_idle()  # the slot does not wait for the caller
        gw.process.send_signal(signal.SIGTERM)
        with contextlib.suppress(ConnectionError):
            while True:  # until it takes no new connections
                (await asyncio.open_connection("127.0.0.1", gw.port))[1].close()
                await asyncio.sleep(0.02)
        assert await reader.readexactly(len(body)) == body
        await asyncio.to_thread(gw.process.wait, 10)
        writer.close()
        line, = [line for line in gw.log().splitlines() if " request " in line]
        assert "status=200 stream=false" in line and f" bytes_out={len(body)}" in line
        assert " cut=" not in line


DEEP = 100_000  # levels, far more than Python reads
UNUSABLE_ANSWERS = {
    "nested too deeply": b'{"a": "%s", "b": %s%s}' % (ANSWER, b"[" * DEEP, b"]" * DEEP),
    "not a number": b'{"a": "%s", "b": NaN}' % ANSWER,
    "half a character": b'{"a": "%s", "b": "\\ud800"}' % ANSWER,
}


async def finished_job(gw: Served) -> dict:
    """The job left by a new submission, once it has ended."""
    answer = await gw.call({"model": "m1"}, path="/v1/jobs")
    assert answer.startswith(b"HTTP/1.1 202")
    path = "/v1/jobs/" + json.loads(answer.partition(b"\r\n\r\n")[2])["id"]
    for _ in range(300):
        answer = await gw.call(path=path)
        assert answer.startswith(b"HTTP/1.1 200"), gw.out.read_text()
        job = json.loads(answer.partition(b"\r\n\r\n")[2])
        if job["finished"]:
            break
        await asyncio.sleep(0.02)
    assert job["status"] in ("succeeded", "failed")
    return job


def whole(body: bytes, status=b"200 OK") -> bytes:
    return (b"HTTP/1.1 %s\r\nContent-Type: application/json\r\nConnection: close\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (status, len(body), body))


@pytest.mark.parametrize("fault", UNUSABLE_ANSWERS)
@pytest.mark.parametrize("status", [200, 500])
async def test_job_ends_whatever_the_answer(tmp_path, fault, status):
    body = UNUSABLE_ANSWERS[fault]
    if status == 500:
        body = b'{"error": %s}' % body
    async with serve(tmp_path) as (gw, backend):
        backend.answer = whole(body, b"%d X" % status)
        job = await finished_job(gw)
        assert job["status"] == "failed" and job["result"] is None
        assert (job["error"]["code"], job["error"]["status"]) == ("backend_error", status)
        await gw.is_idle()
        error, = [line for line in gw.log().splitlines() if " error " in line]
        assert " at=homecooked_ai/app.py:" in error
        # A caller who waits for the answer gets it as it is.
        assert (await gw.call({"model": "m1"})).endswith(body)
        backend.answer = whole(b"{}")
        assert (await finished_job(gw))["status"] == "succeeded"
        gw.log()


async def test_job_ends_if_it_cannot_start(tmp_path):
    lock = tmp_path / "lock"
    async with serve(tmp_path) as (gw, backend):
        backend.answer = whole(b"{}")
        lock.unlink()
        lock.mkdir()  # cannot be opened as a file
        job = await finished_job(gw)
        assert job["status"] == "failed" and job["started"] is None
        assert (job["error"]["code"], job["error"]["status"]) == ("internal_error", 500)
        await gw.is_idle()
        error, = [line for line in gw.log().splitlines() if " error " in line]
        assert " type=IsADirectoryError errno=EISDIR " in error
        assert " at=homecooked_ai/scheduler.py:" in error
        lock.rmdir()
        assert (await finished_job(gw))["status"] == "succeeded"


# --- Limits on one backend call -----------------------------------------------

JSON_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
# Answers that never end, though something always arrives: the start, and what is
# then sent over and over.
ENDLESS_HEAD = JSON_HEAD, b"X-Wait: 1\r\n"
ENDLESS_BODY = (JSON_HEAD + b"Transfer-Encoding: chunked\r\n\r\n" + chunk(b'{"a": "' + ANSWER),
                chunk(b" "))
ENDLESS_STREAM = CHUNKED + b"\r\n" + chunk(FIRST), chunk(b": " + ANSWER + b"\n\n")


def go_on(backend: Backend, endless) -> None:
    backend.answer, backend.trickle = endless[0], itertools.repeat(endless[1])


async def next_call_works(gw: Served, backend: Backend) -> None:
    await gw.is_idle()
    await until(lambda: backend.open == 0)  # the gateway has hung up
    backend.answer, backend.trickle = whole(b"{}"), ()
    assert (await gw.call({"model": "m1"})).startswith(b"HTTP/1.1 200")


def is_504(answer: bytes) -> bool:
    error = json.loads(answer.partition(b"\r\n\r\n")[2])["error"]
    return (answer.startswith(b"HTTP/1.1 504")
            and (error["type"], error["code"]) == ("server_error", "backend_timeout"))


@pytest.mark.parametrize("stream, endless", [
    (False, ENDLESS_BODY), (False, ENDLESS_HEAD), (True, ENDLESS_HEAD)],
    ids=["whole answer", "whole answer's head", "stream's head"])
async def test_call_that_goes_on_gets_504(tmp_path, stream, endless):
    async with serve(tmp_path, MAX_RUN_SECONDS="1") as (gw, backend):
        go_on(backend, endless)
        assert is_504(await gw.call({"model": "m1", "stream": stream}))
        await next_call_works(gw, backend)
        first, _ = [line for line in gw.log().splitlines() if " request " in line]
        assert f"status=504 stream={str(stream).lower()}" in first and " cut=" not in first
        assert " error " not in gw.log()


async def test_stream_that_goes_on_is_cut_short(tmp_path):
    async with serve(tmp_path, MAX_RUN_SECONDS="1") as (gw, backend):
        go_on(backend, ENDLESS_STREAM)
        answer = await gw.call({"model": "m1", "stream": True})
        assert answer.startswith(b"HTTP/1.1 200") and FIRST in answer
        assert not answer.endswith(END)  # it cannot pass for a whole one
        await next_call_works(gw, backend)
        first, _ = [line for line in gw.log().splitlines() if " request " in line]
        assert "status=200 stream=true" in first and first.endswith(" cut=limit")
        assert int(re.search(r"run_ms=(\d+)", first)[1]) >= 900
        error, = [line for line in gw.log().splitlines() if " error " in line]
        assert re.search(r" type=TimeoutError .*at=homecooked_ai/app\.py:\d+", error)


async def test_job_that_goes_on_fails(tmp_path):
    async with serve(tmp_path, MAX_RUN_SECONDS="1") as (gw, backend):
        go_on(backend, ENDLESS_BODY)
        job = await finished_job(gw)
        assert job["status"] == "failed" and job["result"] is None
        assert (job["error"]["code"], job["error"]["status"]) == ("backend_timeout", 504)
        await next_call_works(gw, backend)
        assert sum(" job " in line for line in gw.log().splitlines()) == 1
        assert " error " not in gw.log()


async def test_time_in_the_queue_is_not_run_time(tmp_path):
    async with serve(tmp_path, MAX_RUN_SECONDS="2") as (gw, backend):
        go_on(backend, ENDLESS_BODY)
        first = asyncio.create_task(gw.call({"model": "m1"}))
        await until(lambda: backend.open == 1)
        # Waits 2 s, then runs for 1 s.
        backend.answer, backend.trickle = b"", [b""] * 9 + [whole(b"{}")]
        second = await gw.call({"model": "m1"})
        assert is_504(await first)
        assert second.startswith(b"HTTP/1.1 200") and second.endswith(b"{}")


@pytest.mark.parametrize("stream", [True, False])
async def test_long_answer_without_a_long_silence_is_whole(tmp_path, stream):
    """It takes longer than the limit on silence, and no total is set."""
    async with serve(tmp_path, BACKEND_TIMEOUT_SECONDS="2") as (gw, backend):
        head = CHUNKED if stream else JSON_HEAD + b"Transfer-Encoding: chunked\r\n"
        backend.answer, backend.pause = head + b"\r\n", 0.5
        backend.trickle = [chunk(b"%d" % n) for n in range(5)] + [END]
        answer = await gw.call({"model": "m1", "stream": stream})
        assert answer.startswith(b"HTTP/1.1 200")
        if stream:
            assert answer.endswith(chunk(b"4") + END)
        else:
            assert answer.endswith(b"\r\n\r\n01234")
        await gw.is_idle()
        assert " error " not in gw.log()


async def test_silent_backend_is_given_up(tmp_path):
    async with serve(tmp_path, BACKEND_TIMEOUT_SECONDS="1") as (gw, backend):
        for stream in (False, True):
            assert is_504(await gw.call({"model": "m1", "stream": stream}))
        backend.answer = ENDLESS_BODY[0]
        assert is_504(await gw.call({"model": "m1"}))
        assert (await finished_job(gw))["error"]["code"] == "backend_timeout"
        assert " error " not in gw.log()
        backend.answer = ENDLESS_STREAM[0]
        answer = await gw.call({"model": "m1", "stream": True})
        assert FIRST in answer and not answer.endswith(END)
        await next_call_works(gw, backend)
        error, = [line for line in gw.log().splitlines() if " error " in line]
        assert " type=httpx2.ReadTimeout " in error
        cut, = [line for line in gw.log().splitlines() if " cut=" in line]
        assert "status=200 stream=true" in cut and cut.endswith(" cut=limit")


@pytest.mark.parametrize("endless", [ENDLESS_HEAD, ENDLESS_BODY], ids=["head", "body"])
async def test_health_check_that_goes_on_is_given_up(make, monkeypatch, caplog, endless):
    """Its backend is down, and the next one is still checked."""
    monkeypatch.setattr(gateway_app, "CHECK_SECONDS", 1, raising=False)
    hung_up = asyncio.Event()

    async def go_on_listing(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        with contextlib.suppress(ConnectionError):
            writer.write(endless[0])
            while True:
                writer.write(endless[1])
                await writer.drain()
                await asyncio.sleep(0.05)
        hung_up.set()
        writer.close()

    servers = [await asyncio.start_server(serve, "127.0.0.1", 0)
               for serve in (go_on_listing, Backend().serve)]
    h = await make({"backends": [
        {"name": name, "url": "http://127.0.0.1:%d/v1" % server.sockets[0].getsockname()[1]}
        for name, server in zip(("slow", "good"), servers)]})
    slow, good = h.gw.config.backends.values()
    slow.up, good.up = True, False
    try:
        async with httpx2.AsyncClient() as h.gw.client:
            async with asyncio.timeout(10):
                await h.gw.poll_backends()
            assert (slow.up, good.up) == (False, True)
            await asyncio.wait_for(hung_up.wait(), 5)  # while the client is still open
    finally:
        for server in servers:
            server.close()
    # A slow backend is no fault of the gateway's, so it gets no error line.
    assert not [r for r in caplog.records if r.name == "homecooked_ai"]


def test_nothing_else_writes_exception_text():
    """Whatever fails in the process `serve` runs: a task nobody waits for, a
    callback, a finaliser, a library's log message."""
    code = """if True:
        import asyncio, errno, gc, logging, uvicorn
        from homecooked_ai.cli import main

        async def fail():
            raise ValueError("ANSWER-MARKER")

        class Finaliser:
            def __del__(self):
                raise KeyError("ANSWER-MARKER")

        async def faults():
            task = asyncio.create_task(fail())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            del task
            gc.collect()
            asyncio.get_running_loop().call_soon(int, "ANSWER-MARKER")
            await asyncio.sleep(0)
            Finaliser()
            logging.getLogger("uvicorn.error").error("Failed: %s", "ANSWER-MARKER")
            logging.getLogger("uvicorn.error").error(OSError(errno.EADDRINUSE, "ANSWER-MARKER"))

        def run(app, **options):  # instead of serving: set up the log as uvicorn does
            uvicorn.Config(app, **options)
            asyncio.run(faults())

        uvicorn.run = run
        main(["serve"])
    """
    done = subprocess.run([sys.executable, "-c", code], env={"PATH": os.environ["PATH"]},
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=20)
    assert done.returncode == 0, done.stdout
    assert ANSWER.decode() not in done.stdout and "Traceback" not in done.stdout
    lines = done.stdout.splitlines()
    assert len(lines) == 5 and all(" error error source=" in line for line in lines)
    for kind, line in zip(("ValueError", "ValueError", "KeyError", "", "OSError"), lines):
        assert f"type={kind}" in line if kind else "type=" not in line
    assert "errno=EADDRINUSE" in lines[4]
