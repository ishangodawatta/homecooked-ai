"""The gateway: keys, queue, lock and pass-through to an OpenAI-compatible backend."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import TypeVar

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .config import Config, Resolved
from .keys import Key, KeyStore
from .logs import Log
from .scheduler import BodyMemory, BodyShare, HostLock, QueueFull, QueueTimeout, Scheduler
from .settings import Settings
from .usage import Counts, StreamUsage, token_counts

T = TypeVar("T")

# Longest an upload may pause, and longest it may take in all. Until it ends it
# holds memory that other callers then cannot have.
UPLOAD_IDLE_SECONDS = 30
UPLOAD_SECONDS = 300
# Longest the gateway goes on reading the body of a request it has refused.
DISCARD_SECONDS = 30
# Longest one write of a streamed answer may wait for the caller to read. Until
# the stream ends it holds a slot and the lock.
WRITE_SECONDS = 30


class ApiError(Exception):
    def __init__(self, status: int, type_: str, code: str, message: str,
                 param: str | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.type, self.code, self.param = status, type_, code, param
        self.message, self.retry_after = message, retry_after

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type,
                          "param": self.param, "code": self.code}}

    def response(self, request_id: str) -> JSONResponse:
        headers = {"X-Request-Id": request_id}
        if self.retry_after is not None:
            headers["Retry-After"] = str(self.retry_after)
        if self.status == 408:  # the rest of the body is still to come
            headers["Connection"] = "close"
        return JSONResponse(self.body(), status_code=self.status, headers=headers)


def _bad(message: str, param: str | None = None) -> ApiError:
    return ApiError(400, "invalid_request_error", "invalid_request", message, param)


@dataclass
class Job:
    id: str
    key: str
    model: str
    created: int
    status: str = "queued"
    started: int | None = None
    finished: int | None = None
    result: dict | None = None
    error: dict | None = None
    task: asyncio.Task | None = None

    def view(self) -> dict:
        return {"id": self.id, "object": "job", "status": self.status,
                "created": self.created, "started": self.started,
                "finished": self.finished, "model": self.model,
                "result": self.result, "error": self.error}


# The OpenAI-compatible endpoints passed through, as paths under the backend's
# base URL: Chat Completions and the newer Responses API.
CHAT = "chat/completions"
RESPONSES = "responses"


@dataclass
class Prepared:
    key: Key
    model: str
    resolved: Resolved
    body: bytes  # as sent to the backend; much smaller than parsed JSON can be
    share: BodyShare
    bytes_in: int
    stream: bool
    api: str = CHAT


@dataclass
class Gateway:
    settings: Settings
    config: Config
    keys: KeyStore
    log: Log
    client: httpx.AsyncClient
    scheduler: Scheduler = field(init=False)
    lock: HostLock = field(init=False)
    memory: BodyMemory = field(init=False)
    hits: dict[str, deque] = field(default_factory=lambda: defaultdict(deque))
    jobs: dict[str, Job] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.scheduler = Scheduler(self.settings.max_queue)
        for b in self.config.backends.values():
            self.scheduler.add_backend(b.name, b.concurrency)
        self.lock = HostLock(self.settings.lock_file)
        self.memory = BodyMemory(self.settings.max_held_mb * 1024 * 1024)

    # --- Checks --------------------------------------------------------------

    def authenticate(self, request: Request) -> Key:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        key = self.keys.lookup(token.strip()) if scheme.lower() == "bearer" and token else None
        if key is None:
            raise ApiError(401, "invalid_request_error", "invalid_api_key",
                           "Missing or invalid API key.")
        return key

    def rate_limit(self, key: Key, count: bool = True) -> None:
        """Refuse a key over its limit. With count=False, only check."""
        rpm = self.settings.default_rpm if key.rpm is None else key.rpm
        if rpm <= 0:
            return
        now = time.monotonic()
        window = self.hits[key.name]
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= rpm:
            wait = int(60 - (now - window[0])) + 1
            raise ApiError(429, "rate_limit_error", "rate_limit_exceeded",
                           "Rate limit for this key reached.", retry_after=wait)
        if count:
            window.append(now)

    def queue_full(self, message: str = "The queue is full.") -> ApiError:
        return ApiError(503, "server_error", "queue_full", message,
                        retry_after=self.scheduler.retry_after())

    def check_room(self, size: int) -> None:
        if not self.memory.room_for(size):
            raise self.queue_full("The requests already here hold too much data.")

    async def read_body(self, request: Request, stream: AsyncIterator[bytes],
                        share: BodyShare) -> bytes:
        limit = self.settings.max_body_mb * 1024 * 1024
        declared = request.headers.get("content-length")
        if declared and declared.isdigit():
            if int(declared) > limit:
                raise ApiError(413, "invalid_request_error", "request_too_large",
                               f"Request body is larger than {self.settings.max_body_mb} MiB.")
            self.check_room(int(declared))
        chunks, size = [], 0
        now = asyncio.get_running_loop().time
        end = now() + UPLOAD_SECONDS
        try:
            async with asyncio.timeout_at(min(end, now() + UPLOAD_IDLE_SECONDS)) as patience:
                async for chunk in stream:
                    size += len(chunk)
                    if size > limit:
                        raise ApiError(
                            413, "invalid_request_error", "request_too_large",
                            f"Request body is larger than {self.settings.max_body_mb} MiB.")
                    # Only what has arrived counts, not what the caller declared.
                    self.check_room(len(chunk))
                    share.resize(size)
                    chunks.append(chunk)
                    patience.reschedule(min(end, now() + UPLOAD_IDLE_SECONDS))
            return b"".join(chunks)
        except TimeoutError:
            raise ApiError(408, "invalid_request_error", "upload_timeout",
                           "The request body took too long to arrive.") from None
        finally:
            chunks.clear()  # an exception's traceback would keep them alive

    async def discard(self, stream: AsyncIterator[bytes]) -> None:
        """Read the rest of a refused body and keep none of it. If the answer
        came while the caller was still sending, the connection could be reset
        and the caller would never see why it was refused."""
        left = self.settings.max_body_mb * 1024 * 1024
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(DISCARD_SECONDS):
                async for chunk in stream:
                    left -= len(chunk)
                    if left < 0:
                        return

    @staticmethod
    def parse(raw: bytes) -> dict:
        try:
            body = json.loads(raw)
        except ValueError:
            raise _bad("Request body is not valid JSON.") from None
        if not isinstance(body, dict):
            raise _bad("Request body must be a JSON object.")
        if not isinstance(body.get("model"), str) or not body["model"]:
            raise _bad("'model' is required.", "model")
        return body

    async def prepare(self, request: Request, key: Key, api: str = CHAT) -> Prepared:
        """Read and check a request. The result holds its share of the body
        memory until admit() fails or finish() is called."""
        share = BodyShare(self.memory)
        stream = request.stream()
        try:
            try:
                # Refuse what is sure to be refused later before keeping its body.
                self.rate_limit(key, count=False)
                if self.scheduler.full:
                    raise self.queue_full()
                raw = await self.read_body(request, stream, share)
            except ApiError as e:
                share.release()
                if e.status not in (408, 413):  # too slow, or of any size
                    await self.discard(stream)
                raise
            return await self.prepare_body(raw, key, api, share)
        except BaseException:
            share.release()
            raise

    async def prepare_body(self, raw: bytes, key: Key, api: str, share: BodyShare) -> Prepared:
        body = self.parse(raw)
        model = body["model"]
        resolved = self.config.resolve(model)
        if resolved is None and len(self.config.configured) < len(self.config.backends):
            # Parsed JSON can be many times larger than its text, so never keep
            # it across an await: then only one request's exists at a time.
            del body
            await self.poll_backends()  # a backend may have started or gained a model
            resolved = self.config.resolve(model)
            body = self.parse(raw)
        if resolved is None:
            raise ApiError(404, "invalid_request_error", "model_not_found",
                           f"Model '{model}' is not offered here.", "model")
        if not key.allows(model):
            raise ApiError(403, "permission_error", "model_not_allowed",
                           f"Model '{model}' is not allowed for this key.", "model")
        body["model"] = resolved.backend_model
        recipe = resolved.recipe
        if recipe and api == RESPONSES:
            # The same recipe in the Responses API's terms: instructions and
            # text.format. The recipe's prompt comes first, as with Chat.
            if recipe.system_prompt:
                given = body.get("instructions")
                body["instructions"] = (f"{recipe.system_prompt}\n\n{given}"
                                        if isinstance(given, str) and given
                                        else recipe.system_prompt)
            if recipe.schema is not None:
                text = body.get("text") if isinstance(body.get("text"), dict) else {}
                body["text"] = {**text, "format": {
                    "type": "json_schema", "name": recipe.name,
                    "schema": recipe.schema, "strict": True}}
        elif recipe:
            if recipe.system_prompt:
                body["messages"] = [{"role": "system", "content": recipe.system_prompt},
                                    *(body.get("messages") or [])]
            if recipe.schema is not None:
                body["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": recipe.name, "schema": recipe.schema, "strict": True}}
        out = json.dumps(body).encode()
        # Encoding can make it several times larger: 2 bytes of UTF-8 become 6.
        if len(out) > self.memory.limit:  # no use in trying again
            raise ApiError(413, "invalid_request_error", "request_too_large",
                           "Request body is larger than the gateway can hold once encoded.")
        self.check_room(len(out) - share.size)
        self.rate_limit(key)
        share.resize(len(out))
        return Prepared(key, model, resolved, out, share, len(raw), bool(body.get("stream")), api)

    # --- Running a job -------------------------------------------------------

    async def admit(self, p: Prepared) -> float:
        """Wait for a slot and the host lock. Returns the time waited, in seconds.
        If this fails there is nothing to finish(): the request is discarded."""
        try:
            return await self.take_turn(p)
        except BaseException:
            p.share.release()
            raise

    async def take_turn(self, p: Prepared) -> float:
        start = time.monotonic()
        deadline = start + self.settings.max_wait
        backend = p.resolved.backend.name
        try:
            await self.scheduler.acquire(backend, p.key.priority, self.settings.max_wait)
        except QueueFull:
            raise self.queue_full() from None
        except QueueTimeout:
            raise ApiError(503, "server_error", "queue_timeout",
                           "The request waited too long for its turn.",
                           retry_after=self.scheduler.retry_after()) from None
        try:
            await self.lock.acquire(deadline)
        except BaseException as exc:
            self.scheduler.release(backend)
            if isinstance(exc, QueueTimeout):
                raise ApiError(503, "server_error", "queue_timeout",
                               "The machine is reserved by another program.",
                               retry_after=self.scheduler.retry_after()) from None
            raise
        return time.monotonic() - start

    async def finish(self, p: Prepared, ran: float | None) -> None:
        await self.lock.release()
        self.scheduler.release(p.resolved.backend.name, ran)
        p.share.release()

    def backend_request(self, p: Prepared) -> httpx.Request:
        backend = p.resolved.backend
        # httpx would ask for compressed answers. A caller is not told of any
        # compression, so it could not read them.
        headers = {"content-type": "application/json", "accept-encoding": "identity"}
        if backend.api_key:
            headers["authorization"] = f"Bearer {backend.api_key}"
        return self.client.build_request(
            "POST", f"{backend.url}/{p.api}", headers=headers,
            content=p.body,
            timeout=httpx.Timeout(self.settings.backend_timeout, connect=10))

    async def send(self, p: Prepared) -> httpx.Response:
        try:
            return await self.client.send(self.backend_request(p), stream=True)
        except httpx.TimeoutException:
            raise ApiError(504, "server_error", "backend_timeout",
                           "The backend took too long to answer.") from None
        except httpx.HTTPError:
            raise ApiError(502, "server_error", "backend_unavailable",
                           "The backend could not be reached.",
                           retry_after=self.scheduler.retry_after()) from None

    async def run_buffered(self, p: Prepared) -> tuple[int, bytes, str]:
        """Run a non-streaming request after admit(). Returns status, body, type."""
        upstream = await self.send(p)
        try:
            content = await upstream.aread()
        except httpx.TimeoutException:
            raise ApiError(504, "server_error", "backend_timeout",
                           "The backend took too long to answer.") from None
        except httpx.HTTPError:
            raise ApiError(502, "server_error", "backend_unavailable",
                           "The backend sent a malformed response.",
                           retry_after=self.scheduler.retry_after()) from None
        finally:
            await upstream.aclose()
        return (upstream.status_code, content,
                upstream.headers.get("content-type", "application/json"))

    def log_request(self, rid: str, p: Prepared | None, key: Key | None, status: int,
                    wait: float | None, ran: float | None, bytes_out: int,
                    tokens: Counts = (None, None), path: str = "") -> None:
        tokens_in, tokens_out = tokens
        if not path and p:
            path = f"/v1/{p.api}"
        self.log.emit(
            "info", "request", id=rid, path=path or None,
            key=key.name if key else None,
            model=p.model if p else None,
            backend=p.resolved.backend.name if p else None,
            status=status, stream=str(p.stream).lower() if p else None,
            queue_ms=int(wait * 1000) if wait is not None else None,
            run_ms=int(ran * 1000) if ran is not None else None,
            bytes_in=p.bytes_in if p else None, bytes_out=bytes_out,
            tokens_in=tokens_in, tokens_out=tokens_out)

    # --- Health poll ---------------------------------------------------------

    async def poll_backends(self) -> None:
        for backend in self.config.backends.values():
            headers = {"authorization": f"Bearer {backend.api_key}"} if backend.api_key else {}
            try:
                r = await self.client.get(f"{backend.url}/models", headers=headers, timeout=5)
                r.raise_for_status()
                backend.listed = [m["id"] for m in r.json().get("data", []) if "id" in m]
                backend.up = True
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                backend.up = False

    async def poll_forever(self) -> None:
        while True:
            await self.poll_backends()
            await asyncio.sleep(self.settings.health_interval)


def _rid() -> str:
    return "req_" + secrets.token_urlsafe(9)


async def _disconnected(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def while_connected(request: Request, work: Coroutine[None, None, T],
                          undo: Callable[[T], Awaitable[None]] | None = None) -> T:
    """Run `work`, cancelling it with ClientDisconnect if the caller leaves.

    For use once the request body has been read. Work that finishes in spite of
    being cancelled is returned as usual, so that a slot it took is not lost.
    If this call is itself cancelled it cannot return anything, so it passes
    the result of finished work to `undo`.
    """
    task = asyncio.create_task(work)
    watcher = asyncio.create_task(_disconnected(request))
    cancelled = None
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError as e:
        cancelled = e
    watcher.cancel()
    while not task.done():  # again if need be: a wait can swallow one cancellation
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=1)
        except asyncio.CancelledError as e:  # do not leave the work running
            cancelled = e
    if cancelled:
        if undo and not task.cancelled() and task.exception() is None:
            await undo(task.result())
        raise cancelled
    if task.cancelled():
        raise ClientDisconnect
    return task.result()


class CallerStalled(Exception):
    pass


class RelayResponse(StreamingResponse):
    """A StreamingResponse that awaits `cleanup` once when it ends, however it ends.

    A `finally` inside the streamed generator is not enough: if the caller
    leaves before the first chunk is asked for, the generator never starts, and
    then its `finally` never runs.

    It also ends if the caller takes nothing for WRITE_SECONDS. Only writes are
    timed, so a slow backend does not count against the caller.
    """

    def __init__(self, content: AsyncIterator[bytes], cleanup: Callable[[], Awaitable[None]],
                 **kwargs):
        super().__init__(content, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send) -> None:
        async def timed_send(message) -> None:
            try:
                async with asyncio.timeout(WRITE_SECONDS):
                    await send(message)
            except TimeoutError:
                raise CallerStalled from None

        try:
            await super().__call__(scope, receive, timed_send)
        except CallerStalled:
            # The answer is left without its end, so it cannot pass for a whole one.
            if drop := scope.get("state", {}).get("drop_connection"):
                drop()
        finally:
            await self.cleanup()


def build_app(gw: Gateway, poll: bool = True) -> Starlette:

    def refuse(rid: str, e: ApiError, path: str, key: Key | None = None,
               p: Prepared | None = None) -> Response:
        """Log a refused call and answer it. `path` is a route, never the path as
        sent, which could hold anything."""
        gw.log_request(rid, p, key, e.status, None, None, 0, path=path)
        return e.response(rid)

    async def chat(request: Request) -> Response:
        return await relay_api(request, CHAT)

    async def responses(request: Request) -> Response:
        return await relay_api(request, RESPONSES)

    async def relay_api(request: Request, api: str) -> Response:
        rid = _rid()
        key = p = None
        try:
            key = gw.authenticate(request)
            p = await gw.prepare(request, key, api)
            wait = await while_connected(request, gw.admit(p),
                                         undo=lambda _: gw.finish(p, None))
        except ApiError as e:
            return refuse(rid, e, f"/v1/{api}", key, p)
        except ClientDisconnect:
            gw.log_request(rid, p, key, 499, None, None, 0, path=f"/v1/{api}")
            return Response(status_code=499)
        headers = {"X-Request-Id": rid, "X-Queue-Wait-Ms": str(int(wait * 1000))}
        started = time.monotonic()
        if not p.stream:
            try:
                status, content, ctype = await while_connected(request, gw.run_buffered(p))
            except ApiError as e:
                await gw.finish(p, None)
                gw.log_request(rid, p, key, e.status, wait, time.monotonic() - started, 0)
                resp = e.response(rid)
                resp.headers["X-Queue-Wait-Ms"] = headers["X-Queue-Wait-Ms"]
                return resp
            except ClientDisconnect:
                await gw.finish(p, None)
                gw.log_request(rid, p, key, 499, wait, time.monotonic() - started, 0)
                return Response(status_code=499)
            except BaseException:
                await gw.finish(p, None)
                raise
            ran = time.monotonic() - started
            await gw.finish(p, ran)
            gw.log_request(rid, p, key, status, wait, ran, len(content),
                           token_counts(content))
            return Response(content, status_code=status, media_type=ctype, headers=headers)

        try:
            # Until the backend answers; RelayResponse watches from then on.
            upstream = await while_connected(request, gw.send(p),
                                             undo=lambda answer: answer.aclose())
        except ApiError as e:
            await gw.finish(p, None)
            gw.log_request(rid, p, key, e.status, wait, None, 0)
            return e.response(rid)
        except ClientDisconnect:
            await gw.finish(p, None)
            gw.log_request(rid, p, key, 499, wait, None, 0)
            return Response(status_code=499)
        except BaseException:
            await gw.finish(p, None)
            raise

        sent = 0
        usage = StreamUsage()

        async def relay() -> AsyncIterator[bytes]:
            nonlocal sent
            # Uncompressed, should the backend compress in spite of being asked not to.
            async for chunk in upstream.aiter_bytes():
                sent += len(chunk)
                usage.feed(chunk)
                yield chunk

        async def cleanup() -> None:
            try:
                await upstream.aclose()
            finally:
                ran = time.monotonic() - started
                await gw.finish(p, ran)
                usage.end_line()
                gw.log_request(rid, p, key, upstream.status_code, wait, ran, sent, usage.counts)

        return RelayResponse(relay(), cleanup, status_code=upstream.status_code,
                             media_type=upstream.headers.get("content-type",
                                                             "text/event-stream"),
                             headers=headers)

    async def models(request: Request) -> Response:
        rid = _rid()
        try:
            key = gw.authenticate(request)
        except ApiError as e:
            return refuse(rid, e, "/v1/models")
        created = int(time.time())
        seen, data = set(), []
        for name, backend in gw.config.offered():
            if name in seen or not key.allows(name):
                continue
            seen.add(name)
            data.append({"id": name, "object": "model", "created": created, "owned_by": backend})
        return JSONResponse({"object": "list", "data": data}, headers={"X-Request-Id": rid})

    async def health(request: Request) -> Response:
        return JSONResponse({"status": "ok"}, headers={"X-Request-Id": _rid()})

    async def status(request: Request) -> Response:
        rid = _rid()
        try:
            gw.authenticate(request)
        except ApiError as e:
            return refuse(rid, e, "/status")
        backends = [{"name": b.name, "up": b.up,
                     "running": gw.scheduler.slots[b.name].running,
                     "concurrency": gw.scheduler.slots[b.name].concurrency}
                    for b in gw.config.backends.values()]
        return JSONResponse({
            "busy": any(b["running"] for b in backends),
            "queue": {"length": gw.scheduler.waiting, "max": gw.settings.max_queue},
            "backends": backends,
            "lock": {"enabled": gw.lock.enabled, "held_elsewhere": gw.lock.held_elsewhere()},
        }, headers={"X-Request-Id": rid})

    def expire_jobs() -> None:
        now = time.time()
        for jid in [j.id for j in gw.jobs.values()
                    if j.finished and now - j.finished > gw.settings.job_ttl]:
            gw.jobs.pop(jid, None)

    async def run_job(job: Job, p: Prepared) -> None:
        try:
            await gw.admit(p)
        except ApiError as e:
            job.status, job.finished = "failed", int(time.time())
            job.error = {**e.body()["error"], "status": e.status}
            return
        job.status, job.started = "running", int(time.time())
        started = time.monotonic()
        ran = None
        try:
            status, content, _ = await gw.run_buffered(p)
            ran = time.monotonic() - started
            parsed = None
            with contextlib.suppress(ValueError):
                parsed = json.loads(content)
            if 200 <= status < 300 and isinstance(parsed, dict):
                job.status, job.result = "succeeded", parsed
            else:
                err = (parsed or {}).get("error") if isinstance(parsed, dict) else None
                job.status = "failed"
                job.error = {**(err if isinstance(err, dict) else {
                    "message": "The backend returned an error.", "type": "server_error",
                    "param": None, "code": "backend_error"}), "status": status}
        except ApiError as e:
            job.status, job.error = "failed", {**e.body()["error"], "status": e.status}
        finally:
            job.finished = int(time.time())
            await gw.finish(p, ran)

    async def submit_job(request: Request) -> Response:
        rid = _rid()
        key = p = None
        expire_jobs()
        try:
            key = gw.authenticate(request)
            p = await gw.prepare(request, key)
            try:
                if p.stream:
                    raise _bad("'stream' must be false for /v1/jobs.", "stream")
                if gw.scheduler.waiting >= gw.settings.max_queue:
                    raise gw.queue_full()
            except ApiError:
                p.share.release()
                raise
        except ApiError as e:
            return refuse(rid, e, "/v1/jobs", key, p)
        except ClientDisconnect:  # before the whole job had arrived
            gw.log_request(rid, p, key, 499, None, None, 0, path="/v1/jobs")
            return Response(status_code=499)
        job = Job("job_" + secrets.token_urlsafe(12), key.name, p.model, int(time.time()))
        gw.jobs[job.id] = job
        job.task = asyncio.create_task(run_job(job, p))
        gw.log.emit("info", "job", id=rid, job=job.id, key=key.name, model=p.model,
                    backend=p.resolved.backend.name, bytes_in=p.bytes_in)
        view = job.view()
        return JSONResponse({k: view[k] for k in ("id", "object", "status", "created", "model")},
                            status_code=202,
                            headers={"X-Request-Id": rid, "Location": f"/v1/jobs/{job.id}"})

    async def get_job(request: Request) -> Response:
        rid = _rid()
        expire_jobs()
        try:
            key = gw.authenticate(request)
        except ApiError as e:
            return refuse(rid, e, "/v1/jobs/{id}")
        job = gw.jobs.get(request.path_params["job_id"])
        if job is None or job.key != key.name:
            return refuse(rid, ApiError(404, "invalid_request_error", "job_not_found",
                                        "No such job."), "/v1/jobs/{id}", key)
        return JSONResponse(job.view(), headers={"X-Request-Id": rid})

    async def not_found(request: Request, exc) -> Response:
        return ApiError(404, "invalid_request_error", "not_found",
                        "Unknown path.").response(_rid())

    @contextlib.asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(gw.poll_forever()) if poll else None
        gw.log.emit("info", "start", host=gw.settings.host, port=gw.settings.port,
                    backends=",".join(gw.config.backends), lock=gw.lock.enabled)
        try:
            yield
        finally:
            if task:
                task.cancel()
            await gw.client.aclose()

    # Browsers may call the API from these web pages only. No cookies are
    # involved (the key is a bearer token), so credentials stay off.
    middleware = []
    if gw.settings.cors_origins:
        middleware.append(Middleware(
            CORSMiddleware, allow_origins=list(gw.settings.cors_origins),
            allow_methods=["GET", "POST"], allow_headers=["authorization", "content-type"],
            expose_headers=["X-Request-Id", "X-Queue-Wait-Ms", "Retry-After", "Location"],
            allow_credentials=False, max_age=600))

    return Starlette(
        middleware=middleware,
        routes=[
            Route("/v1/chat/completions", chat, methods=["POST"]),
            Route("/v1/responses", responses, methods=["POST"]),
            Route("/v1/models", models, methods=["GET"]),
            Route("/v1/jobs", submit_job, methods=["POST"]),
            Route("/v1/jobs/{job_id}", get_job, methods=["GET"]),
            Route("/status", status, methods=["GET"]),
            Route("/health", health, methods=["GET"]),
        ],
        exception_handlers={404: not_found},
        lifespan=lifespan,
    )


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or Settings.from_env()
    gw = Gateway(settings, Config.load(settings), KeyStore(settings.keys_file),
                 Log(settings.log_level, settings.log_format),
                 httpx.AsyncClient(timeout=httpx.Timeout(settings.backend_timeout, connect=10)))
    return build_app(gw)
