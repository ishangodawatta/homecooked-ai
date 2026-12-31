"""Settings read from the environment (.env through Docker Compose, or
through --env-file when the gateway runs without Docker)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass


def load_env_file(path: str) -> None:
    """Put KEY=VALUE lines from path into os.environ.

    Follows the parts of Docker Compose's env_file format that .env uses:
    blank lines and lines starting with # are skipped, an optional "export "
    prefix is dropped, a quoted value ends at its closing quote (not at \\" or
    \\'), and any other value ends at a space followed by #. As with Compose, the
    file wins over variables already set. Unlike Compose, $NAME and escapes such
    as \\n are kept as written; in single quotes Compose keeps them too.
    """
    with open(path, encoding="utf-8") as f:
        for number, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            name, sep, value = line.partition("=")
            name = name.strip()
            if not sep or not name.replace("_", "").isalnum() or name[0].isdigit():
                raise ValueError(f"{path}:{number}: expected KEY=VALUE")
            value = value.strip()
            if m := re.match(r'"((?:[^"\\]|\\.)*)"', value):
                value = re.sub(r'\\(["\\])', r"\1", m[1])
            elif m := re.match(r"'((?:[^'\\]|\\.)*)'", value):
                value = m[1].replace("\\'", "'")
            else:
                value = value.partition(" #")[0].rstrip()
            os.environ[name] = value


def _int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


def _origins(name: str) -> tuple[str, ...]:
    """Comma-separated web origins, each exactly scheme://host[:port]."""
    out = []
    for item in os.environ.get(name, "").split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        scheme, sep, rest = origin.partition("://")
        if (scheme not in ("http", "https") or not sep or not rest
                or any(c in rest for c in "/*?#@ ")):
            raise ValueError(f"{name}: not an origin like https://app.example.com: {item.strip()!r}")
        out.append(origin.lower())
    return tuple(out)


def _str(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8642
    backend_url: str = "http://127.0.0.1:11434/v1"
    backend_api_key: str = ""
    backend_timeout: int = 900
    max_run: int = 1800
    max_concurrency: int = 1
    max_queue: int = 32
    max_wait: int = 300
    max_body_mb: int = 20
    max_held_mb: int = 256
    default_rpm: int = 0
    job_ttl: int = 3600
    lock_file: str = ""
    log_level: str = "info"
    log_format: str = "text"
    keys_file: str = "state/keys.json"
    config_file: str = "config/config.toml"
    health_interval: int = 30
    cors_origins: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.max_held_mb < self.max_body_mb:
            raise ValueError("MAX_HELD_MB must be at least MAX_BODY_MB")
        if self.max_run < 1:
            raise ValueError("MAX_RUN_SECONDS must be at least 1")

    @classmethod
    def from_env(cls) -> "Settings":
        max_body_mb = _int("MAX_BODY_MB", 20)
        backend_timeout = _int("BACKEND_TIMEOUT_SECONDS", 900)
        return cls(
            host=_str("GATEWAY_HOST", "127.0.0.1"),
            port=_int("GATEWAY_PORT", 8642),
            backend_url=_str("BACKEND_URL", "http://127.0.0.1:11434/v1").rstrip("/"),
            backend_api_key=os.environ.get("BACKEND_API_KEY", ""),
            backend_timeout=backend_timeout,
            max_run=_int("MAX_RUN_SECONDS", max(1800, backend_timeout)),
            max_concurrency=_int("MAX_CONCURRENCY", 1),
            max_queue=_int("MAX_QUEUE", 32),
            max_wait=_int("MAX_WAIT_SECONDS", 300),
            max_body_mb=max_body_mb,
            max_held_mb=_int("MAX_HELD_MB", max(256, max_body_mb)),
            default_rpm=_int("DEFAULT_RPM", 0),
            job_ttl=_int("JOB_TTL_SECONDS", 3600),
            lock_file=_str("LOCK_FILE", ""),
            log_level=_str("LOG_LEVEL", "info").lower(),
            log_format=_str("LOG_FORMAT", "text").lower(),
            keys_file=_str("KEYS_FILE", "state/keys.json"),
            config_file=_str("CONFIG_FILE", "config/config.toml"),
            cors_origins=_origins("CORS_ORIGINS"),
        )
