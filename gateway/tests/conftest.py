import asyncio
import contextlib
import json
import os

import httpx2
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from homecooked_ai.app import Gateway, build_app
from homecooked_ai.config import Config
from homecooked_ai.keys import KeyStore
from homecooked_ai.logs import Log
from homecooked_ai.settings import Settings


async def pieces(chunks: list[bytes]):
    for chunk in chunks:
        yield chunk


class FakeBackend:
    """An OpenAI-compatible stub. Records what it received; can be slowed down."""

    def __init__(self, models=("m1", "m2")):
        self.models = list(models)
        self.received: list[dict] = []
        self.delay = 0.0
        self.running = 0
        self.max_running = 0
        self.fail_status: int | None = None
        self.paths: list[str] = []
        self.stream: list[bytes] | None = None  # sent as they are, in these pieces

    def app(self) -> Starlette:
        async def models(request: Request):
            return JSONResponse({"object": "list",
                                 "data": [{"id": m, "object": "model"} for m in self.models]})

        async def chat(request: Request):
            body = await request.json()
            self.received.append(body)
            self.running += 1
            self.max_running = max(self.max_running, self.running)
            try:
                await asyncio.sleep(body.get("delay", self.delay))
            finally:
                self.running -= 1
            if self.fail_status:
                return JSONResponse({"error": {"message": "bad", "type": "invalid_request_error",
                                               "param": None, "code": "bad"}},
                                    status_code=self.fail_status)
            if body.get("stream") and self.stream is not None:
                return StreamingResponse(pieces(self.stream), media_type="text/event-stream")
            if body.get("stream"):
                async def events():
                    for word in ["a", "b"]:
                        yield f"data: {json.dumps({'choices': [{'delta': {'content': word}}]})}\n\n"
                    yield "data: [DONE]\n\n"
                return StreamingResponse(events(), media_type="text/event-stream")
            return JSONResponse({"id": "chatcmpl-1", "object": "chat.completion",
                                 "model": body["model"],
                                 "choices": [{"index": 0, "message": {"role": "assistant",
                                                                      "content": "ok"},
                                              "finish_reason": "stop"}],
                                 "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                                 "echo": body})

        async def responses(request: Request):
            body = await request.json()
            self.received.append(body)
            self.paths.append("/v1/responses")
            if self.fail_status:
                return JSONResponse({"error": {"message": "bad", "type": "invalid_request_error",
                                               "param": None, "code": "bad"}},
                                    status_code=self.fail_status)
            if body.get("stream") and self.stream is not None:
                return StreamingResponse(pieces(self.stream), media_type="text/event-stream")
            if body.get("stream"):
                async def events():
                    yield ("event: response.output_text.delta\n"
                           f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'a'})}\n\n")
                    yield ("event: response.completed\n"
                           f"data: {json.dumps({'type': 'response.completed'})}\n\n")
                return StreamingResponse(events(), media_type="text/event-stream")
            return JSONResponse({"id": "resp_1", "object": "response", "model": body["model"],
                                 "status": "completed",
                                 "output": [{"type": "message", "role": "assistant",
                                             "content": [{"type": "output_text", "text": "ok"}]}],
                                 "usage": {"input_tokens": 5, "output_tokens": 2,
                                           "total_tokens": 7}})

        return Starlette(routes=[Route("/v1/models", models),
                                 Route("/v1/chat/completions", chat, methods=["POST"]),
                                 Route("/v1/responses", responses, methods=["POST"])])


class Harness:
    def __init__(self, tmp_path, config: dict | None = None, **overrides):
        self.backend = FakeBackend()
        self.keys_path = str(tmp_path / "keys.json")
        self.log_lines: list[str] = []
        settings = Settings(keys_file=self.keys_path, config_file="",
                            backend_url="http://backend/v1", **overrides)
        cfg = (Config.from_dict(config, settings) if config is not None
               else Config.load(settings))
        backend_client = httpx2.AsyncClient(transport=httpx2.ASGITransport(self.backend.app()))
        self.store = KeyStore(self.keys_path)

        class Sink:
            def __init__(s):
                s.lines = self.log_lines

            def write(s, text):
                if text.strip():
                    s.lines.append(text.strip())

            def flush(s):
                pass

        self.gw = Gateway(settings, cfg, self.store, Log("info", "text", Sink()), backend_client)
        self.app = build_app(self.gw, poll=False)
        self.client = httpx2.AsyncClient(transport=httpx2.ASGITransport(self.app),
                                        base_url="http://gw")

    def key(self, name="t", **kw) -> str:
        return self.store.add(name, **kw)

    async def start(self):
        await self.gw.poll_backends()
        return self

    def auth(self, key):
        return {"authorization": f"Bearer {key}"}


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path).start()
    yield harness
    await harness.client.aclose()


@pytest.fixture
def make(tmp_path):
    made = []

    async def factory(config=None, **overrides):
        sub = tmp_path / f"h{len(made)}"
        sub.mkdir()
        harness = await Harness(sub, config, **overrides).start()
        made.append(harness)
        return harness

    yield factory


class Caller:
    """A caller that can disconnect, which httpx2's in-process client cannot.

    Speaks ASGI to the gateway: sends the whole request at once, then stays
    connected until leave(). With `stall`, sending it a message of that ASGI
    type does not finish, as when a connection's buffer is full.
    """

    def __init__(self, h: Harness, path: str, key: str, body: dict, stall: str = ""):
        self.status: int | None = None
        self._stall = stall
        self._gone = asyncio.Event()
        self._messages = [{"type": "http.request", "body": json.dumps(body).encode(),
                           "more_body": False}]
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
                 "raw_path": path.encode(), "root_path": "", "query_string": b"",
                 "headers": [(b"authorization", f"Bearer {key}".encode())],
                 "client": ("127.0.0.1", 1), "server": ("gw", 80)}
        self.task = asyncio.create_task(h.app(scope, self._receive, self._send))

    async def _receive(self) -> dict:
        if self._messages:
            return self._messages.pop()
        await self._gone.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: dict) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        if message["type"] == self._stall:
            await asyncio.Event().wait()

    def leave(self) -> None:
        self._gone.set()


@contextlib.asynccontextmanager
async def serving(app, http="auto"):
    """Serve `app` on a free port of 127.0.0.1; gives its URL and server. For what an
    in-process client cannot show: buffers that fill, and compressed answers."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", http=http,
                                           log_level="critical"))
    task = asyncio.create_task(server.serve())
    await until(lambda: server.started)
    try:
        yield "http://%s:%d" % server.servers[0].sockets[0].getsockname(), server
    finally:
        server.should_exit = server.force_exit = True
        await task


async def until(condition, timeout: float = 2) -> None:
    """Wait until condition() holds; fail the test if it does not in time."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)
