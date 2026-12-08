"""Google accounts = Chrome profiles. The program never sees a password: you sign in once in a normal Chrome
window that belongs to the profile, and the profile keeps you signed in."""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable

from .config import data_dir


@dataclass(frozen=True)
class Account:
    name: str
    profile_dir: Path


def profiles_root() -> Path:
    d = data_dir() / "profiles"
    d.mkdir(parents=True, exist_ok=True)
    return d


def make_accounts(names: list[str], root: Path | None = None) -> list[Account]:
    root = root or profiles_root()
    out = []
    for name in names:
        safe = re.sub(r"[^\w.@-]+", "_", name.strip()).strip("_") or "account"
        out.append(Account(name.strip(), root / safe))
    return out


class BudgetStore:
    """Per-account daily bookkeeping (resets every day): how many clips were made and whether Flow said
    'no credits'. The count is only an estimate for planning; Flow's own answer is what really counts."""

    def __init__(self, path: Path | None = None, today: Callable[[], str] = lambda: date.today().isoformat()):
        self.path = path or data_dir() / "budget.json"
        self.today = today
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("date") == self.today()}

    def _save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _entry(self, data: dict, name: str) -> dict:
        return data.setdefault(name, {"date": self.today(), "used": 0, "exhausted": False})

    def used(self, name: str) -> int:
        with self._lock:
            return self._load().get(name, {}).get("used", 0)

    def is_exhausted(self, name: str) -> bool:
        with self._lock:
            return bool(self._load().get(name, {}).get("exhausted", False))

    def add(self, name: str) -> None:
        with self._lock:
            data = self._load()
            self._entry(data, name)["used"] += 1
            self._save(data)

    def mark_exhausted(self, name: str) -> None:
        with self._lock:
            data = self._load()
            self._entry(data, name)["exhausted"] = True
            self._save(data)

    def mark_blocked(self, name: str) -> None:
        """Flow refused automated use for this account: it is left alone for the rest of the day."""
        with self._lock:
            data = self._load()
            entry = self._entry(data, name)
            entry["exhausted"] = entry["blocked"] = True
            self._save(data)

    def is_blocked(self, name: str) -> bool:
        with self._lock:
            return bool(self._load().get(name, {}).get("blocked", False))

    def reset(self, name: str) -> None:
        with self._lock:
            data = self._load()
            data.pop(name, None)
            self._save(data)
