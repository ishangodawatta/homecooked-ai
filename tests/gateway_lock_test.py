#!/usr/bin/env python3
"""Whether LOCK_FILE works between the host and the gateway's container.

Starts a temporary gateway container with a temporary lock file and a stub
model server, then takes the lock on the host with flock(1):
  1. while the host holds it, nothing reaches the stub and /status says so;
  2. after release, the waiting request starts within 1 s (three times);
  3. held past the wait limit, the caller gets 503 queue_timeout, and the next
     request after release succeeds;
  4. while a gateway job runs, "flock -n" on the host fails.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

from gateway_rig import Gateway, Report, Stub, call, chat_body, error_code, run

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


async def main(gw: Gateway, report: Report) -> None:
    async with Stub(gw.stub_port) as stub:
        for turn in (1, 2, 3):
            await held_then_released(gw, stub, report, turn)
        await past_the_wait_limit(gw, stub, report)
        await gateway_holds(gw, stub, report)


if __name__ == "__main__":
    run(main, __doc__, lock=True, MAX_CONCURRENCY=1, MAX_WAIT_SECONDS=MAX_WAIT)
