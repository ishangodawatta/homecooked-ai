"""One log line per request, and one per unexpected error. Never prompts, images,
outputs or keys."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}


class Log:
    def __init__(self, level: str = "info", fmt: str = "text", stream=None):
        self.level = LEVELS.get(level, 20)
        self.fmt = fmt
        self.stream = stream or sys.stdout

    def emit(self, level: str, event: str, **fields) -> None:
        if LEVELS.get(level, 20) < self.level:
            return
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.fmt == "json":
            line = json.dumps({"time": now, "level": level, "event": event, **fields})
        else:
            parts = [f"{k}={v}" for k, v in fields.items() if v is not None]
            line = " ".join([now, level, event, *parts])
        # A full disk or a closed pipe must not fail the request being logged.
        with contextlib.suppress(OSError, ValueError):
            print(line, file=self.stream, flush=True)


PACKAGE = str(Path(__file__).parent)


def _place(filename: str, line: int | None) -> str:
    return f"{'/'.join(Path(filename).parts[-2:])}:{line}"


def _steps(exc: BaseException) -> list[tuple[str, int]]:
    return [(frame.f_code.co_filename, line)
            for frame, line in traceback.walk_tb(exc.__traceback__)]


class ErrorLines(logging.Handler):
    """Writes what uvicorn, asyncio and other libraries log as `error` lines.

    Their messages and tracebacks can quote a request, an answer or a header, so
    none of that text is kept: only the kind of exception and places in the code.
    """

    def __init__(self, log: Log):
        super().__init__(logging.WARNING)
        self.log = log

    def emit(self, record: logging.LogRecord) -> None:
        fields = {"source": record.name}
        at = _place(record.pathname, record.lineno)
        # uvicorn logs some exceptions as the message itself.
        exc = record.exc_info[1] if record.exc_info else record.msg
        if isinstance(exc, BaseException):
            steps = _steps(exc)
            while isinstance(exc, BaseExceptionGroup):
                exc = exc.exceptions[0]
                steps += _steps(exc)  # a group's own say where our code was
            fields["type"] = f"{type(exc).__module__}.{type(exc).__qualname__}".removeprefix(
                "builtins.")
            if isinstance(exc, OSError):
                fields["errno"] = errno.errorcode.get(exc.errno)
            if steps:
                fields["raised"] = _place(*steps[-1])
                ours = [step for step in steps if step[0].startswith(PACKAGE)]
                at = _place(*(ours or steps)[-1])
        level = record.levelname.lower()
        self.log.emit(level if level in LEVELS else "error", "error", **fields, at=at)


def capture(log: Log) -> None:
    """Send everything that Python and its libraries would log through `log`."""
    logging.basicConfig(handlers=[ErrorLines(log)], level=logging.WARNING, force=True)
    sys.unraisablehook = lambda e: logging.getLogger("python").error("", exc_info=e.exc_value)
