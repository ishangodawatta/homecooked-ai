#!/usr/bin/env python3
"""Whether LOCK_FILE works between the host and the gateway's container, and
whether callers that disconnect lose their place.

Starts a temporary gateway container with a temporary lock file and a stub
model server, then takes the lock on the host with flock(1):
  1. while the host holds it, nothing reaches the stub and /status says so;
  2. after release, the waiting request starts within 1 s (three times);
  3. held past the wait limit, the caller gets 503 queue_timeout, and the next
     request after release succeeds;
  4. while a gateway job runs, "flock -n" on the host fails.

Then callers disconnect from non-streaming requests:
  5. queued behind a running job: it leaves the queue within 2 s and never
     reaches the stub, and the caller behind it is served next;
  6. waiting for the host's lock: it never reaches the stub, in the 2 s after
     the lock is released;
  7. while its job runs: the gateway closes its request to the stub and frees
     the slot within 2 s.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from gateway_rig import (HOST, CannotRun, Gateway, Report, Stub, call, chat_body, error_code,
                         request_head, run)

MAX_WAIT = 5


class HostLock:
    """Holds the lock from the host through flock(1), as a benchmark would."""

    def __init__(self, path: Path):
        self._process = subprocess.Popen(
            ["flock", str(path), "sh", "-c", "echo held; exec cat"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert self._process.stdout is not None
        if self._process.stdout.readline() != b"held\n":
            raise RuntimeError("flock did not take the lock")

    def release(self) -> float:
        """Release the lock. Returns the time just before the release."""
        asked = time.monotonic()
        self._process.communicate(timeout=10)
        return asked


def host_can_lock(path: Path) -> bool:
    return subprocess.run(["flock", "-n", str(path), "true"], timeout=10).returncode == 0


async def reached(stub: Stub, count: int, timeout: float = 10) -> bool:
    """Whether the stub has had `count` requests in all before the timeout."""
    deadline = time.monotonic() + timeout
    while len(stub.arrivals) < count and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return len(stub.arrivals) >= count


async def held_then_released(gw: Gateway, stub: Stub, report: Report, turn: int) -> None:
    key, seen = gw.keys["main"], len(stub.arrivals)
    lock = HostLock(gw.lock_path)
    try:
        waiting = asyncio.create_task(call(gw.port, key, chat_body()))
        await asyncio.sleep(2)
        _, _, status = await call(gw.port, key, method="GET", path="/status")
        report.check(len(stub.arrivals) == seen, f"held {turn}: nothing reaches the stub in 2 s")
        report.check(status["lock"] == {"enabled": True, "held_elsewhere": True},
                     f"held {turn}: /status shows held_elsewhere", status["lock"])
    finally:
        released = lock.release()
    started = await reached(stub, seen + 1)
    delay = stub.arrivals[seen] - released if started else float("inf")
    report.check(delay < 1, f"released {turn}: the waiting request starts within 1 s",
                 f"{delay:.3f} s")
    status, *_ = await waiting
    report.check(status == 200, f"released {turn}: it completes", status)


async def past_the_wait_limit(gw: Gateway, stub: Stub, report: Report) -> None:
    key, seen = gw.keys["main"], len(stub.arrivals)
    lock = HostLock(gw.lock_path)
    try:
        started = time.monotonic()
        status, headers, answer = await call(gw.port, key, chat_body())
        waited = time.monotonic() - started
    finally:
        lock.release()
    report.check((status, error_code(answer)) == (503, "queue_timeout"),
                 f"wait limit of {MAX_WAIT} s: the caller gets 503 queue_timeout",
                 f"{status} {error_code(answer)} after {waited:.2f} s, "
                 f"Retry-After {headers.get('retry-after')}")
    report.check(len(stub.arrivals) == seen, "wait limit: it never reached the stub")
    status, *_ = await call(gw.port, key, chat_body())
    report.check(status == 200, "wait limit: the next request after release succeeds", status)


async def gateway_holds(gw: Gateway, stub: Stub, report: Report) -> None:
    seen = len(stub.arrivals)
    report.check(host_can_lock(gw.lock_path), "idle gateway: the host can take the lock")
    stub.gate.clear()
    running = asyncio.create_task(call(gw.port, gw.keys["main"], chat_body()))
    try:
        started = await reached(stub, seen + 1)
        report.check(started and not host_can_lock(gw.lock_path),
                     "job running: flock -n on the host fails")
    finally:
        stub.gate.set()
    status, *_ = await running
    report.check(status == 200 and host_can_lock(gw.lock_path),
                 "job finished: the host can take the lock again")


async def send_only(gw: Gateway, text: str = "") -> asyncio.StreamWriter:
    """Send a whole request and return its connection, for closing early."""
    _, writer = await asyncio.open_connection(HOST, gw.port)
    body = chat_body(text=text)
    writer.write(request_head("POST", "/v1/chat/completions", gw.keys["main"], len(body)) + body)
    await writer.drain()
    return writer


async def status_within(gw: Gateway, wanted: Callable[[dict], bool], timeout: float) -> bool:
    """Whether /status satisfies `wanted` before the timeout."""
    deadline = time.monotonic() + timeout
    while True:
        _, _, status = await call(gw.port, gw.keys["main"], method="GET", path="/status")
        if wanted(status):
            return True
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.05)


def queued(count: int) -> Callable[[dict], bool]:
    return lambda status: status["queue"]["length"] == count


def idle(status: dict) -> bool:
    return status["queue"]["length"] == 0 and status["backends"][0]["running"] == 0


async def need(gw: Gateway, wanted: Callable[[dict], bool], what: str) -> None:
    if not await status_within(gw, wanted, 10):
        raise CannotRun(f"set-up: {what}")


async def leaves_the_queue(gw: Gateway, stub: Stub, report: Report) -> None:
    seen, read = len(stub.arrivals), len(stub.texts)
    stub.gate.clear()
    running = asyncio.create_task(call(gw.port, gw.keys["main"], chat_body(text="running")))
    try:
        if not await reached(stub, seen + 1):
            raise CannotRun("set-up: the first job did not start")
        leaver = await send_only(gw, "leaver")
        await need(gw, queued(1), "the caller that leaves was not queued")
        behind = asyncio.create_task(call(gw.port, gw.keys["main"], chat_body(text="behind")))
        await need(gw, queued(2), "the caller behind it was not queued")
        leaver.close()
        report.check(await status_within(gw, queued(1), 2),
                     "disconnect while queued: it leaves the queue within 2 s")
    finally:
        stub.gate.set()
    statuses = [(await task)[0] for task in (running, behind)]
    await need(gw, idle, "the gateway did not become idle")
    report.check(statuses == [200, 200],
                 "disconnect while queued: the other two callers are served", statuses)
    report.check(stub.texts[read:read + 2] == ["running", "behind"],
                 "disconnect while queued: the caller behind it is served next",
                 f"reached the stub: {', '.join(stub.texts[read:])}")
    report.check(len(stub.arrivals) == seen + 2,
                 "disconnect while queued: it never reaches the stub",
                 f"{len(stub.arrivals) - seen} requests reached it, expected 2")


async def leaves_the_lock(gw: Gateway, stub: Stub, report: Report) -> None:
    seen = len(stub.arrivals)
    lock = HostLock(gw.lock_path)
    try:
        leaver = await send_only(gw)
        await need(gw, lambda s: s["backends"][0]["running"] == 1,
                   "the caller did not get as far as the lock")
        leaver.close()
        await asyncio.sleep(1)
    finally:
        lock.release()
    await asyncio.sleep(2)
    report.check(len(stub.arrivals) == seen,
                 "disconnect while waiting for the lock: it never reaches the stub")
    await need(gw, idle, "the gateway did not become idle")


async def leaves_while_running(gw: Gateway, stub: Stub, report: Report) -> None:
    """Twenty times, as the slot and the request to the stub end separately:
    each has 2 s from when the caller leaves."""
    freed = 0
    closed = []  # seconds until the stub saw each request closed
    for _ in range(20):
        seen, dropped = len(stub.arrivals), stub.dropped
        stub.gate.clear()
        try:
            leaver = await send_only(gw)
            if not await reached(stub, seen + 1):
                raise CannotRun("set-up: the job did not start")
            leaver.close()
            left = time.monotonic()
            freed += await status_within(gw, idle, 2)
            while stub.dropped == dropped and time.monotonic() - left < 2:
                await asyncio.sleep(0.001)
            if stub.dropped == dropped + 1:
                closed.append(time.monotonic() - left)
        finally:
            stub.gate.set()
        await need(gw, idle, "the gateway did not become idle")
    report.check(freed == 20, "disconnect while running: the slot is free within 2 s",
                 f"{freed} of 20")
    report.check(len(closed) == 20,
                 "disconnect while running: the request to the stub is closed within 2 s",
                 f"{len(closed)} of 20, slowest {max(closed, default=0):.3f} s")


async def main(gw: Gateway, report: Report) -> None:
    async with Stub(gw.stub_port) as stub:
        for turn in (1, 2, 3):
            await held_then_released(gw, stub, report, turn)
        await past_the_wait_limit(gw, stub, report)
        await gateway_holds(gw, stub, report)
        await leaves_the_queue(gw, stub, report)
        await leaves_the_lock(gw, stub, report)
        await leaves_while_running(gw, stub, report)


if __name__ == "__main__":
    run(main, __doc__, lock=True, MAX_CONCURRENCY=1, MAX_WAIT_SECONDS=MAX_WAIT)
