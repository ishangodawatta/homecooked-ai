"""Does OpenCode work through the gateway? A temporary experiment, not a test to keep.

Runs the real gateway and the real OpenCode against a scripted stub model server,
all on loopback, in temporary folders. Standard library only. Run it inside a
network namespace that has only a loopback interface: it stops if it can reach out.

    check.py PART GATEWAY_COMMAND OPENCODE_COMMAND

Exit status: 0 pass or nothing to judge, 1 a pass rule failed, 2 could not run.
"""

from __future__ import annotations

import collections
import hashlib
import http.client
import json
import os
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST, MODEL = "127.0.0.1", "stub-coder"
COMMAND = "cp word.txt copy.txt && cat copy.txt"
PROMPT = "Copy word.txt to copy.txt, then tell me the word in it."
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
failures = 0


class CannotRun(Exception):
    pass


def check(ok: bool, what: str, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'} {what}{f': {detail}' if detail != '' else ''}", flush=True)


def note(what: str, detail: object = "") -> None:
    print(f"NOTE {what}{f': {detail}' if detail != '' else ''}", flush=True)


def wait_for(what: str, test, limit: float):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if got := test():
            return got
        time.sleep(0.02)
    raise CannotRun(f"timed out after {limit:.0f} s waiting for {what}")


def kind_of(body: dict) -> str:
    messages = body.get("messages") or []
    if messages and messages[-1].get("content") == "HOLD":
        return "holder"
    if any(m.get("role") == "tool" for m in messages):
        return "step2"
    return "step1" if body.get("tools") else "title"


# --- Stub model server -------------------------------------------------------

class Stub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, mode: str = "script"):
        super().__init__((HOST, 0), StubHandler)
        self.slow_title = False  # start the title, then stall, as a slow model would
        self.mode = mode  # script, stream (stall after some text) or silent (no answer)
        self.seen: list[dict] = []
        self.release = threading.Event()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def of(self, kind: str) -> list[dict]:
        return [r for r in self.seen if r["kind"] == kind]

    def handle_error(self, request, client_address) -> None:
        pass  # callers leave on purpose here


class StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Stub

    def log_message(self, *args) -> None:
        pass

    def answer(self, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self.answer({"object": "list", "data": [{"id": MODEL, "object": "model"}]})

    def begin(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def event(self, delta: dict, finish: str | None = None, usage: dict | None = None) -> None:
        data = {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "created": 1,
                "model": MODEL, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage:
            data["usage"] = usage
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()
        time.sleep(0.02)

    def finish_stream(self, reason: str) -> None:
        self.event({}, reason, {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        self.wfile.write(b"data: [DONE]\n\n")

    def hold(self, entry: dict, until: threading.Event | None) -> bool:
        """Wait for `until`, or for the gateway to hang up (then False)."""
        while not (until and until.is_set()):
            if select.select([self.connection], [], [], 0.02)[0]:
                try:
                    gone = not self.connection.recv(1, socket.MSG_PEEK)
                except OSError:
                    gone = True
                if gone:
                    entry["gone"] = time.monotonic()
                    self.close_connection = True
                    return False
        return True

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.loads(raw)
        entry = {"t": time.monotonic(), "path": self.path, "raw": raw, "kind": kind_of(body),
                 "headers": sorted(k.lower() for k in self.headers.keys())}
        self.server.seen.append(entry)
        kind = entry["kind"]
        if kind == "holder":
            if self.hold(entry, self.server.release):
                self.answer({"id": "x", "object": "chat.completion", "created": 1, "model": MODEL,
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": "ok"}}]})
            return
        if kind == "step1" and self.server.mode == "silent":
            self.hold(entry, None)
            return
        self.begin()
        self.event({"role": "assistant", "content": ""})
        if kind == "title":
            self.event({"content": "Copy a word"})
            if self.server.slow_title:
                self.hold(entry, None)
                return
            self.finish_stream("stop")
        elif kind == "step2":
            result = json.dumps([m for m in body["messages"] if m.get("role") == "tool"])
            word = re.search(r"WORD-[0-9a-f]{12}", result)
            for piece in ("FINAL ANSWER ", word[0] if word else "NO WORD", " END"):
                self.event({"content": piece})
            self.finish_stream("stop")
        elif self.server.mode == "stream":
            for piece in ("Working ", "on ", "it"):
                self.event({"content": piece})
            entry["streaming"] = time.monotonic()
            self.hold(entry, None)
        else:
            arguments = json.dumps({"command": COMMAND})
            self.event({"tool_calls": [{"index": 0, "id": "call_stub1", "type": "function",
                                        "function": {"name": "shell", "arguments": ""}}]})
            for i in range(0, len(arguments), 12):
                self.event({"tool_calls": [{"index": 0, "function": {
                    "arguments": arguments[i:i + 12]}}]})
            self.finish_stream("tool_calls")


# --- Recorder: passes bytes between OpenCode and the gateway, and keeps a copy ---

class Recorder:
    def __init__(self, target: int):
        self.target = target
        self.links: list[tuple[list, list]] = []
        self.listener = socket.create_server((HOST, 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while True:
            client, _ = self.listener.accept()
            gateway = socket.create_connection((HOST, self.target))
            for s in (client, gateway):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sent, got = [], []
            self.links.append((sent, got))
            for a, b, copy in ((client, gateway, sent), (gateway, client, got)):
                threading.Thread(target=self.pump, args=(a, b, copy), daemon=True).start()

    @staticmethod
    def pump(a: socket.socket, b: socket.socket, copy: list) -> None:
        try:
            while data := a.recv(65536):
                copy.append((time.monotonic(), data))
                b.sendall(data)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def exchanges(self) -> list[dict]:
        out = []
        for sent, got in list(self.links):
            requests, answers = messages(list(sent)), messages(list(got))
            for i, r in enumerate(requests):
                a = answers[i] if i < len(answers) else None
                method, path, _ = r["start"].split(" ", 2)
                item = {"t": r["t"], "method": method, "path": path, "raw": r["body"],
                        "headers": r["headers"], "kind": "other",
                        "status": int(a["start"].split()[1]) if a else None,
                        "answered": a["t"] if a else None,
                        "retry_after": a["headers"].get("retry-after") if a else None,
                        "code": None}
                if method == "POST" and r["whole"]:
                    item["kind"] = kind_of(json.loads(r["body"]))
                if a and item["status"] >= 400:
                    item["code"] = json.loads(a["body"])["error"]["code"]
                out.append(item)
        return sorted(out, key=lambda x: x["t"])


def messages(chunks: list) -> list[dict]:
    """The HTTP/1.1 messages in one direction of a connection, each with its start time."""
    data = b"".join(c for _, c in chunks)
    ends, total = [], 0
    for t, c in chunks:
        total += len(c)
        ends.append((total, t))
    out, at = [], 0
    while (split := data.find(b"\r\n\r\n", at)) >= 0:
        lines = data[at:split].decode("latin-1").split("\r\n")
        headers = {k.strip().lower(): v.strip()
                   for k, v in (line.split(":", 1) for line in lines[1:])}
        item = {"t": next(t for end, t in ends if end > at), "start": lines[0],
                "headers": headers, "body": b"", "whole": True}
        at = split + 4
        if headers.get("transfer-encoding", "").lower() == "chunked":
            while True:
                eol = data.find(b"\r\n", at)
                if eol < 0:
                    item["whole"], at = False, len(data)
                    break
                size = int(data[at:eol].split(b";")[0], 16)
                item["body"] += data[eol + 2:eol + 2 + size]
                at = eol + 2 + size + 2
                if size == 0:
                    break
        else:
            size = int(headers.get("content-length", 0))
            item["body"] = data[at:at + size]
            item["whole"] = len(item["body"]) == size
            at += size
        out.append(item)
    return out


# --- The gateway and OpenCode ------------------------------------------------

class Rig:
    def __init__(self, root: Path, commands: list[str], mode: str = "script", **settings):
        self.root, (self.gateway_command, self.opencode) = root, commands
        self.stub = Stub(mode)
        with socket.socket() as s:
            s.bind((HOST, 0))
            self.port = s.getsockname()[1]
        self.env = {"PATH": os.environ["PATH"], "HOME": str(root), "GATEWAY_PORT": str(self.port),
                    "BACKEND_URL": f"http://{HOST}:{self.stub.server_port}/v1",
                    "KEYS_FILE": str(root / "keys.json"), "CONFIG_FILE": str(root / "none.toml"),
                    **{k: str(v) for k, v in settings.items()}}
        self.keys = {name: self.add_key(name) for name in ("agent", "holder", "probe")}
        self.log = open(root / "gateway.log", "w+")
        self.process = subprocess.Popen([self.gateway_command, "serve"], env=self.env, cwd=root,
                                        stdout=self.log, stderr=subprocess.STDOUT)
        wait_for("the gateway", self.ready, 20)
        self.recorder = Recorder(self.port)

    def add_key(self, name: str) -> str:
        done = subprocess.run([self.gateway_command, "keys", "add", name], env=self.env,
                              cwd=self.root, capture_output=True, text=True, check=True)
        return done.stdout.split()[-1]

    def call(self, method: str, path: str, key: str, body: dict | None = None,
             timeout: float = 5) -> tuple[int, dict]:
        c = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        try:
            c.request(method, path, json.dumps(body) if body else None,
                      {"Authorization": f"Bearer {self.keys[key]}",
                       "Content-Type": "application/json"})
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    def ready(self) -> bool:
        if self.process.poll() is not None:
            raise CannotRun("the gateway stopped at the start")
        try:
            return bool(self.call("GET", "/v1/models", "probe")[1].get("data"))
        except OSError:
            return False

    def load(self) -> tuple[int, int]:
        """Jobs running, jobs waiting."""
        status = self.call("GET", "/status", "probe")[1]
        return status["backends"][0]["running"], status["queue"]["length"]

    def hold_slot(self, fill_queue: bool = False) -> None:
        def hold() -> None:
            try:
                self.call("POST", "/v1/chat/completions", "holder", timeout=3000, body={
                    "model": MODEL, "messages": [{"role": "user", "content": "HOLD"}]})
            except OSError:
                pass
        threading.Thread(target=hold, daemon=True).start()
        wait_for("the slot to be held", lambda: self.stub.of("holder"), 10)
        if fill_queue:
            threading.Thread(target=hold, daemon=True).start()
            wait_for("the queue to fill", lambda: self.load() == (1, 1), 10)

    def agent(self, direct: bool = False) -> "Agent":
        return Agent(self, self.port if direct else self.recorder.port)

    def gateway_lines(self, key: str = "agent") -> list[str]:
        self.log.flush()
        return [line.strip() for line in (self.root / "gateway.log").read_text().splitlines()
                if f"key={key}" in line]

    def close(self) -> None:
        self.stub.release.set()
        self.process.terminate()
        self.process.wait(10)
        self.stub.shutdown()


class Agent:
    """One `opencode run` in an empty home folder and a small Git repository."""

    def __init__(self, rig: Rig, port: int):
        self.root = Path(tempfile.mkdtemp(dir=rig.root))
        home, self.work = self.root / "home", self.root / "work"
        config = home / ".config" / "opencode"
        for folder in (config, self.work):
            folder.mkdir(parents=True)
        self.word = "WORD-" + secrets.token_hex(6)
        (self.work / "word.txt").write_text(self.word + "\n")
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        (config / "opencode.jsonc").write_text(json.dumps({
            "$schema": "https://opencode.ai/config.json",
            "model": f"homecooked/{MODEL}",
            "share": "disabled",
            "update": "disable",
            "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                         {"action": "provider.use", "resource": "homecooked", "effect": "allow"}],
            "permissions": [{"action": "subagent", "resource": "*", "effect": "deny"},
                            {"action": "shell", "resource": "*", "effect": "allow"}],
            "providers": {"homecooked": {
                "env": ["HOMECOOKED_API_KEY"],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": f"http://{HOST}:{port}/v1"},
                "models": {MODEL: {"capabilities": {"tools": True},
                                   "limit": {"context": 32768, "output": 8192}}}}},
        }, indent=2))
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "LANG": "C.UTF-8",
               "TMPDIR": str(self.root), "HOMECOOKED_API_KEY": rig.keys["agent"],
               "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
               "OPENCODE_DISABLE_FREE_MODELS": "1"}
        self.lines: list[tuple[float, str]] = []
        self.start = time.monotonic()
        self.ended: float | None = None
        self.process = subprocess.Popen(
            [rig.opencode, "run", PROMPT], cwd=self.work, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        threading.Thread(target=self.read, daemon=True).start()
        threading.Thread(target=self.watch, daemon=True).start()

    def read(self) -> None:
        for raw in self.process.stdout:
            line = ANSI.sub("", raw.decode(errors="replace")).rstrip()
            if line:
                self.lines.append((time.monotonic(), line))

    def watch(self) -> None:
        self.process.wait()
        self.ended = time.monotonic()

    def finish(self, limit: float) -> int:
        wait_for("OpenCode to end", lambda: self.ended, limit)
        time.sleep(0.3)
        return self.process.returncode

    @property
    def output(self) -> str:
        return "\n".join(line for _, line in self.lines)

    def show(self) -> None:
        for t, line in self.lines:
            print(f"    opencode {t - self.start:7.2f} s | {line[:300]}")
        for path in self.root.rglob("*.log"):
            for line in path.read_text(errors="replace").splitlines():
                if re.search(r"level=(WARN|ERROR|Warn|Error)", line):
                    print(f"    opencode log | {line[:400]}")
        sys.stdout.flush()

    def worked(self) -> dict[str, bool]:
        copy = self.work / "copy.txt"
        return {"command carried out": copy.exists() and copy.read_text().strip() == self.word,
                "final answer shown": f"FINAL ANSWER {self.word} END" in self.output,
                "exit status 0": self.process.returncode == 0}


def show_exchanges(rig: Rig, start: float) -> list[dict]:
    exchanges = rig.recorder.exchanges()
    for x in exchanges:
        digest = hashlib.sha256(x["raw"]).hexdigest()[:10]
        answered = f"{x['answered'] - start:7.2f} s" if x["answered"] else "never"
        print(f"    sent {x['t'] - start:7.2f} s | {x['method']} {x['path']} {x['kind']} "
              f"bytes={len(x['raw'])} sha={digest} -> {x['status']} {x['code'] or ''} at {answered}"
              f" retry-after={x['retry_after']}")
    for line in rig.gateway_lines():
        print(f"    gateway | {line}")
    sys.stdout.flush()
    return exchanges


def exact(raw: bytes) -> object:
    """Parsed JSON that keeps the order and repeats of keys, and numbers as written."""
    return json.loads(raw, object_pairs_hook=lambda pairs: ("object", pairs),
                      parse_float=str, parse_int=str)


# --- Parts -------------------------------------------------------------------

def connect(root: Path, commands: list[str]) -> None:
    for turn in range(1, 4):
        folder = root / str(turn)
        folder.mkdir()
        rig = Rig(folder, commands)
        agent = rig.agent()
        agent.finish(120)
        print(f"  run {turn}")
        agent.show()
        exchanges = show_exchanges(rig, agent.start)
        results = agent.worked()
        results["result sent back"] = any(agent.word.encode() in r["raw"]
                                          for r in rig.stub.of("step2"))
        check(all(results.values()), f"check 1, run {turn} of 3", results)
        posts = [x for x in exchanges if x["method"] == "POST"]
        same = [exact(x["raw"]) == exact(r["raw"]) for x, r in zip(posts, rig.stub.seen)]
        note("requests sent, reached the stub, all fields the same",
             (len(posts), len(rig.stub.seen), all(same) and len(posts) == len(rig.stub.seen)))
        note("bytes the same", [x["raw"] == r["raw"] for x, r in zip(posts, rig.stub.seen)])
        if turn == 1:
            describe(posts, rig.stub.seen)
        rig.close()


def describe(posts: list[dict], seen: list[dict]) -> None:
    for x, r in zip(posts, seen):
        body = json.loads(x["raw"])
        print(f"  request {x['kind']}: {x['path']}, {len(x['raw'])} bytes sent, "
              f"{len(r['raw'])} bytes at the stub")
        plain = {k: v for k, v in body.items() if k not in ("messages", "tools")}
        print(f"    fields: {list(body)}; apart from messages and tools: {json.dumps(plain)}")
        print("    messages:", [(m["role"], sorted(m), len(json.dumps(m))) for m in body["messages"]])
        tools = body.get("tools") or []
        print(f"    tools: {len(tools)}, {len(json.dumps(tools))} bytes:",
              [(t["function"]["name"], len(json.dumps(t))) for t in tools])
        print(f"    headers sent: {sorted(x['headers'])}")
        print(f"    headers at the stub: {r['headers']}")


def wait(root: Path, commands: list[str], limit: int, judged: bool) -> None:
    rig = Rig(root, commands, MAX_WAIT_SECONDS=limit)
    rig.hold_slot()
    agent = rig.agent()
    first = wait_for("OpenCode's first request", lambda: next(
        (x for x in rig.recorder.exchanges() if x["method"] == "POST"), None), 60)["t"]
    time.sleep(max(0, first + 200 - time.monotonic()))
    rig.stub.release.set()
    print(f"  slot released {time.monotonic() - agent.start:.2f} s after the start")
    agent.finish(200)
    agent.show()
    exchanges = show_exchanges(rig, agent.start)
    kinds = collections.Counter(x["kind"] for x in exchanges if x["method"] == "POST")
    waited = min((r["t"] for r in rig.stub.of("step1")), default=first) - first
    once = kinds["step1"] == 1 and kinds["step2"] == 1 and kinds["title"] <= 1
    results = {**agent.worked(), "waited at least 200 s": waited >= 199.9, "sent once": once}
    detail = f"{results}, sent {dict(kinds)}, first step reached the stub after {waited:.1f} s"
    if judged:
        check(all(results.values()), f"check 2, wait limit {limit} s", detail)
    else:
        note(f"200 s wait with a wait limit of {limit} s", detail)
    rig.close()


def refuse(root: Path, commands: list[str], code: str, clears: bool) -> None:
    settings = ({"MAX_WAIT_SECONDS": 5} if code == "queue_timeout"
                else {"MAX_WAIT_SECONDS": 1200, "MAX_QUEUE": 1})
    rig = Rig(root, commands, **settings)
    rig.hold_slot(fill_queue=code == "queue_full")
    agent = rig.agent()
    if clears:
        wait_for("two refusals", lambda: sum(
            x["kind"] == "step1" and x["code"] == code
            for x in rig.recorder.exchanges()) >= 2, 120)
        rig.stub.release.set()
        print(f"  slot and queue released {time.monotonic() - agent.start:.2f} s after the start")
    agent.finish(900)
    agent.show()
    exchanges = show_exchanges(rig, agent.start)
    for kind in ("step1", "title"):
        mine = [x for x in exchanges if x["kind"] == kind]
        gaps = [round(b["t"] - a["answered"], 1) for a, b in zip(mine, mine[1:]) if a["answered"]]
        note(f"{code}, {'clears' if clears else 'never clears'}: {kind}",
             f"sent {len(mine)} times, answers {[x['code'] or x['status'] for x in mine]}, "
             f"identical {len({x['raw'] for x in mine}) == 1}, "
             f"seconds from a refusal to the next try {gaps}")
    note("result", f"{agent.worked()}, exit status {agent.process.returncode}, "
                   f"ended after {agent.ended - agent.start:.1f} s")
    rig.close()


def stop(root: Path, commands: list[str], how: str, judged: bool,
         slow_title: bool = False) -> None:
    for state in ("stream", "silent") + (() if judged else ("queued",)):
        for turn in range(1, 4):
            folder = root / f"{state}{turn}"
            folder.mkdir()
            rig = Rig(folder, commands, "stream" if state == "stream" else "silent")
            rig.stub.slow_title = slow_title
            if state == "queued":
                rig.hold_slot()
            agent = rig.agent(direct=True)
            if state == "queued":
                wait_for("OpenCode to queue", lambda: rig.load()[1] >= 1, 60)
            else:
                wait_for("the request to run", lambda: any(
                    state == "silent" or "streaming" in r for r in rig.stub.of("step1")), 60)
            time.sleep(1)  # let a title request, if any, arrive too
            before = rig.load()
            began = time.monotonic()
            if how == "ctrl-c":
                os.killpg(agent.process.pid, signal.SIGINT)
            else:
                agent.process.send_signal(getattr(signal, how))
            idle = (1, 0) if state == "queued" else (0, 0)
            # Free only from when it stays free: another request may take the slot.
            last_busy, end = began, began + 10
            while time.monotonic() < end:
                if rig.load() != idle:
                    last_busy = time.monotonic()
                    end = min(last_busy + 3, began + 30)
                time.sleep(0.02)
            free = last_busy - began
            if state == "queued":
                rig.stub.release.set()
                time.sleep(2)
            gone = next((r["gone"] - began for r in rig.stub.of("step1") if "gone" in r), None)
            detail = (f"free after {free:.2f} s; (running, waiting) before {before}; "
                      f"stub saw the hang-up after "
                      f"{f'{gone:.2f} s' if gone is not None else 'none'}; OpenCode ended after "
                      f"{f'{agent.ended - began:.2f} s' if agent.ended else 'never'} with "
                      f"{agent.process.returncode}; reached the stub "
                      f"{[r['kind'] for r in rig.stub.seen]}")
            title = f"{how}, {state}, run {turn} of 3"
            if judged:
                check(free <= 2, f"check 3, {title}", detail)
            else:
                note(f"stop by {title}", detail)
            if turn == 1:
                agent.show()
                for line in rig.gateway_lines():
                    print(f"    gateway | {line}")
            if not agent.ended:
                os.killpg(agent.process.pid, signal.SIGKILL)
            rig.close()


PARTS = {
    "connect": connect,
    "wait-300": lambda r, c: wait(r, c, 300, True),
    "wait-120": lambda r, c: wait(r, c, 120, False),
    "stop-ctrl-c": lambda r, c: stop(r, c, "ctrl-c", True),
    "stop-sigterm": lambda r, c: stop(r, c, "SIGTERM", True),
    # Added after the first run, whose stub always finished a title at once.
    "stop-ctrl-c-slow-title": lambda r, c: stop(r, c, "ctrl-c", True, True),
    "stop-sigterm-slow-title": lambda r, c: stop(r, c, "SIGTERM", True, True),
    "stop-sigkill": lambda r, c: stop(r, c, "SIGKILL", False),
    "stop-queued": lambda r, c: stop(r, c, "ctrl-c", False),
    "timeout-never-clears": lambda r, c: refuse(r, c, "queue_timeout", False),
    "timeout-clears": lambda r, c: refuse(r, c, "queue_timeout", True),
    "full-never-clears": lambda r, c: refuse(r, c, "queue_full", False),
    "full-clears": lambda r, c: refuse(r, c, "queue_full", True),
}


def main() -> int:
    part, *commands = sys.argv[1:]
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=3).close()
    except OSError:
        pass
    else:
        print("CANNOT RUN: this must run without a network beyond loopback")
        return 2
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root:
        try:
            PARTS[part](Path(root), commands)
        except CannotRun as e:
            print(f"CANNOT RUN: {e}")
            for log in Path(root).rglob("*.log"):
                print(f"--- {log.name}\n{log.read_text(errors='replace')[-3000:]}")
            return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    status = main()
    sys.stdout.flush()
    os._exit(status)  # some helper threads may still be waiting
