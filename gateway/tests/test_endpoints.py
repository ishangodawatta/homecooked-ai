"""The table of endpoints can hold others than chat: made-up rows, tested over
HTTP, that differ from chat as embeddings and audio would."""

import asyncio
import contextlib

import httpx2
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.routing import Route

from conftest import serving, until
from homecooked_ai.app import build_app
from homecooked_ai.endpoints import ENDPOINTS, Endpoint
from homecooked_ai.errors import bad_request
from homecooked_ai.server import Connection

CHAT = "/v1/chat/completions"
MARK = b"SECRET"
AUDIO = [MARK + bytes(range(256)) * 20, b"\r\n\n\x00\xff" * 500]


class TrailerBody:
    """Any bytes, then a last line "model=NAME", as a form may name it after the file."""

    stream = False

    def __init__(self, raw: bytes, content_type: str):
        self.content_type = content_type
        self.before, found, name = raw.rpartition(b"\nmodel=")
        if not found:
            raise bad_request("'model' is required.", "model")
        self.model = name.decode()

    def encode(self, model: str) -> bytes:
        return self.before + b"\nmodel=" + model.encode()


NUMBERS = Endpoint("made-up/numbers", relay=False)
SOUND = Endpoint("made-up/sound", relay=True)
UPLOAD = Endpoint("made-up/upload", body=TrailerBody)

UPLOAD_TYPE = "multipart/made-up; boundary=SECRET-boundary"
# For each row: how to make a body for a model, the caller's type, the type the
# backend should get, and the answer's type.
ROWS = {
    NUMBERS: (lambda m: b'{"model": "%s", "input": "SECRET", "stream": true, "x": [1.5]}' % m,
              "application/json", "application/json", "application/json"),
    SOUND: (lambda m: b'{"input": "SECRET", "voice": "SECRET", "model": "%s"}' % m,
            "application/json", "application/json", "audio/pcm;rate=24000"),
    UPLOAD: (lambda m: b"".join(AUDIO) + b"\nmodel=%s" % m,
             UPLOAD_TYPE, UPLOAD_TYPE, "application/x-made-up"),
}
every_row = pytest.mark.parametrize("row", ROWS, ids=lambda row: row.path)

CONFIG = {"backends": [{"name": "b", "url": "http://set-later"}],
          "models": [{"name": "m", "backend": "b", "backend_model": "real-model"},
                     {"name": "other", "backend": "b"}],
          "recipes": [{"name": "recipe", "model": "m", "system_prompt": "Be brief."}]}


class Backend:
    """Records requests as they come, and answers each with AUDIO."""

    def __init__(self):
        self.got: list[tuple[str, str, bytes]] = []
        self.running = self.most_running = 0
        self.hold: asyncio.Event | None = None  # wait for it before the last piece
        self.gate: asyncio.Event | None = None  # wait for it before answering
        self.status = 200

    async def answer(self, request: Request):
        path = request.url.path
        self.got.append((path, request.headers["content-type"], await request.body()))
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        if self.gate:
            await self.gate.wait()
        self.running -= 1
        answer_type = next((r[3] for e, r in ROWS.items() if path.endswith(e.path)), "text/x")

        async def pieces():
            yield AUDIO[0]
            if self.hold:
                await self.hold.wait()
            yield AUDIO[1]
        return StreamingResponse(pieces(), self.status, headers={"content-type": answer_type})


@contextlib.asynccontextmanager
async def calling(h):
    """Gives the stub backend and a client of a gateway with the made-up rows."""
    stub = Backend()
    app = build_app(h.gw, poll=False, endpoints=(*ENDPOINTS, *ROWS))
    h.client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://gw")
    backend = Starlette(routes=[Route("/{path:path}", stub.answer, methods=["POST"])])
    async with (asyncio.timeout(20), serving(backend) as (url, _),
                httpx2.AsyncClient() as h.gw.client):
        h.gw.config.backends["b"].url = f"{url}/v1"
        async with (serving(app, http=Connection) as (address, _),
                    httpx2.AsyncClient(base_url=address) as client):
            yield stub, client


def call(h, client, row, key, model=b"m", **kw):
    body, sent_type, *_ = ROWS[row]
    return client.post(f"/v1/{row.path}", content=body(model),
                       headers={**h.auth(key), "content-type": sent_type}, **kw)


