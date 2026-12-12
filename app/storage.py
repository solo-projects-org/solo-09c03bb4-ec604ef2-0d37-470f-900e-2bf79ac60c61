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

-- Follow-along data.  Everything an unbounded-length stream would otherwise
-- have to keep in Python memory lives here instead: the score's key-down
-- groups, the received groups, and the (bounded-size) alignment frontier.
CREATE TABLE score_groups (
    gid INTEGER PRIMARY KEY,
    measure INTEGER NOT NULL,
    time INTEGER NOT NULL,
    keys TEXT NOT NULL
);
CREATE INDEX score_groups_keys ON score_groups(keys, gid);
CREATE TABLE follow_groups (
    grp INTEGER PRIMARY KEY,
    keys TEXT NOT NULL
);
-- Alignment frontier: for each reachable score position, the fewest groups
-- skipped so far.  Kept in SQLite so Python memory stays bounded however
-- long the score or the received stream is.
CREATE TABLE follow_dp (
    pos INTEGER PRIMARY KEY,
    skipped INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE follow_dp_next (
    pos INTEGER PRIMARY KEY,
    skipped INTEGER NOT NULL
) WITHOUT ROWID;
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

    # -- follow-along ---------------------------------------------------
    # Score key-down groups: one row per instant with a non-empty key set.
    # Written as measures close, so following never has to re-render the
    # score, and looked up by the canonical key set (indexed).
    def add_score_group(self, gid: int, measure: int, time: int, keys: str) -> None:
        with self._lock:
            self._execute(
                "INSERT INTO score_groups(gid, measure, time, keys) VALUES (?,?,?,?)",
                (gid, measure, time, keys),
            )

    def score_group_count(self) -> int:
        with self._lock:
            row = self._execute(
                "SELECT COALESCE(MAX(gid), 0) FROM score_groups"
            ).fetchone()
        return int(row[0])

    def score_group_keys(self, gid: int) -> Optional[str]:
        with self._lock:
            row = self._execute(
                "SELECT keys FROM score_groups WHERE gid=?", (gid,)
            ).fetchone()
        return row[0] if row else None

    def score_group_landing(self, gid: int) -> Optional[tuple]:
        """``(measure, time)`` of the 1-based score group ``gid``."""
        with self._lock:
            row = self._execute(
                "SELECT measure, time FROM score_groups WHERE gid=?", (gid,)
            ).fetchone()
        return (int(row[0]), int(row[1])) if row else None

    # -- received groups ----------------------------------------------
    # ``grp`` is the 1-based group number, so the primary key both stores and
    # numbers them and a correction is an UPDATE in place.
    def follow_count(self) -> int:
        with self._lock:
            row = self._execute(
                "SELECT COALESCE(MAX(grp), 0) FROM follow_groups"
            ).fetchone()
        return int(row[0])

    def follow_revision(self) -> int:
        return int(self.get_meta("follow_revision") or 0)

    def _put_follow_group(self, index: int, keys: str, expected_revision):
        """Store group ``index``.

        Returns the new revision, or ``None`` when ``expected_revision`` is
        stale (a concurrent append or correction got there first).  Check and
        write happen under the store lock, so an append and a correction can
        never interleave halfway through.

        A new group must be exactly ``MAX(grp) + 1``; a gap means the group is
        still being transmitted.  Existing groups may be overwritten, which is
        how a correction lands.
        """
        with self._lock:
            revision = self.follow_revision()
            if expected_revision is not None and revision != expected_revision:
                return None
            current = self.follow_count()
            if index > current + 1:
                raise ValueError(
                    "group %d cannot be stored before group %d"
                    % (index, current + 1)
                )
            if index == current + 1:
                self._execute(
                    "INSERT INTO follow_groups(grp, keys) VALUES (?,?)",
                    (index, keys),
                )
            else:
                row = self._execute(
                    "SELECT keys FROM follow_groups WHERE grp=?", (index,)
                ).fetchone()
                if row is not None and row[0] == keys:
                    return revision
                self._execute(
                    "UPDATE follow_groups SET keys=? WHERE grp=?",
                    (keys, index),
                )
            revision += 1
            self.set_meta("follow_revision", str(revision))
            return revision

    def append_follow_group(self, index: int, keys: str) -> int:
        result = self._put_follow_group(index, keys, None)
        if result is None:  # pragma: no cover - no expected revision
            raise AssertionError("append cannot conflict")
        return result

    def correct_follow_group(
        self, index: int, keys: str, expected_revision: int
    ) -> Optional[int]:
        return self._put_follow_group(index, keys, expected_revision)

    def get_follow_group(self, index: int) -> Optional[str]:
        with self._lock:
            row = self._execute(
                "SELECT keys FROM follow_groups WHERE grp=?", (index,)
            ).fetchone()
        return row[0] if row else None

    def follow_keys(self):
        """Yield each received group's key set, in order, without buffering."""
        with self._lock:
            cursor = self._execute("SELECT keys FROM follow_groups ORDER BY grp")
            while True:
                rows = cursor.fetchmany(256)
                if not rows:
                    return
                for row in rows:
                    yield row[0]

    # -- alignment frontier -------------------------------------------
    def follow_dp_reset(self) -> None:
        with self._lock:
            self._execute("DELETE FROM follow_dp")
            self._execute("DELETE FROM follow_dp_next")
            self._execute("INSERT INTO follow_dp(pos, skipped) VALUES (0, 0)")

    def seed_follow_dp(self, keys: str) -> None:
        """Anchor a performance that starts at a group matching ``keys``."""
        with self._lock:
            self._execute("DELETE FROM follow_dp")
            self._execute(
                "INSERT INTO follow_dp(pos, skipped)"
                " SELECT gid, 0 FROM score_groups WHERE keys=?",
                (keys,),
            )

    def follow_dp_advance(self, keys: str) -> None:
        """Extend every alignment by one received group ``keys``.

        An alignment continues to the very next score group, or - once in the
        whole performance - to the one after it.  The union of both is
        expressed in SQL, so the work stays inside SQLite.
        """
        with self._lock:
            self._execute("DELETE FROM follow_dp_next")
            # Direct continuation: pos + 1 matches.
            self._execute(
                "INSERT INTO follow_dp_next(pos, skipped)"
                " SELECT d.pos + 1, d.skipped FROM follow_dp d"
                " JOIN score_groups g ON g.gid = d.pos + 1"
                " WHERE g.keys = ?"
                " ON CONFLICT(pos) DO UPDATE"
                " SET skipped=MIN(skipped, excluded.skipped)",
                (keys,),
            )
            # One skipped group: pos + 2 matches and nothing skipped yet.
            self._execute(
                "INSERT INTO follow_dp_next(pos, skipped)"
                " SELECT d.pos + 2, 1 FROM follow_dp d"
                " JOIN score_groups g ON g.gid = d.pos + 2"
                " WHERE g.keys = ? AND d.skipped = 0"
                " ON CONFLICT(pos) DO UPDATE"
                " SET skipped=MIN(skipped, excluded.skipped)",
                (keys,),
            )
            self._execute("DELETE FROM follow_dp")
            self._execute(
                "INSERT INTO follow_dp(pos, skipped)"
                " SELECT pos, skipped FROM follow_dp_next"
            )
            self._execute("DELETE FROM follow_dp_next")

    def follow_dp_empty(self) -> bool:
        with self._lock:
            row = self._execute("SELECT 1 FROM follow_dp LIMIT 1").fetchone()
        return row is None

    def follow_dp_count(self) -> int:
        with self._lock:
            row = self._execute("SELECT COUNT(*) FROM follow_dp").fetchone()
        return int(row[0])

    def follow_dp_landing(self) -> Optional[int]:
        with self._lock:
            row = self._execute("SELECT pos FROM follow_dp LIMIT 2").fetchall()
        if len(row) != 1:
            return None
        return int(row[0][0])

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
