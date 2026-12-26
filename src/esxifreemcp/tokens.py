"""Bearer tokens for HTTP. The file holds only their hashes, so it cannot give them away."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from esxifreemcp.caller import Caller
from esxifreemcp.config import ACCESS
from esxifreemcp.errors import EsxiError

PREFIX = "esxi_"


def _hash(token: str) -> str:
    # Tokens are 256 random bits. There is nothing to guess, so a fast hash is enough.
    return hashlib.sha256(token.encode()).hexdigest()


class Tokens:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._stamp: tuple[int, int, int] | None = None
        self._known: dict[str, dict[str, Any]] = {}

    def load(self) -> dict[str, dict[str, Any]]:
        """All tokens by name. Reads the file again when it has changed."""
        with self._lock:
            try:
                info = self.path.stat()
                stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
                if stamp != self._stamp:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    for entry in data.values():
                        if entry["access"] not in ACCESS or not isinstance(entry["sha256"], str):
                            raise ValueError("an entry is not valid")
                    self._known, self._stamp = data, stamp
            except FileNotFoundError:
                self._known, self._stamp = {}, None
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise EsxiError(f"cannot read the tokens in {self.path}: {exc}") from exc
            return dict(self._known)

    def _save(self, entries: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp makes a file that only its owner can read.
        number, name = tempfile.mkstemp(dir=self.path.parent, prefix=".tokens")
        with os.fdopen(number, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=2)
        os.replace(name, self.path)

    def generate(self, name: str, access: str, days: int | None) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
            raise EsxiError("a token name takes letters, digits, dots, dashes and underscores")
        entries = self.load()
        if name in entries:
            raise EsxiError(f"there is a token called '{name}' already, revoke it first")
        token = PREFIX + secrets.token_urlsafe(32)
        now = int(time.time())
        entries[name] = {
            "sha256": _hash(token),
            "access": access,
            "created": now,
            "expires": now + days * 86400 if days else None,
        }
        self._save(entries)
        return token

    def revoke(self, name: str) -> None:
        entries = self.load()
        if name not in entries:
            raise EsxiError(f"there is no token called '{name}'")
        del entries[name]
        self._save(entries)

    def check(self, token: str) -> Caller | None:
        """Who a token belongs to, or None if it is unknown or has expired."""
        wanted = _hash(token)
        for name, entry in self.load().items():
            if secrets.compare_digest(entry["sha256"], wanted):
                if entry.get("expires") and time.time() >= entry["expires"]:
                    return None
                return Caller(name, entry["access"])
        return None
