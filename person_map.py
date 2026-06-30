"""Persistent mapping from card path to incremental person number.

Each unique card (identified by top_folder/company/card_name) is assigned a
person number the first time it is seen. The assignment is saved atomically so
re-running against the same card always returns the same number, and numbers
never reset between sessions.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path


class PersonMap:
    """Assigns and persists incremental person numbers per card path."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._map: dict[str, int] = {}
        self._next: int = 1
        self._load()

    # --- Persistence ---------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            self._map = {k: int(v) for k, v in data.get("map", {}).items()}
            self._next = int(data.get("next", 1))
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    def _save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump({"map": self._map, "next": self._next}, f, indent=2, sort_keys=True)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, self.path)

    # --- Public API ----------------------------------------------------------

    @staticmethod
    def card_key(top_name: str, company_name: str, card_name: str) -> str:
        return f"{top_name}/{company_name}/{card_name}"

    def get_or_assign(self, key: str) -> int:
        """Return the person number for ``key``, assigning a new one if needed."""
        with self._lock:
            if key not in self._map:
                self._map[key] = self._next
                self._next += 1
                self._save()
            return self._map[key]
