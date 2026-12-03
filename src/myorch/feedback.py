"""Problem reports: what people saw go wrong in a run, sent from the console's feedback panel, reviewed
by an admin on the admin page (Issues). Kept in myorch-data/feedback.db.

A report names the run (and step) it is about and says what went wrong in the reporter's words. The
console adds what the run looked like at that moment (its status, the step's status and error), so the
review still shows it after the run moved on."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

STATUSES = ("open", "reviewed", "resolved")
TEXT_MAX = 5000
NOTE_MAX = 2000


class FeedbackError(ValueError):
    pass


class FeedbackStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS issues (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
                    by TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '', step TEXT NOT NULL DEFAULT '',
                    page TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, context TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'open', note TEXT NOT NULL DEFAULT '',
                    reviewed_by TEXT NOT NULL DEFAULT '', reviewed_at REAL);
            """)

    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def add(self, by: str, text: str, run_id: str = "", step: str = "", page: str = "",
            context: dict[str, Any] | None = None, now: float | None = None) -> dict[str, Any]:
        text = (text or "").strip()
        if not text:
            raise FeedbackError("Say what went wrong.")
        if len(text) > TEXT_MAX:
            raise FeedbackError(f"At most {TEXT_MAX} characters.")
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO issues (at, by, run_id, step, page, text, context) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now or time.time(), by, run_id, step, page[:200], text, json.dumps(context or {}, ensure_ascii=False)))
            iid = cur.lastrowid
        return self.get(int(iid))  # type: ignore[return-value]

    def get(self, iid: int) -> dict[str, Any] | None:
        rows = self._q(f"SELECT {_COLS} FROM issues WHERE id = ?", (iid,))
        return _row(rows[0]) if rows else None

    def list(self, status: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Newest first; `status`: only those (None: all)."""
        if status:
            rows = self._q(f"SELECT {_COLS} FROM issues WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit))
        else:
            rows = self._q(f"SELECT {_COLS} FROM issues ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        out = dict.fromkeys(STATUSES, 0)
        out.update({s: n for s, n in self._q("SELECT status, COUNT(*) FROM issues GROUP BY status")})
        return out

    def review(self, iid: int, by: str, status: str, note: str | None = None, now: float | None = None) -> dict[str, Any]:
        if status not in STATUSES:
            raise FeedbackError(f"Status is one of {', '.join(STATUSES)}.")
        if self.get(iid) is None:
            raise FeedbackError(f"No issue {iid}.")
        if note is not None and len(note) > NOTE_MAX:
            raise FeedbackError(f"A note has at most {NOTE_MAX} characters.")
        reviewed = (by, now or time.time()) if status != "open" else ("", None)
        if note is None:
            self._q("UPDATE issues SET status = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?", (status, *reviewed, iid))
        else:
            self._q("UPDATE issues SET status = ?, reviewed_by = ?, reviewed_at = ?, note = ? WHERE id = ?",
                    (status, *reviewed, note.strip(), iid))
        return self.get(iid)  # type: ignore[return-value]


_COLS = "id, at, by, run_id, step, page, text, context, status, note, reviewed_by, reviewed_at"


def _row(r: tuple) -> dict[str, Any]:
    d = dict(zip(_COLS.split(", "), r))
    try:
        d["context"] = json.loads(d["context"] or "{}")
    except ValueError:
        d["context"] = {}
    return d
