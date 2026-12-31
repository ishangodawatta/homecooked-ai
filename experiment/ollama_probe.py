"""Temporary: one gateway image in front of a real Ollama. See PASS_RULE.md.

usage: ollama_probe.py IMAGE RESULT.json
Expects a container "ollama" on 127.0.0.1:11434 that holds the model.
Standard library only. Runs on a GitHub-hosted runner.
"""

import contextlib
import hashlib
import json
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

IMAGE, RESULT = sys.argv[1:]
MODEL = "qwen2.5:0.5b"
OLLAMA, RECORDER = 11434, 18000
KEY = "hck_" + secrets.token_urlsafe(32)
SHORT = "Marker-Heron: name three colours of the rainbow in one short sentence."
LONG = "Marker-Otter: fill in every field with a short made-up sentence."
WEATHER = "Marker-Finch: what is the weather in Paris? Use the tool."
TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Current weather in a city",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                   "required": ["city"]}}}]
FIXED = {"temperature": 0, "seed": 7}
# The model would stop early by itself. It cannot before all of these are written.
FIELDS = [f"field_{n:03}" for n in range(300)]
ENDLESS = {"max_tokens": 4000, "response_format": {"type": "json_schema", "json_schema": {
    "name": "fields", "strict": True, "schema": {
        "type": "object", "properties": {f: {"type": "string"} for f in FIELDS},
        "required": FIELDS}}}}
results: dict[str, bool] = {}
notes: dict[str, object] = {}
answers: list[str] = []  # text that must not be in the log


def check(name: str, ok: object, detail: object = "") -> bool:
    results[name] = results.get(name, True) and bool(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}{f': {detail}' if detail != '' else ''}", flush=True)
    return bool(ok)


def sh(*args: str) -> str:
    done = subprocess.run(args, capture_output=True, text=True, timeout=90)
    if done.returncode:
        raise RuntimeError(f"{args[:2]} failed: {done.stderr.strip()}")
    return done.stdout + done.stderr


# --- HTTP over a plain socket, so that every byte and its time can be seen ------

class Body:
    """Splits a response into its head and its body, and knows if it has ended."""

    def __init__(self):
        self.raw, self.status, self.headers = b"", None, {}
        self.body, self.whole = b"", False

    def feed(self, data: bytes) -> None:
        self.raw += data
        if self.status is None:
            head, found, rest = self.raw.partition(b"\r\n\r\n")
            if not found:
                return
            first, *lines = head.decode("latin-1").split("\r\n")
            self.status = int(first.split()[1])
            self.headers = {k.lower(): v.strip() for k, _, v in (x.partition(":") for x in lines)}
            self.raw = rest
        if self.headers.get("transfer-encoding") != "chunked":
            self.body = self.raw
            self.whole = len(self.body) == int(self.headers.get("content-length", -1))
            return
        while not self.whole:
            size, found, rest = self.raw.partition(b"\r\n")
            if not found:
                return
            n = int(size, 16)
            if len(rest) < n + 2:
                return
            self.body += rest[:n]
            self.raw, self.whole = rest[n + 2:], n == 0


class Call:
    def __init__(self, port: int, path: str, body: dict | None = None, key: str = KEY):
        data = b"" if body is None else json.dumps(body).encode()
        self.started, self.got = time.monotonic(), Body()
        self.times: list[float] = []
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=100)
        self.sock.sendall(
            f"{'GET' if body is None else 'POST'} {path} HTTP/1.1\r\nHost: localhost\r\n"
            f"Connection: close\r\nAuthorization: Bearer {key}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)

    def read(self, until=lambda call: False) -> "Call":
        """To the end of the connection, or until `until` is true."""
        while not until(self):
            try:
                data = self.sock.recv(65536)
            except ConnectionResetError:
                break
            if not data:
                break
            before = len(self.got.body)
            self.got.feed(data)
            if len(self.got.body) > before:
                self.times.append(time.monotonic() - self.started)
        self.took = time.monotonic() - self.started
        return self

    def leave(self) -> None:
        self.sock.close()

    def json(self) -> dict:
        try:
            return json.loads(self.got.body)
        except ValueError:
            return {}

    def events(self) -> list:
        """The data of each server-sent event, parsed; "[DONE]" as it is."""
        found = re.findall(rb"^data: (.*)$", self.got.body, re.M)
        out = []
        for item in found:
            with contextlib.suppress(ValueError):
                out.append(item.decode() if item == b"[DONE]" else json.loads(item))
        return out

    def text(self) -> str:
        """All text of a chat answer, whole or streamed."""
        parts = []
        for event in self.events() or [self.json()]:
            for choice in event.get("choices", []) if isinstance(event, dict) else []:
                part = choice.get("message") or choice.get("delta") or {}
                parts.append(part.get("content") or "")
        answers.append("".join(parts))
        return answers[-1]

    def code(self) -> str | None:
        return (self.json().get("error") or {}).get("code")


def chat(prompt: str = SHORT, model: str = MODEL, **more) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": prompt}], **FIXED,
            "max_tokens": 60, **more}


