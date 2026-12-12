"""SQLite-backed score storage.

Each upload gets its own database file.  Measures are written and read one
at a time; SQLite's page cache is capped, so resident memory does not grow
with the number of measures.  Only the current measure exists in Python
memory during parsing.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from typing import List, Optional

from .musicxml import Measure

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE measures (
    ordinal INTEGER PRIMARY KEY,
    number TEXT NOT NULL,
    duration INTEGER NOT NULL,
    divisions INTEGER NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE declared (count INTEGER NOT NULL);
"""


class StoredMeasure:
    __slots__ = ("index", "ordinal", "number", "duration", "divisions", "notes")

    def __init__(
        self,
        ordinal: int,
        number: str,
        duration: int,
        divisions: int,
        notes: List[dict],
    ) -> None:
        self.ordinal = ordinal  # 1-based position in the score
        self.index = ordinal - 1  # 0-based, used for adjacency
        self.number = number
        self.duration = duration
        self.divisions = divisions
        self.notes = notes


class ScoreStore:
    """One score's persistent measure store."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        # ~2 MiB page cache: bounded regardless of score length.
        self._conn.execute("PRAGMA cache_size=-2000")
        self._conn.execute("PRAGMA temp_store=FILE")
        self._conn.executescript(_SCHEMA)

    def _execute(self, sql: str, params=()) -> sqlite3.Cursor:
        # Every statement is retried once after a durable write failure, so a
        # full disk does not poison the connection for the rest of the score.
        for attempt in range(2):
            try:
                return self._conn.execute(sql, params)
            except sqlite3.OperationalError:
                if attempt == 1:
                    raise
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
        raise AssertionError("unreachable")

    # -- writes --------------------------------------------------------
    def add_measure(self, measure: Measure) -> StoredMeasure:
        notes = measure.events
        with self._lock:
            self._execute(
                "INSERT INTO measures(ordinal, number, duration, divisions, notes)"
                " VALUES (?,?,?,?,?)",
                (
                    measure.index + 1,
                    measure.number,
                    measure.duration,
                    measure.divisions,
                    json.dumps(notes, separators=(",", ":")),
                ),
            )
        return StoredMeasure(
            measure.index + 1,
            measure.number,
            measure.duration,
            measure.divisions,
            notes,
        )

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._execute(
                "INSERT INTO meta(key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()
        return row[0] if row else None

    # -- reads ---------------------------------------------------------
    def count(self) -> int:
        with self._lock:
            row = self._execute("SELECT COUNT(*) FROM measures").fetchone()
        return int(row[0])

    def get(self, ordinal: int) -> Optional[StoredMeasure]:
        if ordinal < 1:
            return None
        with self._lock:
            row = self._execute(
                "SELECT ordinal, number, duration, divisions, notes"
                " FROM measures WHERE ordinal=?",
                (ordinal,),
            ).fetchone()
        if row is None:
            return None
        return StoredMeasure(
            int(row[0]), row[1], int(row[2]), int(row[3]), json.loads(row[4])
        )

    def summaries(self, start: int = 1, limit: int = 100) -> List[dict]:
        """A page of lightweight measure summaries (no note payloads)."""
        start = max(1, int(start))
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._execute(
                "SELECT ordinal, number, duration, divisions FROM measures"
                " WHERE ordinal >= ? ORDER BY ordinal LIMIT ?",
                (start, limit),
            ).fetchall()
        return [
            {
                "measure": int(r[0]),
                "number": r[1],
                "duration": int(r[2]),
                "divisions": int(r[3]),
            }
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def delete_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.path + suffix)
            except FileNotFoundError:
                pass


class StoreRegistry:
    """Creates and removes per-score databases."""

    def __init__(self, root: Optional[str] = None) -> None:
        self.root = root or tempfile.mkdtemp(prefix="audition-")
        os.makedirs(self.root, exist_ok=True)

    def create(self, score_id: str) -> ScoreStore:
        safe = "".join(c for c in score_id if c.isalnum() or c in "-_")
        if safe != score_id:
            raise ValueError("invalid score id")
        return ScoreStore(os.path.join(self.root, safe + ".sqlite3"))

    def remove(self, score_id: str, store: Optional[ScoreStore]) -> None:
        if store is not None:
            # The connection must be closed before the file can go away on
            # every platform; a failure here must not break the request.
            try:
                store.close()
            except sqlite3.Error:
                pass
            store.delete_files()
