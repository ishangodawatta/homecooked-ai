"""Per-backend slots with a priority queue, and the optional host lock file."""

from __future__ import annotations

import asyncio
import fcntl
import heapq
import itertools
import os
import time


class QueueFull(Exception):
    pass


class QueueTimeout(Exception):
    pass


class Slots:
    """`concurrency` slots; waiters are served by highest priority, then arrival."""

    def __init__(self, concurrency: int):
        self.concurrency = max(1, concurrency)
        self.running = 0
        self._heap: list[tuple[int, int, asyncio.Future]] = []
        self._seq = itertools.count()

    @property
    def waiting(self) -> int:
        return sum(1 for *_, fut in self._heap if not fut.done())

    @property
    def busy(self) -> bool:
        """Whether a new job would have to wait."""
        return self.running >= self.concurrency or self.waiting > 0

    async def acquire(self, priority: int, timeout: float) -> None:
        if not self.busy:
            self.running += 1
            return
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (-priority, next(self._seq), fut))
        try:
            await asyncio.wait_for(asyncio.shield(fut), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            if fut.done() and not fut.cancelled():
                # The slot was handed over just as we gave up: give it back.
                self.release()
            else:
                fut.cancel()
            if isinstance(exc, asyncio.TimeoutError):
                raise QueueTimeout from None
            raise

    def release(self) -> None:
        while self._heap:
            *_, fut = heapq.heappop(self._heap)
            if not fut.done():
                fut.set_result(None)  # the slot passes straight to this waiter
                return
        self.running -= 1


class Scheduler:
    def __init__(self, max_queue: int):
        self.max_queue = max_queue
        self.slots: dict[str, Slots] = {}
        self.run_times: list[float] = []

    def add_backend(self, name: str, concurrency: int) -> None:
        self.slots[name] = Slots(concurrency)

    @property
    def waiting(self) -> int:
        return sum(s.waiting for s in self.slots.values())

    @property
    def full(self) -> bool:
        """Whether a new job would be refused, whichever backend it is for."""
        return self.waiting >= self.max_queue and all(s.busy for s in self.slots.values())

    async def acquire(self, backend: str, priority: int, timeout: float) -> None:
        slots = self.slots[backend]
        if slots.busy and self.waiting >= self.max_queue:
            raise QueueFull
        await slots.acquire(priority, timeout)

    def release(self, backend: str, run_seconds: float | None = None) -> None:
        self.slots[backend].release()
        if run_seconds is not None:
            self.run_times = (self.run_times + [run_seconds])[-20:]

    def retry_after(self) -> int:
        avg = sum(self.run_times) / len(self.run_times) if self.run_times else 5.0
        return max(1, int(avg * (self.waiting + 1)))


class BodyMemory:
    """Counts the bytes of request bodies held, against one limit for them all."""

    def __init__(self, limit: int):
        self.limit = limit
        self.held = 0

    def room_for(self, size: int) -> bool:
        return self.held + size <= self.limit


class BodyShare:
    """The part of a BodyMemory that one request holds, until release()."""

    def __init__(self, memory: BodyMemory):
        self._memory = memory
        self._size = 0

    def resize(self, size: int) -> None:
        self._memory.held += size - self._size
        self._size = size

    def release(self) -> None:
        self.resize(0)


class HostLock:
    """An exclusive flock on LOCK_FILE, shared by all jobs running at once.

    The first running job takes the lock; later ones join it; the last to
    finish releases it. While another program holds it, new jobs wait.
    """

    def __init__(self, path: str):
        self.path = path
        self._fd: int | None = None
        self._holders = 0
        self._mutex = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.path)

    def _try_lock(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    async def acquire(self, deadline: float) -> None:
        if not self.enabled:
            return
        while True:
            async with self._mutex:
                if self._holders or self._try_lock():
                    self._holders += 1
                    return
            if time.monotonic() >= deadline:
                raise QueueTimeout
            await asyncio.sleep(0.25)

    async def release(self) -> None:
        if not self.enabled:
            return
        async with self._mutex:
            self._holders -= 1
            if self._holders == 0 and self._fd is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
                self._fd = None

    def held_elsewhere(self) -> bool:
        if not self.enabled or self._holders:
            return False
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