CHAT, RESPONSES = "/v1/chat/completions", "/v1/responses"


# --- The recorder: passes bytes on as they come and keeps the last answer --------

class Recorder:
    def __init__(self):
        self.last: Body | None = None
        self.server = socket.create_server(("127.0.0.1", RECORDER))
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while True:
            with contextlib.suppress(OSError):
                caller, _ = self.server.accept()
                threading.Thread(target=self.serve, args=(caller,), daemon=True).start()

    def serve(self, caller: socket.socket) -> None:
        with contextlib.suppress(OSError), caller:
            while True:  # one request after another on a kept connection
                request = b""
                while b"\r\n\r\n" not in request:
                    data = caller.recv(65536)
                    if not data:
                        return
                    request += data
                head, _, rest = request.partition(b"\r\n\r\n")
                size = re.search(rb"(?i)content-length: (\d+)", head)
                while len(rest) < int(size[1] if size else 0):
                    data = caller.recv(65536)
                    request, rest = request + data, rest + data
                with socket.create_connection(("127.0.0.1", OLLAMA)) as ollama:
                    ollama.sendall(request)
                    answer = Body()
                    if head.startswith(b"POST"):
                        self.last = answer
                    while not answer.whole:
                        data = ollama.recv(65536)
                        if not data:
                            return
                        answer.feed(data)
                        caller.sendall(data)


# --- The gateway and Ollama ------------------------------------------------------

CONFIG = f"""
[[backends]]
name = "ollama"
url = "http://127.0.0.1:{OLLAMA}/v1"
[[backends]]
name = "recorder"
url = "http://127.0.0.1:{RECORDER}/v1"
[[models]]
name = "recorded"
backend = "recorder"
backend_model = "{MODEL}"
[[models]]
name = "not-in-ollama"
backend = "recorder"
backend_model = "no-such-model:1b"
"""


class Gateway:
    def __init__(self, folder: Path, port: int, **env: str):
        self.port, self.name = port, f"gateway-{port}"
        (folder / "keys.json").write_text(json.dumps({"version": 1, "keys": [{
            "name": "probe", "sha256": hashlib.sha256(KEY.encode()).hexdigest(),
            "models": ["*"], "rpm": 0, "priority": 0}]}))
        (folder / "config.toml").write_text(CONFIG)
        env = {"GATEWAY_PORT": str(port), "KEYS_FILE": "/test/keys.json",
               "CONFIG_FILE": "/test/config.toml", "LOCK_FILE": "", "LOG_LEVEL": "debug", **env}
        sh("docker", "run", "--detach", "--pull", "never", "--name", self.name, "--network",
           "host", "--volume", f"{folder}:/test:ro",
           *(a for k, v in env.items() for a in ("--env", f"{k}={v}")), IMAGE)
        wait(lambda: self.get("/health").got.status == 200, 20)

    def get(self, path: str) -> Call:
        return Call(self.port, path).read()

    def post(self, body: dict, path: str = CHAT) -> Call:
        return Call(self.port, path, body).read()

    def idle(self) -> bool:
        return not self.get("/status").json()["busy"]

    def log(self) -> str:
        return sh("docker", "logs", self.name)

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "--force", self.name], capture_output=True)


def wait(ready, seconds: float) -> float | None:
    """How long it took until `ready`, or None."""
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        with contextlib.suppress(OSError):
            if ready():
                return round(time.monotonic() - start, 2)
        time.sleep(0.05)
    return None


def ollama_up() -> bool:
    return Call(OLLAMA, "/v1/models").read().got.status == 200


def warm_up() -> None:
    """Ollama is up and holds the model in memory."""
    if wait(ollama_up, 30) is None or not Call(OLLAMA, CHAT, chat(max_tokens=5)).read().text():
        raise RuntimeError("Ollama does not answer")


def ended() -> int:
    """How many chat requests Ollama has logged as ended."""
    return len(re.findall(r'POST +"/v1/chat/completions"', sh("docker", "logs", "ollama")))


class Cores:
    """Ollama's CPU use between two looks, in cores."""

    def __init__(self):
        container = sh("docker", "inspect", "--format", "{{.Id}}", "ollama").strip()
        self.file = Path(f"/sys/fs/cgroup/system.slice/docker-{container}.scope/cpu.stat")

    def used(self) -> float:
        return int(self.file.read_text().split()[1]) / 1e6

    def over(self, seconds: float) -> float:
        before, start = self.used(), time.monotonic()
        time.sleep(seconds)
        return (self.used() - before) / (time.monotonic() - start)