@every_row
async def test_only_the_model_changes_on_the_way(make, row):
    h = await make(CONFIG)
    body, _, backend_type, answer_type = ROWS[row]
    async with calling(h) as (backend, client):
        r = await call(h, client, row, h.key())
    assert backend.got == [(f"/v1/{row.path}", backend_type, body(b"real-model"))]
    assert r.status_code == 200 and r.content == b"".join(AUDIO)
    assert r.headers["content-type"] == answer_type
    # Collected answers have a length; those passed on as they arrive cannot.
    assert ("content-length" in r.headers) == (row is not SOUND)
    line, = h.log_lines
    assert f"path=/v1/{row.path} key=t model=m backend=b status=200" in line
    assert f"stream={'true' if row is SOUND else 'false'}" in line
    assert "SECRET" not in line and h.gw.memory.held == 0


async def test_an_answer_always_relayed_is_not_held_back(make):
    h = await make(CONFIG)
    async with calling(h) as (backend, client):
        backend.hold = asyncio.Event()
        body, sent_type, *_ = ROWS[SOUND]
        async with client.stream("POST", f"/v1/{SOUND.path}", content=body(b"m"),
                                 headers={**h.auth(h.key()), "content-type": sent_type}) as r:
            got = b""
            async for chunk in r.aiter_raw():
                got += chunk
                if len(got) >= len(AUDIO[0]):  # before the backend sends the rest
                    backend.hold.set()
        assert got == b"".join(AUDIO)


@every_row
async def test_checks_and_limits_are_those_of_chat(make, row):
    h = await make(CONFIG, max_body_mb=1)
    limited, once = h.key("limited", models=["other"]), h.key("once", rpm=1)
    async with calling(h) as (backend, client):
        async def refused(status, code, key, model=b"m", client=client):
            r = await call(h, client, row, key, model)
            assert (r.status_code, r.json()["error"]["code"]) == (status, code)

        await refused(401, "invalid_api_key", "hck_wrong")
        await refused(403, "model_not_allowed", limited)
        await refused(404, "model_not_found", once, b"nope")
        await refused(400, "invalid_request", once, b"recipe")
        # In process: over a socket, a caller still sending may see a reset.
        await refused(413, "request_too_large", once, b"m" * 1024 * 1024, h.client)
        assert backend.got == []
        assert (await call(h, client, row, once)).status_code == 200
        await refused(429, "rate_limit_exceeded", once)
        backend.status = 501  # the backend's own error, in no particular shape
        r = await call(h, client, row, h.key("free"))
        assert r.status_code == 501 and r.content == b"".join(AUDIO)
    assert len(h.log_lines) == 8 and "SECRET" not in "".join(h.log_lines)
    assert h.gw.memory.held == 0


@every_row
async def test_queue_is_shared_with_chat(make, row):
    h = await make(CONFIG, max_queue=1)
    key = h.key()
    async with calling(h) as (backend, client):
        backend.gate = asyncio.Event()
        chat = asyncio.create_task(client.post(CHAT, json={"model": "m"}, headers=h.auth(key)))
        await until(lambda: backend.running == 1)
        waiting = asyncio.create_task(call(h, client, row, key))
        await until(lambda: h.gw.scheduler.waiting == 1)
        full = await call(h, client, row, key)
        assert full.status_code == 503 and full.json()["error"]["code"] == "queue_full"
        backend.gate.set()
        assert (await chat).status_code == (await waiting).status_code == 200
    assert backend.most_running == 1 and len(backend.got) == 2
    assert h.gw.scheduler.slots["b"].running == 0 and h.gw.memory.held == 0


async def test_chat_is_as_before_beside_other_rows(make):
    h = await make(CONFIG)
    async with calling(h) as (backend, client):
        # Whatever type the caller gives, chat goes on as JSON; and it takes recipes.
        r = await client.post(CHAT, content=b'{"model": "recipe", "messages": []}',
                              headers={**h.auth(h.key()), "content-type": "text/plain"})
        assert r.status_code == 200 and "content-length" in r.headers
        assert backend.got == [(CHAT, "application/json",
                                b'{"model": "real-model", "messages": '
                                b'[{"role": "system", "content": "Be brief."}]}')]


@pytest.mark.parametrize("path", [
    "made-up/sound", "embeddings", "audio/speech", "audio/transcriptions"])
async def test_a_path_without_a_row_is_unknown(h, path):
    r = await h.client.post(f"/v1/{path}", json={"model": "m1"}, headers=h.auth(h.key()))
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    assert h.log_lines == []
