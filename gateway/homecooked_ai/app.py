"""The gateway: keys, queue, lock and pass-through to an OpenAI-compatible backend."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import secrets
import time
import traceback
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import TypeVar

import httpx2
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Config, Resolved
from .endpoints import CHAT, ENDPOINTS, Endpoint
from .errors import ApiError, bad_request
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
# Longest one write of an answer may wait for the caller to read. Until the answer
# ends it holds memory and, if streamed, a slot and the lock.
WRITE_SECONDS = 30
# Most of an answer written at once. The web server takes a write of any size
# without waiting, so only the next one shows whether the caller is reading.
WRITE_BYTES = 64 * 1024
# Most of a request sent to a backend at once; see Prepared.content().
SEND_BYTES = 64 * 1024
# Longest the health check of one backend may take in all. The others wait for it.
CHECK_SECONDS = 10
# What sending to a backend raises if it cannot be reached. All but the first are for
# a mistyped address, of which httpx2 checks only a part. A port over 65535 gives an
# OverflowError, in a group if it comes from connecting.
UNREACHABLE = (httpx2.HTTPError, httpx2.InvalidURL, ValueError, OverflowError, ExceptionGroup)


def is_fault(exc: Exception) -> bool:
    """Whether a failed call to a backend is due to its address or key, or to a fault
    here, and so not a server that is down, slow or refusing."""
    return (not isinstance(exc, httpx2.HTTPError)
            or isinstance(exc, (httpx2.UnsupportedProtocol, httpx2.LocalProtocolError)))


# The error of a job whose backend gave none, or an answer that is no JSON object.
BACKEND_ERROR = {"message": "The backend returned an error.", "type": "server_error",
                 "param": None, "code": "backend_error"}


def report(exc: Exception) -> None:
    """Log an exception that is dealt with. `capture` keeps its text out of the log."""
    logging.getLogger("homecooked_ai").error("", exc_info=exc)


def let_go(exc: BaseException | None) -> None:
    """Break the cycles that an exception, and those that led to it, are part of. It
    still says where it was raised.

    An exception holds the calls it went through, with all their variables, and asyncio,
    contextlib and Starlette keep it in some of those. Until Python's garbage collector
    ran, which takes no account of size, that would hold the request body, though
    BodyMemory no longer counts it.
    """
    while exc:
        traceback.clear_frames(exc.__traceback__)  # passes over calls still running
        behind = exc.__cause__ or exc.__context__
        if exc.__suppress_context__:  # never shown; Starlette's is a group with exc in it
            exc.__context__ = None
        exc = behind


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


@dataclass
class Prepared:
    key: Key
    model: str
    resolved: Resolved
    body: bytes  # as sent to the backend; much smaller than parsed JSON can be
    share: BodyShare
    bytes_in: int
    stream: bool  # pass the answer on as it arrives
    endpoint: Endpoint
    content_type: str  # of `body`
    end: float = math.inf  # by the event loop's clock, when its run must end; see admit()

    async def content(self) -> AsyncIterator[bytes]:
        """The body, for the HTTP client, which so holds only this object and the piece
        it is sending: finish() can then free the rest, whatever a failed call leaves."""
        for start in range(0, len(self.body), SEND_BYTES):
            yield self.body[start:start + SEND_BYTES]


@dataclass
class Gateway:
    settings: Settings
    config: Config
    keys: KeyStore
    log: Log
    client: httpx2.AsyncClient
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

    async def prepare(self, request: Request, key: Key, endpoint: Endpoint) -> Prepared:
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
            content_type = request.headers.get("content-type", "")
            return await self.prepare_body(raw, content_type, key, endpoint, share)
        except BaseException:
            share.release()
            raise

    async def prepare_body(self, raw: bytes, content_type: str, key: Key, endpoint: Endpoint,
                           share: BodyShare) -> Prepared:
        body = endpoint.body(raw, content_type)
        model = body.model
        resolved = self.config.resolve(model)
        if resolved is None and len(self.config.configured) < len(self.config.backends):
            # Parsed JSON can be many times larger than its text, so never keep
            # it across an await: then only one request's exists at a time.
            del body
            await self.poll_backends()  # a backend may have started or gained a model
            resolved = self.config.resolve(model)
            body = endpoint.body(raw, content_type)
        if resolved is None:
            raise ApiError(404, "invalid_request_error", "model_not_found",
                           f"Model '{model}' is not offered here.", "model")
        if not key.allows(model):
            raise ApiError(403, "permission_error", "model_not_allowed",
                           f"Model '{model}' is not allowed for this key.", "model")
        if resolved.recipe:
            if endpoint.recipe is None:
                raise bad_request(f"Model '{model}' is a recipe, which /v1/{endpoint.path} "
                                  "does not take.", "model")
            endpoint.recipe(body.fields, resolved.recipe)
        out = body.encode(resolved.backend_model)
        # Encoding can make it several times larger: 2 bytes of UTF-8 become 6.
        if len(out) > self.memory.limit:  # no use in trying again
            raise ApiError(413, "invalid_request_error", "request_too_large",
                           "Request body is larger than the gateway can hold once encoded.")
        self.check_room(len(out) - share.size)
        self.rate_limit(key)
        share.resize(len(out))
        stream = body.stream if endpoint.relay is None else endpoint.relay
        return Prepared(key, model, resolved, out, share, len(raw), stream, endpoint,
                        body.content_type)

    # --- Running a job -------------------------------------------------------

    async def admit(self, p: Prepared) -> float:
        """Wait for a slot and the host lock. Returns the time waited, in seconds.
        If this fails there is nothing to finish(): the request is discarded."""
        try:
            waited = await self.take_turn(p)
        except BaseException:
            p.share.release()
            raise
        p.end = asyncio.get_running_loop().time() + self.settings.max_run
        return waited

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
        p.body = b""  # no longer counted, so not to be kept

    def backend_request(self, p: Prepared) -> httpx2.Request:
        backend = p.resolved.backend
        # httpx2 would ask for compressed answers. A caller is not told of any
        # compression, so it could not read them.
        headers = {"content-type": p.content_type, "accept-encoding": "identity",
                   "content-length": str(len(p.body))}  # or it would be sent in chunks
        if backend.api_key:
            headers["authorization"] = f"Bearer {backend.api_key}"
        return self.client.build_request(
            "POST", f"{backend.url}/{p.endpoint.path}", headers=headers,
            content=p.content(),
            timeout=httpx2.Timeout(self.settings.backend_timeout, connect=10))

    async def send(self, p: Prepared) -> httpx2.Response:
        try:
            async with asyncio.timeout_at(p.end):
                return await self.client.send(self.backend_request(p), stream=True)
        except (TimeoutError, httpx2.TimeoutException):
            raise ApiError(504, "server_error", "backend_timeout",
                           "The backend took too long to answer.") from None
        except UNREACHABLE as e:
            if is_fault(e):
                report(e)
            raise ApiError(502, "server_error", "backend_unavailable",
                           "The backend could not be reached.",
                           retry_after=self.scheduler.retry_after()) from None

    async def run_buffered(self, p: Prepared) -> tuple[int, bytes, str]:
        """Run a non-streaming request after admit(). Returns status, body, type."""
        upstream = await self.send(p)
        try:
            async with asyncio.timeout_at(p.end):
                content = await upstream.aread()
        except (TimeoutError, httpx2.TimeoutException):
            raise ApiError(504, "server_error", "backend_timeout",
                           "The backend took too long to answer.") from None
        except httpx2.HTTPError:
            raise ApiError(502, "server_error", "backend_unavailable",
                           "The backend sent a malformed response.",
                           retry_after=self.scheduler.retry_after()) from None
        finally:
            await upstream.aclose()
        return upstream.status_code, content, content_type(upstream, "application/json")

    def log_request(self, rid: str, p: Prepared | None, key: Key | None, status: int,
                    wait: float | None, ran: float | None, bytes_out: int,
                    tokens: Counts = (None, None), path: str = "",
                    cut: str | None = None) -> None:
        tokens_in, tokens_out = tokens
        if not path and p:
            path = f"/v1/{p.endpoint.path}"
        self.log.emit(
            "info", "request", id=rid, path=path or None,
            key=key.name if key else None,
            model=p.model if p else None,
            backend=p.resolved.backend.name if p else None,
            status=status, stream=str(p.stream).lower() if p else None,
            queue_ms=int(wait * 1000) if wait is not None else None,
            run_ms=int(ran * 1000) if ran is not None else None,
            bytes_in=p.bytes_in if p else None, bytes_out=bytes_out,
            tokens_in=tokens_in, tokens_out=tokens_out,
            **({"cut": cut} if cut else {}))  # JSON lines would show a null

    # --- Health poll ---------------------------------------------------------

    async def poll_backends(self) -> None:
        for backend in self.config.backends.values():
            headers = {"authorization": f"Bearer {backend.api_key}"} if backend.api_key else {}
            try:
                async with asyncio.timeout(CHECK_SECONDS):
                    r = await self.client.get(f"{backend.url}/models", headers=headers, timeout=5)
                r.raise_for_status()
                # An id that is not text, or cannot be sent, would break the whole list.
                backend.listed = [m["id"] for m in r.json().get("data", [])
                                  if isinstance(m.get("id"), str) and m["id"].isprintable()]
                backend.up, backend.fault = True, None
            except TimeoutError:  # the backend is slow, which is no fault to report
                backend.up, backend.fault = False, None
            except Exception as e:  # whatever it is, the other backends need their turn
                let_go(e)  # a call for an unknown model waits for this, with its body
                backend.up = False
                fault = type(e) if is_fault(e) else None
                if fault and fault != backend.fault:  # once, not at every check
                    report(e)
                backend.fault = fault

    async def poll_forever(self) -> None:
        while True:
            await self.poll_backends()
            await asyncio.sleep(self.settings.health_interval)


def content_type(answer: httpx2.Response, default: str) -> str:
    """The backend's, written so that Starlette, which encodes it as Latin-1, sends
    the same bytes. It would raise for other characters."""
    value = answer.headers.get("content-type", default)
    return value.encode(answer.headers.encoding).decode("latin-1")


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
    try:
        if cancelled:
            if undo and not task.cancelled() and task.exception() is None:
                await undo(task.result())
            raise cancelled
        if task.cancelled():
            raise ClientDisconnect
        return task.result()
    except Exception as e:
        let_go(e)
        raise
    finally:
        del task, cancelled  # both hold an exception that holds this call; see let_go()


class CallerStalled(Exception):
    pass


def cut_by(exc: BaseException) -> str:
    """Who ended an answer that this exception cut short, for the log."""
    if isinstance(exc, asyncio.CancelledError):
        return "shutdown"
    if isinstance(exc, (TimeoutError, httpx2.TimeoutException)):
        return "limit"
    return "backend" if isinstance(exc, httpx2.HTTPError) else "gateway"


class TimedWrites:
    """ASGI middleware that drops a caller who takes nothing for WRITE_SECONDS.

    Every answer is written in pieces of at most WRITE_BYTES, and each write is
    timed by itself: the whole may take any time. Only writes are timed, so a slow
    backend does not count against the caller.

    When the answer has ended, however it did, `request.state.when_sent` is called,
    if set, with how much of the body the caller's connection took and, as `cut`, who
    ended the answer if its end was not written: a word listed in the README.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        sent, whole = 0, False
        cut = "caller"  # also if the app just returns: Starlette does if the caller leaves

        async def write(message: Message) -> None:
            nonlocal sent, whole
            try:
                async with asyncio.timeout(WRITE_SECONDS):
                    await send(message)
            except (TimeoutError, asyncio.CancelledError) as e:
                # The answer is left without its end, so it cannot pass for a whole one.
                # Cancelled here, at the limit on the run say, the caller was not
                # reading either, and nothing would time it from now on.
                if drop := scope.get("state", {}).get("drop_connection"):
                    drop()
                if isinstance(e, asyncio.CancelledError):
                    raise
                raise CallerStalled from None
            # The web server takes writes for a lost connection too, and drops them.
            if scope.get("state", {}).get("connected", lambda: True)():
                sent += len(message.get("body", b""))
                whole = (message["type"] == "http.response.body"
                         and not message.get("more_body", False))

        async def timed_send(message: Message) -> None:
            body = message.get("body", b"")
            if len(body) <= WRITE_BYTES:
                return await write(message)
            for start in range(0, len(body), WRITE_BYTES):
                await write({"type": "http.response.body", "more_body": True,
                             "body": body[start:start + WRITE_BYTES]})
                await asyncio.sleep(0)  # let the server see if that write failed
            # An end of its own, so that the last piece is waited for too.
            await write({**message, "body": b""})

        try:
            await self.app(scope, receive, timed_send)
        except CallerStalled:
            await asyncio.sleep(0)  # let the server see that the connection is gone
        except BaseException as e:
            cut = cut_by(e)
            raise
        finally:
            # Taken out, as it holds the request body, and the web server keeps the
            # state while the connection idles.
            if when_sent := scope.get("state", {}).pop("when_sent", None):
                when_sent(sent, cut=None if whole else cut)