def long_stream(port: int) -> Call:
    return Call(port, CHAT, chat(LONG, stream=True, **ENDLESS))


def pieces(n: int):
    return lambda call: len(call.times) >= n


def as_sent(call: Call) -> bool:
    sent = recorder.last
    if sent is None:
        return False
    types = tuple(x.headers.get("content-type") for x in (sent, call.got))
    notes[f"content-type, Ollama's and ours, stream={bool(call.events())}"] = types
    print(f"  whole: {sent.whole}, {call.got.whole}; status: {sent.status}, {call.got.status}; "
          f"body: {len(sent.body)}, {len(call.got.body)} bytes; content-type: {types}")
    return (sent.whole and call.got.whole and call.got.status == sent.status
            and call.got.body == sent.body)


# --- The checks ------------------------------------------------------------------

def travels(gw: Gateway) -> None:
    listed = [m["id"] for m in gw.get("/v1/models").json().get("data", [])]
    check("model list", MODEL in listed, listed)

    for name in ("recorded", MODEL):  # through the recorder, and directly
        call = gw.post(chat(model=name))
        check("whole answer", call.got.status == 200 and call.got.whole and call.text(), name)
        if name == "recorded":
            check("whole answer", as_sent(call), "as sent")
        call = gw.post(chat(model=name, stream=True))
        events = call.events()
        check("streamed answer", call.got.status == 200 and call.got.whole and call.text()
              and events[-1] == "[DONE]" and len(call.times) >= 5
              and call.times[-1] - call.times[0] > 0.1
              and call.got.headers["content-type"].startswith("text/event-stream"),
              f"{name}, {len(events)} events in {len(call.times)} pieces, "
              f"{call.times[0]:.2f} to {call.times[-1]:.2f} s")
        if name == "recorded":
            check("streamed answer", as_sent(call), "as sent")

    for stream in (False, True):
        call = gw.post(chat(WEATHER, "recorded", tools=TOOLS, stream=stream, max_tokens=100))
        call.text()
        made = b'"tool_calls"' in call.got.body and b"get_weather" in call.got.body
        check("tool call", call.got.status == 200 and as_sent(call), f"{stream=}, call made: {made}")
        notes[f"tool call made, stream={stream}"] = made

    body = {"model": "recorded", "input": SHORT, "max_output_tokens": 60, **FIXED}
    call = gw.post(body, RESPONSES)
    check("responses", call.got.status == 200 and as_sent(call)
          and call.json().get("object") == "response", "whole")
    answers.extend(re.findall(r'"text":"((?:[^"\\]|\\.)+)"', call.got.body.decode()))
    call = gw.post({**body, "stream": True}, RESPONSES)
    events = call.events()
    check("responses", call.got.status == 200 and as_sent(call)
          and events and events[-1].get("type") == "response.completed",
          f"streamed, {len(events)} events")

    call = gw.post({"model": MODEL, "input": SHORT}, "/v1/embeddings")
    check("embeddings", (call.got.status, call.code()) == (404, "not_found"), call.got.status)

    call = gw.post(chat(), "/v1/jobs")
    path = "/v1/jobs/" + call.json().get("id", "")
    wait(lambda: gw.get(path).json().get("finished"), 60)
    job = gw.get(path).json()
    choice = ((job.get("result") or {}).get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content")
    answers.append(text or "")
    check("background job", call.got.status == 202 and job.get("status") == "succeeded" and text,
          f"{call.got.status}, {job.get('status')}")

    call = gw.post(chat(model="not-listed-anywhere"))
    check("wrong model, gateway", (call.got.status, call.code()) == (404, "model_not_found"))
    for stream in (False, True):
        call = gw.post(chat(model="not-in-ollama", stream=stream))
        check("wrong model, Ollama", call.got.status >= 400 and as_sent(call)
              and "no-such-model" in call.got.body.decode(),
              f"{stream=}, {call.got.status} {call.got.body.decode().strip()}")


def leaving(gw: Gateway) -> None:
    call = long_stream(OLLAMA).read(lambda c: c.times and time.monotonic() - c.started > 10)
    check("caller leaves", not call.got.whole and call.took > 10,
          f"control: {len(call.times)} pieces in {call.took:.1f} s, ended: {call.got.whole}")
    call.leave()
    time.sleep(1)
    cores, before = Cores(), ended()
    call = long_stream(gw.port).read(pieces(10))
    call.text()
    busy = cores.over(0.7)
    running = not gw.idle() and ended() == before
    call.leave()
    free, stopped = wait(gw.idle, 5), wait(lambda: ended() > before, 5)
    quiet = wait(lambda: cores.over(0.4) < 0.3, 5)
    check("caller leaves", running and busy >= 0.8 and None not in (free, stopped, quiet),
          f"{busy:.1f} cores before; slot free after {free} s, request ended in Ollama after "
          f"{stopped} s more, CPU quiet after {quiet} s more")
    call = gw.post(chat())
    check("call after leaving", call.got.status == 200 and call.text() and call.took < 30,
          f"{call.took:.1f} s")


def limit(folder: Path) -> None:
    gw = Gateway(folder, 18002, MAX_RUN_SECONDS="3")
    try:
        gw.get("/v1/models")
        cores, before = Cores(), ended()
        call = long_stream(gw.port).read()
        text = call.text()
        free, stopped = wait(gw.idle, 5), wait(lambda: ended() > before, 5)
        quiet = wait(lambda: cores.over(0.4) < 0.3, 5)
        check("MAX_RUN_SECONDS, stream", call.got.status == 200 and text and not call.got.whole
              and b"[DONE]" not in call.got.body and 3 <= call.took <= 4.5
              and None not in (free, stopped, quiet),
              f"cut after {call.took:.2f} s and {len(text)} characters; slot free after {free} s, "
              f"ended in Ollama after {stopped} s, quiet after {quiet} s")
        lines = [x for x in gw.log().splitlines() if " error " in x]
        check("MAX_RUN_SECONDS, stream", len(lines) == 1 and " type=TimeoutError " in lines[0], lines)
        call = gw.post(chat())
        check("MAX_RUN_SECONDS, stream", call.got.status == 200 and call.text(), "next call")
        call = gw.post(chat(LONG, **ENDLESS))
        check("MAX_RUN_SECONDS, whole", (call.got.status, call.code()) == (504, "backend_timeout")
              and 3 <= call.took <= 4.5, f"{call.got.status} after {call.took:.2f} s")
        log_is_clean(gw)
    finally:
        gw.remove()


def outage(gw: Gateway) -> None:
    call = long_stream(gw.port).read(pieces(10))
    sh("docker", "kill", "ollama")
    call.read()
    call.text()
    free = wait(gw.idle, 5)
    check("Ollama killed mid-stream", not call.got.whole and b"[DONE]" not in call.got.body
          and free is not None, f"slot free after {free} s")
    for stream in (False, True):
        call = gw.post(chat(stream=stream))
        check("Ollama stopped", (call.got.status, call.code()) == (502, "backend_unavailable")
              and call.took < 15, f"{stream=}, {call.got.status} after {call.took:.2f} s")
    gw.post(chat(model="not-listed-anywhere"))  # makes the gateway look at once
    up = {b["name"]: b["up"] for b in gw.get("/status").json()["backends"]}
    check("Ollama stopped", up["ollama"] is False, up)
    sh("docker", "start", "ollama")
    wait(ollama_up, 30)
    for stream in (False, True):
        call = gw.post(chat(stream=stream))
        check("Ollama started again", call.got.status == 200 and call.got.whole and call.text(),
              f"{stream=}, {call.took:.1f} s")


def log_is_clean(gw: Gateway) -> None:
    log = gw.log()
    secret = [KEY, KEY[4:], "Marker-", SHORT, LONG, WEATHER]
    leaks = [s[:12] for s in secret if s in log]
    windows = {a[i:i + 16] for a in answers for i in range(len(a) - 15)}
    leaks += [w for w in windows if w in log]
    odd = [x for x in log.splitlines()
           if not re.match(r"\S+Z (info|warning|error) (start|request|job|error) ", x)]
    check("log", windows and not leaks and not odd and "Traceback" not in log,
          f"{len(log.splitlines())} lines against {len(windows)} pieces of answers; {leaks=} {odd=}")
    print("--- log of", gw.name, "\n" + log + "---", flush=True)


recorder = Recorder()
with tempfile.TemporaryDirectory() as made:
    folder = Path(made)
    folder.chmod(0o755)
    warm_up()
    main = None
    try:
        main = Gateway(folder, 18001)
        notes["packages"] = sh("docker", "exec", main.name, "python", "-c",
                               "import importlib.metadata as m, platform;"
                               "print(platform.python_version(), *sorted(f'{d.name}=={d.version}'"
                               " for d in m.distributions()))").strip()
        print(notes["packages"], flush=True)
        travels(main)
        leaving(main)
        limit(folder)
        outage(main)
        log_is_clean(main)
    except Exception as e:  # the rest is not checked, which counts as a failure
        check("probe ran to its end", False, repr(e))
    else:
        check("probe ran to its end", True)
    finally:
        if main:
            main.remove()
Path(RESULT).write_text(json.dumps({"results": results, "notes": notes}))
print(json.dumps(notes, indent=1))
