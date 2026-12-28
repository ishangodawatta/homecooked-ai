#!/usr/bin/env python3
"""What unwanted traffic does to the gateway.

Starts a temporary gateway container and a stub model server, then sends:
  1. 200 calls at once without a key, each declaring a 20 MiB body, repeated
     for 3 s;
  2. 200 connections that send half a request and stop, held for 60 s;
  3. calls with a key limited to one model and 10 requests a minute;
  4. 40 calls at once with a valid key and 20 MiB bodies. Memory is judged once
     each is running, queued or refused.
/health must answer within 1 s throughout.

Memory is the resident memory of the gateway process (VmRSS, VmHWM).
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter

from gateway_rig import (HOST, MIB, MODEL, OTHER_MODEL, CannotRun, Gateway, HealthProber, Report,
                         Stub, call, chat_body, error_code, request_head, run)

BODY = 20 * MIB  # the default MAX_BODY_MB, exactly
MAX_QUEUE = 32
UPLOADS = 40


async def no_key(gw: Gateway, report: Report) -> None:
    async def attempt() -> int:
        reader, writer = await asyncio.open_connection(HOST, gw.port)
        try:
            piece = b"x" * 65536
            writer.write(request_head("POST", "/v1/chat/completions", None, BODY) + piece)
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            try:  # keep pushing after the refusal: it must not pile up
                for _ in range(15):
                    writer.write(piece)
                    await asyncio.wait_for(writer.drain(), 1)
            except (OSError, asyncio.TimeoutError):
                pass
            return int(head.split()[1])
        finally:
            writer.close()

    before, _ = gw.memory_mib()
    with HealthProber(gw.port, every=0.002) as prober:
        began = time.monotonic()
        got = await asyncio.gather(*(attempt() for _ in range(200)), return_exceptions=True)
        _, peak = gw.memory_mib()
        # One burst can end before /health has been called three times, so
        # repeat it. Memory is judged on the first.
        while time.monotonic() - began < 3:
            got += await asyncio.gather(*(attempt() for _ in range(200)), return_exceptions=True)
    _, later = gw.memory_mib()
    statuses = Counter(r if isinstance(r, int) else type(r).__name__ for r in got)
    report.check(statuses == {401: len(got)}, "no key: all calls get 401", dict(statuses))
    report.check(peak - before < 50, "no key: memory grows by less than 50 MiB",
                 f"{before:.0f} MiB before, {peak:.0f} MiB at peak")
    print(f"INFO no key: {later:.0f} MiB at peak after {len(got)} calls")
    prober.report(report, "no key")


async def half_sent(gw: Gateway, report: Report) -> None:
    """Half the connections stop within the headers, half within the body. The
    second kind needs a valid key, as others are refused before the body."""
    body = chat_body(size=1000)
    head = request_head("POST", "/v1/chat/completions", gw.keys["main"], len(body))
    halves = [head[:len(head) // 2], head + body[:len(body) // 2]] * 100
    writers = []
    results: list[object] = []
    with HealthProber(gw.port) as prober:
        try:
            for half in halves:
                _, writer = await asyncio.open_connection(HOST, gw.port)
                writers.append(writer)
                writer.write(half)
                await writer.drain()
            for pause in (0, 30, 30):
                await asyncio.sleep(pause)
                try:
                    status, *_ = await call(gw.port, gw.keys["main"], chat_body(), timeout=10)
                    results.append(status)
                except (OSError, EOFError, asyncio.TimeoutError) as e:
                    results.append(type(e).__name__)
        finally:
            for writer in writers:
                writer.close()
    report.check(results == [200] * 3,
                 "half-sent: a normal request completes at 0, 30 and 60 s", results)
    prober.report(report, "half-sent")


async def limited_key(gw: Gateway, report: Report) -> None:
    key = gw.keys["limited"]
    with HealthProber(gw.port, every=0.002) as prober:
        status, _, answer = await call(gw.port, key, chat_body(OTHER_MODEL))
        report.check((status, error_code(answer)) == (403, "model_not_allowed"),
                     "limited key: another model gets 403", f"{status} {error_code(answer)}")
        got = [await call(gw.port, key, chat_body(MODEL)) for _ in range(11)]
    statuses = [status for status, *_ in got]
    report.check(statuses == [200] * 10 + [429] and "retry-after" in got[-1][1],
                 "limited key: the eleventh request in a minute gets 429", statuses)
    prober.report(report, "limited key")


async def large_bodies(gw: Gateway, stub: Stub, report: Report) -> None:
    """The stub holds its answer until every upload is running, queued or
    refused, so that all the bodies the gateway keeps are in memory at once.
    How many it keeps is for the gateway to decide; each it keeps must end in 200."""
    body = chat_body(size=BODY)
    assert len(body) == BODY
    before, _ = gw.memory_mib()
    stub.gate.clear()
    with HealthProber(gw.port) as prober:
        tasks = [asyncio.create_task(call(gw.port, gw.keys["main"], body, timeout=90))
                 for _ in range(UPLOADS)]
        ran = queued = refused = 0
        settled = False
        for _ in range(200):
            await asyncio.sleep(0.2)
            try:
                _, _, status = await call(gw.port, gw.keys["main"], method="GET", path="/status",
                                          timeout=10)
            except (OSError, EOFError, asyncio.TimeoutError):
                if not gw.state()["Running"]:
                    break
                continue
            ran, queued = status["backends"][0]["running"], status["queue"]["length"]
            refused = sum(t.done() for t in tasks)  # nothing kept can finish yet
            if ran + queued + refused == UPLOADS:
                settled = True
                break
        _, held = gw.memory_mib()
        stub.gate.set()
        got = await asyncio.gather(*tasks, return_exceptions=True)
    _, peak = gw.memory_mib()
    state = gw.state()
    results = Counter(f"{r[0]} {error_code(r[2]) or 'ok'}" if isinstance(r, tuple)
                      else type(r).__name__ for r in got)
    print(f"INFO large bodies: {dict(results)}; {before:.0f} MiB before, {held:.0f} MiB peak "
          f"once settled, {peak:.0f} MiB peak overall")
    report.check(peak < 1024, "large bodies: memory stays below 1 GiB",
                 "killed at the memory cap" if state["OOMKilled"] else f"{peak:.0f} MiB at peak")
    prober.report(report, "large bodies")
    report.check(state["Running"], "large bodies: the gateway is still running afterwards")
    if not settled:
        if state["Running"]:
            raise CannotRun("large bodies: some uploads were never running, queued or refused, "
                            "so the memory figure does not cover the case it is meant to")
        return
    print(f"INFO large bodies: {ran} ran at once, {queued} queued, {refused} refused")
    completed = sum(isinstance(r, tuple) and r[0] == 200 for r in got)
    report.check(completed == ran + queued > 0, "large bodies: every upload it kept ends in 200",
                 f"{completed} of {ran + queued}")
    dropped = sum(not isinstance(r, tuple) for r in got)
    if dropped:
        print(f"FINDING large bodies: {dropped} callers saw a dropped connection, not an answer")


async def main(gw: Gateway, report: Report) -> None:
    async with Stub(gw.stub_port) as stub:
        await no_key(gw, report)  # first, while the peak is still the start-up peak
        await half_sent(gw, report)
        await limited_key(gw, report)
        await large_bodies(gw, stub, report)


if __name__ == "__main__":
    run(main, __doc__, MAX_CONCURRENCY=1, MAX_QUEUE=MAX_QUEUE, MAX_BODY_MB=20,
        MAX_WAIT_SECONDS=300)