class RelayResponse(StreamingResponse):
    """A StreamingResponse that awaits `cleanup` once when it ends, however it ends.
    At `end`, by the event loop's clock, it stops with TimeoutError. The web server
    then closes the connection, as for any error once an answer has begun.

    A `finally` inside the streamed generator is not enough: if the caller
    leaves before the first chunk is asked for, the generator never starts, and
    then its `finally` never runs.
    """

    def __init__(self, content: AsyncIterator[bytes], cleanup: Callable[[], Awaitable[None]],
                 end: float, **kwargs):
        super().__init__(content, **kwargs)
        self.cleanup, self.end = cleanup, end

    async def __call__(self, scope, receive, send) -> None:
        try:
            async with asyncio.timeout_at(self.end):
                await super().__call__(scope, receive, send)
        except Exception as e:
            let_go(e)
            raise
        finally:
            await self.cleanup()


def build_app(gw: Gateway, poll: bool = True,
              endpoints: tuple[Endpoint, ...] = ENDPOINTS) -> Starlette:

    def refuse(rid: str, e: ApiError, path: str, key: Key | None = None,
               p: Prepared | None = None) -> Response:
        """Log a refused call and answer it. `path` is a route, never the path as
        sent, which could hold anything."""
        gw.log_request(rid, p, key, e.status, None, None, 0, path=path)
        return e.response(rid)

    async def relay_api(request: Request, endpoint: Endpoint) -> Response:
        rid = _rid()
        key = p = None
        try:
            key = gw.authenticate(request)
            p = await gw.prepare(request, key, endpoint)
            wait = await while_connected(request, gw.admit(p),
                                         undo=lambda _: gw.finish(p, None))
        except ApiError as e:
            return refuse(rid, e, f"/v1/{endpoint.path}", key, p)
        except ClientDisconnect:
            gw.log_request(rid, p, key, 499, None, None, 0, path=f"/v1/{endpoint.path}")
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
            request.state.when_sent = partial(gw.log_request, rid, p, key, status, wait, ran,
                                              tokens=token_counts(content))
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
                request.state.when_sent = lambda _, cut: gw.log_request(
                    rid, p, key, upstream.status_code, wait, ran, sent, usage.counts, cut=cut)

        return RelayResponse(relay(), cleanup, p.end, status_code=upstream.status_code,
                             media_type=content_type(upstream, "text/event-stream"),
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
        """Run a job to its end, which it reaches whatever goes wrong. An exception
        left in the task would never be logged, and would hold the request."""
        try:
            await attempt_job(job, p)
        except Exception as e:
            let_go(e)
            if not isinstance(e, ApiError):
                report(e)
                e = ApiError(500, "server_error", "internal_error",
                             "The gateway failed unexpectedly.")
            job.status, job.result = "failed", None
            job.error = {**e.body()["error"], "status": e.status}
        finally:
            job.finished = int(time.time())

    async def attempt_job(job: Job, p: Prepared) -> None:
        await gw.admit(p)
        job.status, job.started = "running", int(time.time())
        started = time.monotonic()
        ran = None
        try:
            status, content, _ = await gw.run_buffered(p)
            ran = time.monotonic() - started
            parsed = None
            try:
                parsed = json.loads(content)
            except ValueError:
                pass
            except RecursionError as e:  # nested too deeply
                report(e)
            if 200 <= status < 300 and isinstance(parsed, dict):
                job.status, job.result = "succeeded", parsed
            else:
                err = (parsed or {}).get("error") if isinstance(parsed, dict) else None
                job.status = "failed"
                job.error = {**(err if isinstance(err, dict) else BACKEND_ERROR),
                             "status": status}
        finally:
            await gw.finish(p, ran)

    async def submit_job(request: Request) -> Response:
        rid = _rid()
        key = p = None
        expire_jobs()
        try:
            key = gw.authenticate(request)
            p = await gw.prepare(request, key, CHAT)
            try:
                if p.stream:
                    raise bad_request("'stream' must be false for /v1/jobs.", "stream")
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
        try:
            return JSONResponse(job.view(), headers={"X-Request-Id": rid})
        except (ValueError, RecursionError) as e:
            # Python reads some answers that it cannot write: NaN, half a surrogate
            # pair, or a level too many. Found here, as a check when the job ends
            # would write every answer twice.
            report(e)
            status = job.error["status"] if job.error else 200
            job.status, job.result = "failed", None
            job.error = {**BACKEND_ERROR, "status": status}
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

    middleware = [Middleware(TimedWrites)]  # outermost, so that it times every answer
    # Browsers may call the API from these web pages only. No cookies are
    # involved (the key is a bearer token), so credentials stay off.
    if gw.settings.cors_origins:
        middleware.append(Middleware(
            CORSMiddleware, allow_origins=list(gw.settings.cors_origins),
            allow_methods=["GET", "POST"], allow_headers=["authorization", "content-type"],
            expose_headers=["X-Request-Id", "X-Queue-Wait-Ms", "Retry-After", "Location"],
            allow_credentials=False, max_age=600))

    return Starlette(
        middleware=middleware,
        routes=[
            *(Route(f"/v1/{e.path}", partial(relay_api, endpoint=e), methods=["POST"])
              for e in endpoints),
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
                 httpx2.AsyncClient(
                     timeout=httpx2.Timeout(settings.backend_timeout, connect=10),
                     # All callers share the client, so it must keep no cookies.
                     cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[]))))
    return build_app(gw)
