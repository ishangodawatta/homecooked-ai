"""One log line per request. Never prompts, images, outputs or keys."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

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
        print(line, file=self.stream, flush=True)
