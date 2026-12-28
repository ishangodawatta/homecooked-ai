"""Shared parts of the gateway container tests: a temporary gateway container,
a stub model server, a small HTTP client and a /health prober.

Linux only: it uses host networking and reads the gateway's memory from /proc.
Standard library only. Everything it makes (container, keys, lock file) is its
own and is removed at the end; no model server, .env or running gateway is used.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.client
import json
import math
import multiprocessing
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

HOST = "127.0.0.1"
IMAGE = "homecooked-ai-gateway:local"
MIB = 1024 * 1024
MEMORY_CAP_MIB = 1536  # the container is killed above this; swap is not allowed
MODEL, OTHER_MODEL = "stub-a", "stub-b"
PACKAGE = Path(__file__).resolve().parent.parent / "gateway" / "homecooked_ai"
# Run in the container: hashes of the installed package, to compare with ours.
HASHES = ("import hashlib,json,pathlib,homecooked_ai as h;"
          "print(json.dumps({p.name: hashlib.sha256(p.read_bytes()).hexdigest()"
          " for p in pathlib.Path(h.__file__).parent.glob('*.py')}))")


class CannotRun(Exception):
    """The test could not be set up, so it says nothing about the gateway."""


class Report:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, ok: bool, what: str, detail: object = "") -> None:
        self.failed += not ok
        print(f"{'PASS' if ok else 'FAIL'} {what}{f': {detail}' if detail != '' else ''}",
              flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise CannotRun(f"docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


class Gateway:
    """A gateway container with its own port, keys and lock file."""

    def __init__(self, image: str, labels: list[str], lock: bool = False,
                 one_use_keys: int = 0, **env: object):
        """`one_use_keys` adds keys "one-use-0", ... of one request a minute."""
        self.image, self.labels, self.lock, self.env = image, labels, lock, env
        self.one_use_keys = one_use_keys
        self.port, self.stub_port = free_port(), free_port()
        self.name = f"gateway-test-{secrets.token_hex(4)}"
        self.id = ""
        self.keys: dict[str, str] = {}

    def __enter__(self) -> "Gateway":
        self._tmp = tempfile.TemporaryDirectory(prefix="gateway-test-")
        try:
            self._start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _start(self) -> None:
        state = Path(self._tmp.name)
        self.lock_path = state / "lock"
        self.lock_path.touch()
        entries = []
        one_use = [(f"one-use-{i}", ["*"], 1) for i in range(self.one_use_keys)]
        for name, models, rpm in [("main", ["*"], 0), ("limited", [MODEL], 10), *one_use]:
            key = self.keys[name] = "hck_" + secrets.token_urlsafe(32)
            entries.append({"name": name, "sha256": hashlib.sha256(key.encode()).hexdigest(),
                            "models": models, "rpm": rpm, "priority": 0})
        keys_file = state / "keys.json"
        keys_file.write_text(json.dumps({"version": 1, "keys": entries}))
        keys_file.chmod(0o600)

        env = {"GATEWAY_HOST": HOST, "GATEWAY_PORT": self.port,
               "BACKEND_URL": f"http://{HOST}:{self.stub_port}/v1",
               "KEYS_FILE": "/test/keys.json", "CONFIG_FILE": "/test/none.toml",
               "LOCK_FILE": "/test-lock" if self.lock else "", **self.env}
        # An image built by Compose carries its project's labels, which
        # containers inherit. Replace them, so that nothing that manages the
        # real project (docker compose, for one) acts on this container.
        labels = [f"com.docker.compose.project={self.name}",
                  "com.docker.compose.service=gateway-test", *self.labels]
        self.id = docker(
            "run", "--detach", "--pull", "never", "--restart", "no", "--name", self.name,
            "--network", "host", "--memory", f"{MEMORY_CAP_MIB}m",
            "--memory-swap", f"{MEMORY_CAP_MIB}m",
            "--volume", f"{keys_file}:/test/keys.json:ro",
            "--volume", f"{self.lock_path}:/test-lock",
            *(a for label in labels for a in ("--label", label)),
            *(a for k, v in env.items() for a in ("--env", f"{k}={v}")), self.image)
        info = json.loads(docker("inspect", self.id))[0]
        if info["Config"]["Labels"].get("com.docker.compose.project") != self.name:
            raise CannotRun("the container carries another Compose project's label")
        if info["HostConfig"]["Memory"] != MEMORY_CAP_MIB * MIB:
            raise CannotRun("the memory cap was not applied")
        self.pid = info["State"]["Pid"]

        deadline = time.monotonic() + 20
        while probe(self.port, 1) == math.inf:
            if time.monotonic() > deadline:
                raise CannotRun("the gateway did not start:\n" + docker("logs", self.id))
            time.sleep(0.1)
        ours = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in PACKAGE.glob("*.py")}
        if json.loads(docker("exec", self.id, "python", "-c", HASHES)) != ours:
            raise CannotRun(f"{self.image} was not built from this checkout's gateway code")
        print(f"image {info['Image'][:19]} matches this checkout; "
              f"memory cap {MEMORY_CAP_MIB} MiB, no swap", flush=True)

    def __exit__(self, *_: object) -> None:
        # By name: "docker run" can leave a container behind when it fails.
        subprocess.run(["docker", "rm", "--force", self.name], capture_output=True, timeout=60)
        self._tmp.cleanup()

    def memory_mib(self) -> tuple[float, float]:
        """Resident memory of the gateway process: now, and its peak so far."""
        now = peak = math.inf  # a dead process counts as over any limit
        try:
            with open(f"/proc/{self.pid}/status", encoding="ascii") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        now = int(line.split()[1]) / 1024
                    elif line.startswith("VmHWM:"):
                        peak = int(line.split()[1]) / 1024
        except OSError:
            pass
        return now, peak

    def state(self) -> dict:
        return json.loads(docker("inspect", self.id))[0]["State"]


class Stub:
    """A model server that reads and drops each request, then answers "ok".

    Clear `gate` to hold answers back. `arrivals` has the time.monotonic() at
    which each completion request reached the stub. `texts` has the message of
    each one read in full, in the same order ("" for a large one, which is not
    kept). `dropped` counts those whose
    connection the gateway closed while the answer was held back.
    """

    def __init__(self, port: int):
        self.port = port
        self.arrivals: list[float] = []
        self.texts: list[str] = []
        self.dropped = 0
        self.gate = asyncio.Event()
        self.gate.set()

    async def __aenter__(self) -> "Stub":
        self._server = await asyncio.start_server(self._serve, HOST, self.port)
        return self

    async def __aexit__(self, *_: object) -> None:
        self.gate.set()
        self._server.close()

    async def _gate_opens(self, reader: asyncio.StreamReader) -> bool:
        """Wait for the gate. False if the gateway hangs up first."""
        gate = asyncio.create_task(self.gate.wait())
        hung_up = asyncio.create_task(reader.read(1))
        await asyncio.wait((gate, hung_up), return_when=asyncio.FIRST_COMPLETED)
        opened = gate.done()
        for task in (gate, hung_up):
            task.cancel()
        await asyncio.gather(gate, hung_up, return_exceptions=True)
        return opened

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            if head.startswith("GET /v1/models "):
                answer: dict = {"object": "list", "data": [
                    {"id": m, "object": "model"} for m in (MODEL, OTHER_MODEL)]}
            else:
                self.arrivals.append(time.monotonic())
                left = next((int(line.split(":", 1)[1]) for line in head.split("\r\n")
                             if line.lower().startswith("content-length:")), 0)
                small, kept = left <= 65536, b""
                while left > 0:
                    chunk = await reader.read(min(left, 65536))
                    if not chunk:
                        return
                    left -= len(chunk)
                    if small:
                        kept += chunk
                self.texts.append(json.loads(kept)["messages"][0]["content"] if small else "")
                if not await self._gate_opens(reader):
                    self.dropped += 1
                    return
                answer = {"object": "chat.completion", "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}]}
            body = json.dumps(answer).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         b"Connection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


def request_head(method: str, path: str, key: str | None, length: int,
                 connection: str = "close") -> bytes:
    lines = [f"{method} {path} HTTP/1.1", f"Host: {HOST}", f"Connection: {connection}",
             "Content-Type: application/json", f"Content-Length: {length}"]
    if key:
        lines.append(f"Authorization: Bearer {key}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def chat_body(model: str = MODEL, size: int = 0, text: str = "") -> bytes:
    """A chat request saying `text`, or padded to exactly `size` bytes."""
    def build(text: str) -> bytes:
        return json.dumps({"model": model,
                           "messages": [{"role": "user", "content": text}]}).encode()
    return build(text or "x" * max(1, size - len(build(""))))


async def call(port: int, key: str | None, body: bytes = b"", method: str = "POST",
               path: str = "/v1/chat/completions", timeout: float = 30,
               connection: str = "close", rate: float = 0) -> tuple[int, dict, dict]:
    """One request, sent whole before the answer is read. Returns status,
    headers (lower case) and the JSON body. `rate` limits the upload, in bytes
    a second."""
    async def go() -> tuple[int, dict, dict]:
        reader, writer = await asyncio.open_connection(HOST, port)
        try:
            writer.write(request_head(method, path, key, len(body), connection))
            view = memoryview(body)
            for at in range(0, len(body), 65536):  # small pieces, so ours stays small
                writer.write(view[at:at + 65536])
                await writer.drain()
                if rate:
                    await asyncio.sleep(65536 / rate)
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in
                       (line.partition(":") for line in head[1:] if line)}
            answer = await reader.readexactly(int(headers["content-length"]))
            return int(head[0].split()[1]), headers, json.loads(answer)
        finally:
            writer.close()
    return await asyncio.wait_for(go(), timeout)


def error_code(answer: dict) -> str | None:
    return (answer.get("error") or {}).get("code")


def probe(port: int, timeout: float = 5) -> float:
    """Seconds /health took to answer 200; infinity when it did not."""
    started = time.monotonic()
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        response.read()
        return time.monotonic() - started if response.status == 200 else math.inf
    except (OSError, http.client.HTTPException):
        return math.inf
    finally:
        conn.close()


def _probe_until(port: int, every: float, stop, out) -> None:
    probes = []  # when each started, and how long it took
    while True:
        started = time.monotonic()
        probes.append((started, probe(port)))
        if len(probes) == 1:
            out.send(None)  # started
        if stop.wait(every):
            break
    out.send(probes)


class HealthProber:
    """Calls /health all the time from another process, so that this process
    being busy does not look like a slow gateway. It pauses for `every` seconds
    between calls: use a short pause for a short phase.

    Only calls under way during the phase count. The one that shows the prober
    has started ends before the traffic begins, so it proves nothing."""

    def __init__(self, port: int, every: float = 0.2):
        ctx = multiprocessing.get_context("spawn")
        self._stop = ctx.Event()
        self._in, out = ctx.Pipe(duplex=False)
        self._process = ctx.Process(target=_probe_until, args=(port, every, self._stop, out),
                                    daemon=True)

    def __enter__(self) -> "HealthProber":
        self._process.start()
        if not self._in.poll(15):
            raise CannotRun("the /health prober did not start")
        self._in.recv()
        self._began = time.monotonic()  # the same clock in every process on Linux
        return self

    def __exit__(self, *_: object) -> None:
        ended = time.monotonic()
        self._stop.set()
        probes = self._in.recv() if self._in.poll(15) else [(self._began, math.inf)]
        self.took = [took for started, took in probes
                     if started < ended and started + took > self._began]
        self._process.join(5)
        if self._process.is_alive():
            self._process.kill()

    def report(self, report: Report, phase: str) -> None:
        if len(self.took) < 3 and max(self.took, default=0) < 1:
            raise CannotRun(f"{phase}: only {len(self.took)} /health calls during the traffic")
        report.check(max(self.took) < 1, f"{phase}: /health answers within 1 s",
                     f"slowest {max(self.took):.3f} s of {len(self.took)}")


def run(test, doc: str, **gateway: object) -> None:
    """Start a gateway, run `test(gateway, report)` and exit 0 (passed),
    1 (a check failed) or 2 (no verdict: it could not run, or broke)."""
    parser = argparse.ArgumentParser(description=doc,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", default=IMAGE, help="existing image to test (never built)")
    parser.add_argument("--label", action="append", default=[], metavar="NAME=VALUE",
                        help="extra container label; may be repeated")
    args = parser.parse_args()
    # Let a plain kill clean up as Ctrl-C does.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    report, started = Report(), time.monotonic()
    try:
        with Gateway(args.image, args.label, **gateway) as gw:
            asyncio.run(asyncio.wait_for(test(gw, report), 240))
    except CannotRun as e:
        print(f"CANNOT RUN: {e}")
        sys.exit(2)
    except Exception:  # not a check failing, so not a verdict on the gateway
        traceback.print_exc()
        print("BROKE: no verdict; see the error above")
        sys.exit(2)
    print(f"{'FAILED' if report.failed else 'PASSED'} in {time.monotonic() - started:.0f} s; "
          f"host load {os.getloadavg()[0]:.1f}")
    sys.exit(1 if report.failed else 0)
