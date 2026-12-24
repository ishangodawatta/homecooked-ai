"""Caller keys, stored as SHA-256 hashes in state/keys.json."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

KEY_PREFIX = "hck_"


@dataclass(frozen=True)
class Key:
    name: str
    sha256: str
    prefix: str = ""
    models: tuple[str, ...] = ("*",)
    rpm: int | None = None  # None: use DEFAULT_RPM
    priority: int = 0
    created: str = ""

    def allows(self, model: str) -> bool:
        return "*" in self.models or model in self.models


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    # 32 random bytes, URL-safe base64 without padding: 43 characters.
    return KEY_PREFIX + secrets.token_urlsafe(32)


def _parse(data: dict) -> list[Key]:
    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise ValueError("keys file must be an object with a 'keys' list")
    out = []
    for item in data["keys"]:
        digest = str(item["sha256"]).lower()
        # Accept llama-swap's "sha256:<hex>" form as well as bare hex.
        if digest.startswith("sha256:"):
            digest = digest[len("sha256:"):]
        if len(digest) != 64:
            raise ValueError(f"key {item.get('name')!r}: sha256 must be 64 hex digits")
        rpm = item.get("rpm")
        out.append(
            Key(
                name=str(item["name"]),
                sha256=digest,
                prefix=str(item.get("prefix", "")),
                models=tuple(item.get("models") or ["*"]),
                rpm=None if rpm is None else int(rpm),
                priority=int(item.get("priority", 0)),
                created=str(item.get("created", "")),
            )
        )
    return out


@dataclass
class KeyStore:
    """Reads the keys file again whenever it changes; keeps the last valid copy."""

    path: str
    _keys: list[Key] = field(default_factory=list)
    _stamp: tuple[float, int] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _refresh(self) -> None:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            self._keys, self._stamp = [], None
            return
        stamp = (st.st_mtime, st.st_size)
        if stamp == self._stamp:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                keys = _parse(json.load(f))
        except (OSError, ValueError, KeyError, TypeError):
            return  # keep the last valid copy
        self._keys, self._stamp = keys, stamp

    def keys(self) -> list[Key]:
        with self._lock:
            self._refresh()
            return list(self._keys)

    def lookup(self, presented: str) -> Key | None:
        digest = hash_key(presented)
        found = None
        # Compare against every entry so the time taken does not depend on
        # which entry matches.
        for key in self.keys():
            if hmac.compare_digest(digest, key.sha256):
                found = key
        return found

    # --- Changes, used by the CLI --------------------------------------------

    def _load_raw(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {"version": 1, "keys": []}
        _parse(data)  # refuse to rewrite a file we cannot read
        return data

    def _write_raw(self, data: dict) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        try:
            st = os.stat(self.path)
            owner = (st.st_uid, st.st_gid)
        except FileNotFoundError:
            st_dir = os.stat(directory)
            owner = (st_dir.st_uid, st_dir.st_gid)
        fd, tmp = tempfile.mkstemp(prefix=".keys.", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            if os.geteuid() == 0:
                # Inside the container we run as root; keep the host user's ownership.
                os.chown(tmp, *owner)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def add(self, name: str, models: list[str] | None = None, rpm: int | None = None,
            priority: int = 0) -> str:
        data = self._load_raw()
        if any(k.get("name") == name for k in data["keys"]):
            raise ValueError(f"a key named {name!r} already exists; revoke it first")
        key = new_key()
        entry = {
            "name": name,
            "sha256": hash_key(key),
            "prefix": key[:8],
            "models": models or ["*"],
            "priority": priority,
            "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if rpm is not None:
            entry["rpm"] = rpm
        data["keys"].append(entry)
        self._write_raw(data)
        return key

    def revoke(self, name: str) -> bool:
        data = self._load_raw()
        kept = [k for k in data["keys"] if k.get("name") != name]
        if len(kept) == len(data["keys"]):
            return False
        data["keys"] = kept
        self._write_raw(data)
        return True
