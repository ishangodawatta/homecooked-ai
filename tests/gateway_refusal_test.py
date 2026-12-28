#!/usr/bin/env python3
"""Can a caller read why it was refused, with a large upload under way?

Starts a temporary gateway container and a stub model server. One caller at a
time sends 1, 5 and 15 MiB, 20 times each, and is refused: with 429, with
queue_full by MAX_QUEUE, and with queue_full by MAX_HELD_MB (if this gateway
has it). Each is tried with keep-alive and with "Connection: close".

An answer counts as read if the status, the error code and Retry-After all
arrive and the client reports no error. With keep-alive all must be read; with
"Connection: close" the counts are only printed, to compare two versions.

Needs curl. No reverse proxy is involved.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections import Counter
from pathlib import Path

from gateway_rig import (HOST, MIB, PACKAGE, CannotRun, Gateway, Report, Stub, call, chat_body,
                         error_code, run)

TRIES = 20
SIZES = (1, 5, 15)
PACED = 20 * MIB  # bytes a second
MODES = ("keep-alive", "close")
HAS_HELD_LIMIT = "MAX_HELD_MB" in (PACKAGE / "settings.py").read_text()


async def raw(gw: Gateway, key: str, body: Path, mode: str, rate: float = 0) -> tuple:
    status, headers, answer = await call(gw.port, key, body.read_bytes(), connection=mode,
                                         rate=rate)
    return status, error_code(answer), "retry-after" in headers


async def paced(gw: Gateway, key: str, body: Path, mode: str) -> tuple:
    return await raw(gw, key, body, mode, PACED)


async def curl(gw: Gateway, key: str, body: Path, mode: str, *options: str) -> tuple:
    process = await asyncio.create_subprocess_exec(
        "curl", "--disable", "--silent", "--noproxy", "*", "--max-time", "30", "--config", "-",
        "--header", f"Connection: {mode}", "--header", "Content-Type: application/json",
        "--data-binary", f"@{body}", *options,
        "--write-out", '\n{"code": %{http_code}, "headers": %{header_json}}',
        f"http://{HOST}:{gw.port}/v1/chat/completions",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    # The key goes in by stdin, so that it is not in the process list.
    out, _ = await process.communicate(f'header = "Authorization: Bearer {key}"\n'.encode())
    if process.returncode:
        raise OSError(f"curl exit {process.returncode}")
    answer, _, rest = out.partition(b"\n")
    info = json.loads(rest)
    return info["code"], error_code(json.loads(answer)), "retry-after" in info["headers"]


async def curl_no_expect(gw: Gateway, key: str, body: Path, mode: str) -> tuple:
    """As browsers do: send the body without asking first."""
    return await curl(gw, key, body, mode, "--header", "Expect:")


CLIENTS = (("raw", raw, SIZES), ("raw at 20 MiB/s", paced, (5,)),
           ("curl without Expect", curl_no_expect, SIZES), ("curl", curl, SIZES))


async def refusals(gw: Gateway, report: Report, bodies: dict[int, Path], what: str,
                   want: tuple, next_key) -> None:
    for mode in MODES:
        for name, client, sizes in CLIENTS:
            for size in sizes:
                key = await next_key()
                got: Counter = Counter()
                for _ in range(TRIES):
                    try:
                        result = await client(gw, key, bodies[size], mode)
                        got["read" if result == want else str(result)] += 1
                    except (OSError, EOFError, asyncio.TimeoutError) as e:
                        got[str(e) if "curl" in str(e) else type(e).__name__] += 1
                line = f"{what}, {mode}, {name}, {size} MiB"
                if mode == "keep-alive":
                    report.check(got == {"read": TRIES}, line, dict(got))
                else:
                    print(f"INFO {line}: {dict(got)}", flush=True)


async def settle(gw: Gateway, running: int, queued: int) -> None:
    for _ in range(100):
        _, _, status = await call(gw.port, gw.keys["main"], method="GET", path="/status")
        if (status["backends"][0]["running"], status["queue"]["length"]) == (running, queued):
            return
        await asyncio.sleep(0.05)
    raise CannotRun(f"the gateway never had {running} running and {queued} queued")


async def main(gw: Gateway, report: Report) -> None:
    main_key = gw.keys["main"]
    spare = iter([key for name, key in gw.keys.items() if name.startswith("one-use-")])

    async def spent_key() -> str:
        key = next(spare)
        if (await call(gw.port, key, chat_body()))[0] != 200:
            raise CannotRun("a new key was refused")
        return key

    async def same_key() -> str:
        return main_key

    with tempfile.TemporaryDirectory(prefix="gateway-test-") as folder:
        bodies = {}
        for size in SIZES:
            bodies[size] = Path(folder) / f"{size}"
            bodies[size].write_bytes(chat_body(size=size * MIB))
        async with Stub(gw.stub_port) as stub:
            await refusals(gw, report, bodies, "429", (429, "rate_limit_exceeded", True),
                           spent_key)

            async def blocked(what: str, sizes: list[int]) -> None:
                """Refusals while requests of these sizes hold the gateway."""
                stub.gate.clear()
                holders = []
                for i, size in enumerate(sizes):
                    holders.append(asyncio.create_task(
                        call(gw.port, main_key, chat_body(size=size), timeout=240)))
                    await settle(gw, 1, i)
                await refusals(gw, report, bodies, what, (503, "queue_full", True), same_key)
                stub.gate.set()
                statuses = [(await holder)[0] for holder in holders]
                report.check(statuses == [200] * len(sizes),
                             f"{what}: the requests kept end in 200", statuses)

            await blocked("queue_full by MAX_QUEUE", [100, 100])
            if HAS_HELD_LIMIT:
                await blocked("queue_full by MAX_HELD_MB", [20 * MIB - MIB // 2])
            else:
                print("INFO this gateway has no MAX_HELD_MB")
    now, peak = gw.memory_mib()
    print(f"INFO memory: {now:.0f} MiB now, {peak:.0f} MiB at peak")


if __name__ == "__main__":
    run(main, __doc__, one_use_keys=len(MODES) * sum(len(sizes) for *_, sizes in CLIENTS),
        MAX_CONCURRENCY=1, MAX_QUEUE=1, MAX_BODY_MB=20, MAX_HELD_MB=20, MAX_WAIT_SECONDS=300)
