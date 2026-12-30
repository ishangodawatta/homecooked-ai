#!/usr/bin/env python3
"""Temporary experiment: what the gateway sends to its backend and gives its
caller, seen over raw sockets on both sides. Standard library only, so that no
HTTP library judges itself. Writes results as JSON; compare.py judges them.

    probe.py CODE_DIR IMAGE OUT.json
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import random
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

CODE, IMAGE, OUT = Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3])
sys.path.insert(0, str(CODE / "tests"))
from gateway_rig import HOST, Gateway, docker, request_head  # noqa: E402

CHAT = "/v1/chat/completions"
TLS_PORT = 18443
JSON = b"Content-Type: application/json\r\n"
SSE = b"Content-Type: text/event-stream\r\n"
MARK = "PRIVATE-MARKER"
ANSWER_MARK = b"ANSWER-MARKER"
checks: dict[str, list] = {}   # name: [passed, detail]
same: dict[str, object] = {}   # must be equal for both versions
notes: dict[str, object] = {}  # recorded without a verdict


def check(name: str, ok: bool, detail: object = "") -> None:
    checks[name] = [bool(ok), detail]
    print("ok  " if ok else "FAIL", name, detail, flush=True)


def note(name: str, value: object) -> None:
    notes[name] = value
    print("note", name, value, flush=True)


class Backend:
    """Reads each request, then lets `script(reader, writer)` answer it. The
    script returns True to keep the connection."""

    def __init__(self, port: int, tls: ssl.SSLContext | None = None):
        self.port, self.tls = port, tls
        self.script = answer(b"{}")
        self.requests: list[tuple[bytes, bytes]] = []
        self.connections = 0
        self.read_limit: int | None = None
        self.writers: set[asyncio.StreamWriter] = set()

    async def __aenter__(self) -> "Backend":
        self.server = await asyncio.start_server(self.serve, HOST, self.port, ssl=self.tls)
        return self

    async def __aexit__(self, *_: object) -> None:
        self.server.close()
        for w in list(self.writers):
            w.close()
        await asyncio.sleep(0.05)

    async def serve(self, reader, writer) -> None:
        self.writers.add(writer)
        used = False
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                if head.startswith(b"GET "):
                    body = b'{"data": [{"id": "m"}]}'
                    writer.write(b"HTTP/1.1 200 OK\r\n" + JSON
                                 + b"Content-Length: %d\r\n\r\n" % len(body) + body)
                    continue
                self.connections += not used
                used = True
                size = int(re.search(rb"(?i)content-length: (\d+)", head)[1])
                if self.read_limit:
                    size = min(size, self.read_limit)
                self.requests.append((head, await reader.readexactly(size)))
                if not await self.script(reader, writer):
                    return
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.writers.discard(writer)
            writer.close()


def raw(data: bytes, keep: bool = False):
    async def script(reader, writer):
        writer.write(data)
        await writer.drain()
        return keep
    return script


def answer(body: bytes, head: bytes = JSON, status: bytes = b"200 OK", keep: bool = True):
    return raw(b"HTTP/1.1 " + status + b"\r\n" + head
               + b"Content-Length: %d\r\n\r\n" % len(body) + body, keep)


def chunk(data: bytes) -> bytes:
    return b"%x\r\n" % len(data) + data + b"\r\n"


def pieces(data: bytes, seed: int = 1, most: int = 9000):
    rng, at = random.Random(seed), 0
    while at < len(data):
        n = rng.randint(1, most)
        yield data[at:at + n]
        at += n


def chunked(data: bytes, head: bytes = SSE, most: int = 9000):
    async def script(reader, writer):
        writer.write(b"HTTP/1.1 200 OK\r\n" + head + b"Transfer-Encoding: chunked\r\n\r\n")
        for i, piece in enumerate(pieces(data, most=most)):
            writer.write(chunk(piece))
            await writer.drain()
            if i % 10 == 0:
                await asyncio.sleep(0.001)  # so that pieces do not all merge
        writer.write(b"0\r\n\r\n")
        await writer.drain()
        return True
    return script


def request(stream: bool, text: str = "hi", model: str = "m") -> bytes:
    return json.dumps({"model": model, "stream": stream,
                       "messages": [{"role": "user", "content": f"{MARK} {text}"}]}).encode()


class Answer:
    def __init__(self, data: bytes):
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split()[1]) if data else 0
        self.headers = {k.lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:])}
        self.whole = False
        if self.headers.get("transfer-encoding") == "chunked":
            out = bytearray()
            while b"\r\n" in rest:
                size, _, tail = rest.partition(b"\r\n")
                n = int(size, 16)
                if n == 0:
                    self.whole = True
                    break
                out += tail[:n]
                rest = tail[n + 2:]
            self.body = bytes(out)
        else:
            self.body = rest
            self.whole = len(rest) == int(self.headers.get("content-length", len(rest)))
        try:
            self.code = json.loads(self.body)["error"]["code"]
        except (ValueError, KeyError, TypeError):
            self.code = None

    def view(self) -> list:
        return [self.status, self.headers.get("content-type"), len(self.body),
                hashlib.sha256(self.body).hexdigest()[:16], self.whole, self.code]


async def call(gw: Gateway, body: bytes, timeout: float = 30) -> Answer:
    async def go() -> bytes:
        reader, writer = await asyncio.open_connection(HOST, gw.port, limit=2**20)
        try:
            writer.write(request_head("POST", CHAT, gw.keys["main"], len(body)) + body)
            await writer.drain()
            data = bytearray()
            while part := await reader.read(2**20):
                data += part
        except ConnectionError:
            pass
        finally:
            writer.close()
        return bytes(data)
    try:
        return Answer(await asyncio.wait_for(go(), timeout))
    except asyncio.TimeoutError:
        a = Answer(b"")
        a.code = "PROBE GAVE UP"
        return a


async def status(gw: Gateway) -> dict:
    reader, writer = await asyncio.open_connection(HOST, gw.port)
    writer.write(request_head("GET", "/status", gw.keys["main"], 0))
    data = await reader.read()
    writer.close()
    return json.loads(Answer(data).body)


async def slot_free(gw: Gateway) -> bool:
    for _ in range(40):
        if not (await status(gw))["busy"]:
            return True
        await asyncio.sleep(0.05)
    return False


async def requests_sent(gw: Gateway, be: Backend) -> None:
    odd = ('{ "model":"m",  "stream": %s, "messages":[{"role":"user","content":"caf\\u00e9 \u00e9"}],'
           '"x_unknown": {"a":[1.50, null, 1e3]}, "seed":12345678901234567890 }')
    for stream in ("true", "false"):
        be.script = answer(b"{}")
        await call(gw, (odd % stream).encode())
        head, body = be.requests[-1]
        text = head.decode("latin-1")
        note(f"user-agent, stream={stream}", re.search(r"(?i)user-agent: (.*)\r", text)[1])
        text = re.sub(r"(?i)(user-agent|host): .*\r", r"\1: -\r", text)
        same[f"request to the backend, stream={stream}"] = [text, body.decode()]
        check(f"accept-encoding identity, stream={stream}",
              "accept-encoding: identity\r\n" in text.lower(), text.splitlines())


async def streamed_bytes(gw: Gateway, be: Backend) -> None:
    data = random.Random(7).randbytes(2**20 - 4096) + b"\r\n\0\xff\xfe\r\n\r\n0\r\n\r\ndata: " * 200
    for name, most in (("uneven", 9000), ("tiny", 40)):
        part = data if most > 100 else data[-60000:]
        be.script = chunked(part, most=most)
        for stream in (True, False):
            a = await call(gw, request(stream))
            check(f"awkward bytes unchanged, {name} pieces, stream={stream}",
                  a.body == part and a.whole and a.status == 200, len(a.body))
    be.script = answer(data, SSE)
    a = await call(gw, request(True))
    check("awkward bytes unchanged, with a length", a.body == data and a.whole, len(a.body))

    seen, early = asyncio.Event(), []

    async def one_at_a_time(reader, writer):
        writer.write(b"HTTP/1.1 200 OK\r\n" + SSE + b"Transfer-Encoding: chunked\r\n\r\n"
                     + chunk(b"data: 1\n\n"))
        try:
            await asyncio.wait_for(seen.wait(), 5)
            early.append(True)
        except asyncio.TimeoutError:
            early.append(False)
        writer.write(chunk(b"data: 2\n\n") + b"0\r\n\r\n")
        return True
    be.script = one_at_a_time
    reader, writer = await asyncio.open_connection(HOST, gw.port)
    writer.write(request_head("POST", CHAT, gw.keys["main"], len(request(True))) + request(True))
    await reader.readuntil(b"data: 1\n\n")
    seen.set()
    await reader.readuntil(b"data: 2\n\n")
    writer.close()
    check("an event arrives before the next is sent", early == [True])


async def compressed(gw: Gateway, be: Backend) -> None:
    text = b"".join(b"data: %d %s\n\n" % (i, random.Random(i).randbytes(20).hex().encode())
                    for i in range(5000))
    raw_deflate = zlib.compressobj(wbits=-15)
    plain = {"gzip": (b"gzip", gzip.compress(text)), "deflate": (b"deflate", zlib.compress(text)),
             "raw deflate": (b"deflate", raw_deflate.compress(text) + raw_deflate.flush())}
    z = gzip.compress(text)
    odd = {"two gzip members": (b"gzip", gzip.compress(text[:1000]) + gzip.compress(text[1000:])),
           "truncated gzip": (b"gzip", z[:-2000]), "gzip then rubbish": (b"gzip", z + b"rubbish"),
           "not gzip at all": (b"gzip", text), "br, no decoder installed": (b"br", z)}
    for name, (coding, data) in {**plain, **odd}.items():
        be.script = chunked(data, SSE + b"Content-Encoding: " + coding + b"\r\n", most=3000)
        for stream in (True, False):
            a = await call(gw, request(stream))
            right = a.body == text and a.whole
            if name in plain:
                check(f"{name} readable, stream={stream}", right, a.view())
            else:
                note(f"{name}, stream={stream}", ["whole text" if right else "not the whole text",
                                                  *a.view()])
            await slot_free(gw)


async def callers_leave(gw: Gateway, be: Backend) -> None:
    for when in ("before the first byte, streamed", "before the first byte, whole",
                 "mid-stream, backend quiet", "mid-stream, backend sending"):
        took, free, early = [], 0, 0
        for _ in range(10):
            started, closed = asyncio.Event(), asyncio.Event()

            async def script(reader, writer):
                if when.startswith("mid"):
                    writer.write(b"HTTP/1.1 200 OK\r\n" + SSE + b"Transfer-Encoding: chunked\r\n\r\n"
                                 + chunk(b"data: 1\n\n"))
                started.set()

                async def send():
                    while when.endswith("sending"):
                        writer.write(chunk(b"data: more\n\n"))
                        await writer.drain()
                        await asyncio.sleep(0.02)
                sender = asyncio.create_task(send())
                try:
                    await reader.read(1)
                except OSError:
                    pass
                closed.set()
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                return False
            be.script = script
            reader, writer = await asyncio.open_connection(HOST, gw.port)
            body = request(when != "before the first byte, whole")
            writer.write(request_head("POST", CHAT, gw.keys["main"], len(body)) + body)
            await started.wait()
            if when.startswith("mid"):
                await reader.readuntil(b"data: 1\n\n")
            await asyncio.sleep(0.3)  # control: the gateway must not have hung up already
            early += closed.is_set()
            left = time.monotonic()
            writer.close()
            try:
                await asyncio.wait_for(closed.wait(), 2)
                took.append(round(1000 * (time.monotonic() - left), 2))
            except asyncio.TimeoutError:
                pass
            free += await slot_free(gw)
        check(f"caller leaves {when}: closed within 2 s, slot free", len(took) == free == 10 and not early,
              f"{len(took)} closed, {free} free of 10, {early} closed too early, "
              f"{min(took, default=None)} to {max(took, default=None)} ms")


ODD = {
    "json error 400": (b"HTTP/1.1 400 Bad Request\r\n" + JSON, b'{"error": {"code": "bad"}, "x": 1}'),
    "text error 404": (b"HTTP/1.1 404 Not Found\r\nContent-Type: text/plain\r\n", b"no such model\n"),
    "html error 502": (b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/html; charset=latin-1\r\n",
                       b"<h1>caf\xe9</h1>"),
    "binary error 500": (b"HTTP/1.1 500 X\r\nContent-Type: application/x-any\r\n", bytes(range(256))),
    "empty error 429": (b"HTTP/1.1 429 Too Many\r\nRetry-After: 7\r\n" + JSON, b""),
    "empty error 503": (b"HTTP/1.1 503 \r\n", b""),
    "status 418": (b"HTTP/1.1 418 I'm a teapot\r\n" + JSON, b"{}"),
    "status 599": (b"HTTP/1.1 599 Odd\r\n" + JSON, b"{}"),
    "redirect 302": (b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/\r\n" + JSON, b"{}"),
    "redirect, bad location": (b"HTTP/1.1 302 Found\r\nLocation: http://[bad\r\n" + JSON, b"{}"),
    "no reason": (b"HTTP/1.1 200\r\n" + JSON, b"{}"),
    "no content type": (b"HTTP/1.1 200 OK\r\n", b"{}"),
    "odd charset": (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-7\r\n", b"+AGE-\xff"),
    "latin-1 header": (b"HTTP/1.1 200 OK\r\nX-Odd: caf\xe9\r\n" + JSON, b"{}"),
    "latin-1 content type": (b"HTTP/1.1 200 OK\r\nContent-Type: text/x; n=caf\xe9\r\n", b"{}"),
    "repeated headers": (b"HTTP/1.1 200 OK\r\nX-A: 1\r\nX-A: 2\r\nx-a:\r\n" + JSON, b"{}"),
    "two content types": (b"HTTP/1.1 200 OK\r\n" + JSON + b"Content-Type: text/plain\r\n", b"{}"),
    "folded header": (b"HTTP/1.1 200 OK\r\nX-A: 1\r\n  2\r\n" + JSON, b"{}"),
    "60 kB header": (b"HTTP/1.1 200 OK\r\nX-Big: " + b"x" * 60000 + b"\r\n" + JSON, b"{}"),
    "300 headers": (b"HTTP/1.1 200 OK\r\n" + b"".join(b"X-%d: y\r\n" % i for i in range(300)) + JSON,
                    b"{}"),
    "100 and 103 first": (b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: <a>\r\n\r\n"
                          b"HTTP/1.1 200 OK\r\n" + JSON, b"{}"),
    "150 kB header": (b"HTTP/1.1 200 OK\r\nX-Big: " + b"x" * 150000 + b"\r\n" + JSON, b"{}"),
}


async def odd_answers(gw: Gateway, be: Backend) -> None:
    for stream in (True, False):
        for name, (head, body) in ODD.items():
            be.script = raw(head + b"Content-Length: %d\r\n\r\n" % len(body) + body)
            a = await call(gw, request(stream))
            same[f"{name}, stream={stream}"] = a.view()
            if "error" in name or "status" in name or "redirect" in name:
                last = head.split(b"\r\n")[0]
                check(f"{name} passed through, stream={stream}",
                      a.status == int(last.split()[1]) and a.body == body and a.whole, a.view())
        for name, data in {
                "HTTP/1.0, ends by closing": b"HTTP/1.0 200 OK\r\n" + JSON + b"\r\n{}",
                "HTTP/1.1, ends by closing": b"HTTP/1.1 200 OK\r\n" + JSON + b"\r\n{}",
                "204": b"HTTP/1.1 204 No Content\r\n\r\n",
                "304": b"HTTP/1.1 304 Not Modified\r\n\r\n",
                "length and chunked": b"HTTP/1.1 200 OK\r\n" + JSON + b"Content-Length: 5\r\n"
                                      b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
                "trailers": b"HTTP/1.1 200 OK\r\n" + JSON
                            + b"Transfer-Encoding: chunked\r\n\r\n2;x=y\r\n{}\r\n0\r\nX-T: 1\r\n\r\n",
                "bare line feeds": b"HTTP/1.1 200 OK\nContent-Type: a/b\nContent-Length: 2\n\n{}",
        }.items():
            be.script = raw(data)
            same[f"{name}, stream={stream}"] = (await call(gw, request(stream))).view()


async def failures(gw: Gateway, be: Backend) -> None:
    """The gateway here waits 2 s for its backend."""
    ok = b"HTTP/1.1 200 OK\r\n"

    def silent(data: bytes = b""):
        async def script(reader, writer):
            writer.write(data)
            try:
                await asyncio.wait_for(reader.read(1), 8)
            except (OSError, asyncio.TimeoutError):
                pass
            return False
        return script

    def is_error(a: Answer, status: int, code: str) -> bool:
        return a.status == status and a.code == code and a.whole
    down, slow = (502, "backend_unavailable"), (504, "backend_timeout")
    before = {"no answer": (raw(b""), down), "not HTTP": (raw(b"HELLO\r\n\r\n"), down),
              "half the headers": (raw(ok + b"Content-Ty"), down), "silence": (silent(), slow),
              "silence in the headers": (silent(ok + b"Content-Ty"), slow)}
    after = {"half a body": (raw(ok + JSON + b"Content-Length: 50\r\n\r\n{"), down),
             "chunked without its end": (raw(ok + JSON + b"Transfer-Encoding: chunked\r\n\r\n"
                                             + chunk(b"{")), down),
             "a bad chunk": (raw(ok + JSON + b"Transfer-Encoding: chunked\r\n\r\n" + chunk(b"{")
                                 + ANSWER_MARK + b"\r\n"), down),
             "silence in the body": (silent(ok + JSON + b"Content-Length: 50\r\n\r\n{"), slow)}
    for stream in (True, False):
        for name, (script, wanted) in {**before, **after}.items():
            be.script = script
            started = time.monotonic()
            a = await call(gw, request(stream))
            took = time.monotonic() - started
            free = await slot_free(gw)
            if stream and name in after:
                good = a.status == 200 and a.body == b"{" and not a.whole
            else:
                good = is_error(a, *wanted)
            check(f"{name}, stream={stream}", good and free and took < 5,
                  [a.status, a.code, a.whole, f"slot free {free}", f"{took:.1f} s"])
    await be.__aexit__()
    a = await call(gw, request(False))
    check("connection refused", is_error(a, *down) and await slot_free(gw), a.view())
    with socket.socket() as full:  # takes one connection and answers no more
        full.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        full.bind((HOST, gw.stub_port))
        full.listen(0)
        fillers = [socket.socket() for _ in range(4)]
        for s in fillers:
            s.setblocking(False)
            s.connect_ex((HOST, gw.stub_port))
        started = time.monotonic()
        a = await call(gw, request(False))
        check("connection never accepted", is_error(a, *slow) and await slot_free(gw),
              [a.status, a.code, f"{time.monotonic() - started:.1f} s"])
        for s in fillers:
            s.close()


async def reuse(gw: Gateway, be: Backend) -> None:
    be.connections, be.script = 0, answer(b"{}")
    started = time.monotonic()
    good = sum([(await call(gw, request(False))).status == 200 for _ in range(300)])
    note("300 calls one after another", f"{time.monotonic() - started:.2f} s")
    check("300 calls one after another", good == 300, f"{good} of 300")
    note("connections those calls used", be.connections)
    for pause, name in ((0.1, "100 ms"), (0.001, "1 ms"), (0, "0 ms")):
        be.connections = good = 0
        for _ in range(50):
            be.script = answer(b"{}", keep=False)  # no "Connection: close" to warn of it
            good += (await call(gw, request(False))).status == 200
            await asyncio.sleep(pause)
        if pause == 0.1:
            check("calls 100 ms after the connection closed", good == 50, f"{good} of 50")
        else:
            note(f"calls {name} after the connection closed", f"{good} of 50")


async def recorded(gw: Gateway, be: Backend) -> None:
    be.script = answer(b"{}", JSON + b"Set-Cookie: seen=1; Path=/\r\n")
    await call(gw, request(False))
    be.script = answer(b"{}")
    await call(gw, request(False))
    note("a backend's cookie is sent back with the next caller's request",
         b"cookie: seen=1" in be.requests[-1][0].lower())
    big = request(False, "x" * 8 * 2**20)
    for closes in (True, False):
        seen: dict[str, int] = {}
        for _ in range(10):
            be.read_limit = 65536

            async def early(reader, writer):
                body = b'{"error": {"code": "too_big"}}'
                writer.write(b"HTTP/1.1 413 Too Large\r\n" + JSON
                             + b"Connection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                await writer.drain()
                while not closes and await reader.read(65536):
                    pass
                return False
            be.script = early
            a = await call(gw, big)
            seen[f"{a.status} {a.code}"] = seen.get(f"{a.status} {a.code}", 0) + 1
        note("answer before the upload ends, " + ("then closes" if closes else "then reads on"), seen)
    be.read_limit = None


async def bomb(gw: Gateway, be: Backend) -> None:
    size = 300 * 2**20
    be.script = answer(gzip.compress(bytes(size), 9), SSE + b"Content-Encoding: gzip\r\n")
    before = gw.memory_mib()[0]
    reader, writer = await asyncio.open_connection(HOST, gw.port, limit=2**20)
    writer.write(request_head("POST", CHAT, gw.keys["main"], len(request(True))) + request(True))
    got = 0
    try:
        while part := await asyncio.wait_for(reader.read(2**20), 30):
            got += len(part)
    except (OSError, asyncio.TimeoutError):
        pass
    writer.close()
    note("0.3 MB that unpacks to 300 MiB, streamed",
         f"{got / 2**20:.0f} MiB arrived; memory {before:.0f} MiB, peak {gw.memory_mib()[1]:.0f} MiB")


def logs_clean(gw: Gateway, part: str) -> None:
    done = subprocess.run(["docker", "logs", gw.id], capture_output=True, text=True, timeout=60)
    log = done.stdout + done.stderr
    check(f"no request content in the log, {part}", MARK not in log)
    note(f"tracebacks in the log, {part}", log.count("Traceback"))
    note(f"errors ending them, {part}", sorted(set(re.findall(
        r"(?m)^\s*\|?\s*((?:\w+\.)*\w*(?:Error|Timeout|Exception|Group)\b.*)$", log))))
    note(f"answer bytes in the log, {part}", ANSWER_MARK.decode() in log)


BAD = {"no host": "http://", "no host, with a path": "http:///v1", "no scheme": "localhost:1/v1",
       "bad port": "http://localhost:port/v1"}


def build_variants(work: Path) -> tuple[str, str]:
    """Images from the one under test with a private certificate and configs added."""
    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=work, timeout=60)
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
            "-days", "2", "-subj", "/CN=Probe CA", "-addext", "keyUsage=critical,keyCertSign")
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr",
            "-subj", "/CN=localhost")
    (work / "ext").write_text("subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\n"
                              "authorityKeyIdentifier=keyid\n")
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", "2", "-extfile", "ext", "-out", "leaf.crt")

    def config(name: str, backends: dict[str, str]) -> None:
        (work / name).write_text("".join(
            f'[[backends]]\nname = "{b}"\nurl = "{url}"\n[[models]]\nname = "{b}"\nbackend = "{b}"\n'
            for b, url in backends.items()))
    config("tls.toml", {"private": f"https://localhost:{TLS_PORT}/v1",
                        "public": "https://example.com/v1"})
    for i, url in enumerate(BAD.values()):
        config(f"bad{i}.toml", {"bad": url, "good": f"https://localhost:{TLS_PORT}/v1"})
    names = []
    for tag, extra in (("plain", ""), ("trusted", "COPY ca.crt /usr/local/share/ca-certificates/\n"
                                                  "RUN update-ca-certificates\n")):
        (work / "Dockerfile").write_text(f"FROM {IMAGE}\nCOPY ca.crt *.toml /probe/\n{extra}")
        names.append(f"{IMAGE.split(':')[0]}-probe-{tag}:local")
        subprocess.run(["docker", "build", "--quiet", "--tag", names[-1], str(work)], check=True,
                       timeout=120)
    return names[0], names[1]


async def https(work: Path) -> None:
    plain, trusted = build_variants(work)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(work / "leaf.crt", work / "leaf.key")
    tls = {"CONFIG_FILE": "/probe/tls.toml"}
    async with Backend(TLS_PORT, ctx) as be:
        with Gateway(plain, [], **tls) as gw:
            a = await call(gw, request(False, model="private"))
            check("untrusted certificate refused",
                  a.status == 502 and a.code == "backend_unavailable", a.view())
            a = await call(gw, request(False, model="public"))
            check("public certificate accepted", a.code is None and a.status != 0, a.view())
        with Gateway(plain, [], SSL_CERT_FILE="/probe/ca.crt", **tls) as gw:
            a = await call(gw, request(False, model="private"))
            check("private certificate through SSL_CERT_FILE", a.status == 200, a.view())
        with Gateway(trusted, [], **tls) as gw:
            a = await call(gw, request(False, model="private"))
            note("private certificate in the system's list", [a.status, a.code])
        for i, name in enumerate(BAD):
            with Gateway(plain, [], SSL_CERT_FILE="/probe/ca.crt",
                         CONFIG_FILE=f"/probe/bad{i}.toml") as gw:
                await asyncio.sleep(1)
                a = await call(gw, request(False, model="bad"))
                up = {b["name"]: b["up"] for b in (await status(gw))["backends"]}
                note(f"address with {name}", {"answer": [a.status, a.code],
                                              "slot free": await slot_free(gw),
                                              "good backend after it seen as up": up["good"]})
        assert be.requests


async def main() -> None:
    info = json.loads(docker("image", "inspect", IMAGE))[0]
    note("image size, MiB", round(info["Size"] / 2**20, 2))
    note("packages", json.loads(docker("run", "--rm", IMAGE, "python", "-c",
         "import importlib.metadata as m,json;print(json.dumps(sorted(d.name+' '+d.version"
         " for d in m.distributions())))")))
    note("python and openssl", docker("run", "--rm", IMAGE, "python", "-c",
         "import ssl,sys;print(sys.version.split()[0], ssl.OPENSSL_VERSION)"))
    with Gateway(IMAGE, []) as gw:
        async with Backend(gw.stub_port) as be:
            await asyncio.sleep(10)
            note("idle memory, MiB", round(gw.memory_mib()[0], 1))
            await requests_sent(gw, be)
            await streamed_bytes(gw, be)
            await compressed(gw, be)
            await callers_leave(gw, be)
            await odd_answers(gw, be)
            await reuse(gw, be)
            await recorded(gw, be)
            note("memory at the end, MiB", round(gw.memory_mib()[0], 1))
        logs_clean(gw, "main part")
    with Gateway(IMAGE, [], BACKEND_TIMEOUT_SECONDS=2) as gw:
        async with Backend(gw.stub_port) as be:
            await call(gw, request(False))
            await failures(gw, be)
        logs_clean(gw, "failures")
    with Gateway(IMAGE, []) as gw:
        async with Backend(gw.stub_port) as be:
            await bomb(gw, be)
    with tempfile.TemporaryDirectory() as work:
        await https(Path(work))


asyncio.run(main())
OUT.write_text(json.dumps({"checks": checks, "same": same, "notes": notes}, indent=1))
