"""Token counts for the log line, read from a copy of what the backend sends."""

from __future__ import annotations

import json
import re

# Longest stream event kept while looking for counts. Longer ones are relayed
# like any other, but not read.
MAX_EVENT = 1024 * 1024

# Largest count believed, so that no backend can write a long number to the log.
MAX_COUNT = 10**12

# Before parsing: most events have no "usage", or a null one.
_HAS_USAGE = re.compile(rb'"usage"\s*:\s*\{')

Counts = tuple[int | None, int | None]


def token_counts(text: bytes) -> Counts:
    """Tokens in and out from a JSON reply or stream event; None if not given.

    Only whole numbers from 0 to MAX_COUNT are returned, so nothing else a backend puts there can
    reach the log.
    """
    try:
        reply = json.loads(text)
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(reply, dict):
        return None, None
    usage = reply.get("usage")
    if usage is None and isinstance(reply.get("response"), dict):
        usage = reply["response"].get("usage")  # the Responses API's last event
    if not isinstance(usage, dict):
        return None, None

    def count(*names: str) -> int | None:
        return next((usage[n] for n in names
                     if type(usage.get(n)) is int and 0 <= usage[n] <= MAX_COUNT), None)

    # Chat Completions names, then the Responses API's.
    return count("prompt_tokens", "input_tokens"), count("completion_tokens", "output_tokens")


class StreamUsage:
    """Finds the token counts in server-sent events, whatever pieces they come in.

    Holds at most one line of the stream, and never changes what it is given.
    """

    def __init__(self) -> None:
        self.counts: Counts = (None, None)
        self._line = bytearray()
        self._skip = False  # the current line is too long to keep

    @property
    def held(self) -> int:
        return len(self._line)

    def feed(self, chunk: bytes) -> None:
        *ended, rest = chunk.split(b"\n")
        for part in ended:
            self._add(part)
            self.end_line()
        self._add(rest)

    def _add(self, part: bytes) -> None:
        if self._skip or len(self._line) + len(part) > MAX_EVENT:
            self._skip = True
            self._line.clear()
        else:
            self._line += part

    def end_line(self) -> None:
        """Read the line so far. Also for a stream that ends without a newline."""
        if self._line.startswith(b"data:") and _HAS_USAGE.search(self._line):
            counts = token_counts(bytes(self._line[len(b"data:"):]))
            if counts != (None, None):
                self.counts = counts
        self._line.clear()
        self._skip = False
