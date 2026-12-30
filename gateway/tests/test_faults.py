"""What a failing backend does to the log, the queue and other callers.

Each test runs the real `serve` command as its own process, against a raw-socket
backend, and looks at everything the process writes.
"""

import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import zlib

import pytest

from conftest import until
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
    """Answers each POST with the bytes in `answer`, then waits for the gateway to
    hang up, unless `hangs_up`. GET lists the model m1."""

    def __init__(self):
        self.answer, self.hangs_up = b"", False
        self.heads: list[bytes] = []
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
                await reader.readexactly(int(re.search(rb"(?i)content-length: (\d+)", head)[1]))
                self.open += 1
                try:
                    writer.write(self.answer)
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
async def serve(tmp_path, config=""):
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
           "CONFIG_FILE": str(tmp_path / "config.toml"), "LOG_LEVEL": "debug"}
    with out.open("wb") as f:
        process = subprocess.Popen([sys.executable, "-m", "homecooked_ai.cli", "serve"],
                                   env=env, cwd=tmp_path, stdout=f, stderr=subprocess.STDOUT)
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
        assert "status=200 stream=true" in request
        error, = [line for line in lines if " error " in line]
        assert re.search(r"type=httpx\S*\.\w+Error\b.* at=homecooked_ai/app\.py:\d+", error)


BAD_ADDRESSES = ["http://localhost:port/v1", "http://127.0.0.1:99999/v1", "http://a..b/v1",
                 "http://", "localhost:1/v1"]


@pytest.mark.parametrize("url", BAD_ADDRESSES)
async def test_mistyped_address_harms_no_other_backend(tmp_path, url):
    config = "".join(f'[[backends]]\nname = "{name}"\nurl = "{at}"\n'
                     f'[[models]]\nname = "{name}"\nbackend = "{name}"\n'
                     for name, at in (("bad", url), ("good", "{backend}")))
    async with serve(tmp_path, config) as (gw, backend):
        for stream in (False, True):
            answer = await gw.call({"model": "bad", "stream": stream})
            assert answer.startswith(b"HTTP/1.1 502"), (stream, gw.out.read_text())
            error = json.loads(answer.partition(b"\r\n\r\n")[2])["error"]
            assert (error["type"], error["code"]) == ("server_error", "backend_unavailable")
        await gw.is_idle()
        assert [b["up"] for b in (await gw.status())["backends"]] == [False, True]
        assert " error " not in gw.log()


async def test_backend_cookies_are_not_kept(tmp_path):
    async with serve(tmp_path) as (gw, backend):
        backend.answer = (b"HTTP/1.1 200 OK\r\nSet-Cookie: who=one; Path=/\r\n"
                          b"Connection: close\r\nContent-Length: 2\r\n\r\n{}")
        for key in (0, 1):
            assert b" 200 " in await gw.call({"model": "m1"}, key=key)
        posts = [head.lower() for head in backend.heads if head.startswith(b"POST")]
        assert len(posts) == 2 and not any(b"\r\ncookie:" in head for head in posts)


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
