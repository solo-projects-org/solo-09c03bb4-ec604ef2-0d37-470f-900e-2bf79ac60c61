"""Follow-along matching: where in the score is the student?

The input is a stream of *groups*: the sets of MIDI keys pressed at the same
instant.  The score is rendered into the same kind of groups (one per instant
at which at least one key goes down, playing legato from the beginning).

Semantics
---------

* The student may start at any score group: the first received group anchors
  every score group with the same key set.
* After that, received groups must equal consecutive score groups one for
  one.  Over the whole performance at most one score group may be missed.
* When no alignment survives, the group that killed the last one is the
  first mismatch.  Receiving continues so that a teacher can correct it.

Matching is a small dynamic program over *score* positions.  A state is the
last score group matched plus the number of groups skipped so far (0 or 1).
It is carried from group to group and stored in SQLite, so locating costs the
same no matter how long the performance or the score is, and the number of
states is bounded by the score's group count.
"""

from __future__ import annotations

import codecs
import json

# A group is a set of distinct MIDI keys, so at most 128 entries.
MAX_KEYS = 128
MAX_GROUP_BYTES = 64 * 1024
_MAX_NUMBER_CHARS = 8  # "-128" is 4; anything longer is not a MIDI key
_WS = frozenset(" \t\r\n")


class FollowError(Exception):
    """A problem with the follow-along stream (HTTP 422)."""

    def __init__(self, code: str, message: str, *, group=None, detail=None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.group = group
        self.detail = detail

    def as_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.group is not None:
            out["group"] = self.group
        if self.detail is not None:
            out["detail"] = self.detail
        return out


def keys_key(keys) -> str:
    """Canonical text for a key set: sorted, deduplicated, comma separated."""
    return ",".join(str(int(k)) for k in sorted(set(keys)))


def decode_correction(body: bytes):
    """Validate a teacher correction body.

    Accepted shapes: ``[...]``, ``{"keys": [...]}`` and
    ``{"keys": [...], "revision": n}``.  The optional revision makes the
    correction conditional: it is applied only if no other group has been
    appended or corrected since revision ``n``.

    Returns ``(keys, revision_or_None)``.
    """
    if not body:
        raise FollowError("bad_json", "a correction must carry a JSON body")
    try:
        value = json.loads(body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise FollowError(
            "invalid_encoding", "correction is not valid UTF-8", detail=str(exc)
        )
    except json.JSONDecodeError as exc:
        raise FollowError("bad_json", "correction is not valid JSON", detail=str(exc))
    revision = None
    if isinstance(value, dict):
        if "revision" in value:
            revision = value["revision"]
            if isinstance(revision, bool) or not isinstance(revision, int):
                raise FollowError("bad_json", '"revision" must be an integer')
        if "keys" not in value:
            raise FollowError("bad_json", 'a correction object must have "keys"')
        value = value["keys"]
    if not isinstance(value, list):
        raise FollowError("bad_json", "a correction must be an array of key numbers")
    keys = []
    seen = set()
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise FollowError("invalid_key", "key numbers must be integers")
        if not 0 <= item <= 127:
            raise FollowError("invalid_key", "key number %d is outside 0..127" % item)
        if item in seen:
            raise FollowError("invalid_group", "key number %d appears twice" % item)
        if len(keys) >= MAX_KEYS:
            raise FollowError(
                "invalid_group", "a group may contain at most %d keys" % MAX_KEYS
            )
        seen.add(item)
        keys.append(item)
    if not keys:
        raise FollowError("invalid_group", "a group must not be empty")
    return keys, revision


class GroupScanner:
    """Character-level state machine for ``[[60,64],[62],...]``.

    Each group is emitted the moment its closing ``]`` is consumed; only the
    group being parsed is held.  States:

    ``start``         before the outer ``[``
    ``item_or_end``   after the outer ``[`` or after an element: ``[`` or ``]``
    ``after_item``    after an element: ``,`` or ``]``
    ``value_start``   after a ``,``: an element is required
    ``item_first``    after an element's ``[``: a key or ``]``
    ``number``        inside a key number
    ``after_number``  after a key: ``,``, ``]`` or whitespace
    ``number_start``  after a ``,`` inside an element
    ``done``          the outer array is closed
    """

    def __init__(self, on_group) -> None:
        self.on_group = on_group
        self.state = "start"
        self.keys = []
        self.key_bytes = 0
        self.number = []
        self.groups = 0  # completed groups

    # -- errors --------------------------------------------------------
    def _fail(self, code: str, message: str, detail=None):
        raise FollowError(code, message, group=self.groups + 1, detail=detail)

    # -- feeding -------------------------------------------------------
    def feed(self, text: str) -> None:
        for ch in text:
            self._consume(ch)

    def _consume(self, ch: str) -> None:
        state = self.state
        if state == "start":
            if ch in _WS:
                return
            if ch == "[":
                self.state = "item_or_end"
                return
            self._fail("bad_json", "the follow body must be a JSON array")
        elif state == "item_or_end":
            if ch in _WS:
                return
            if ch == "]":
                self.state = "done"
                return
            if ch == "[":
                self._begin_group()
                return
            self._fail("bad_json", "expected a group array or the end of the array")
        elif state == "after_item":
            if ch in _WS:
                return
            if ch == ",":
                self.state = "value_start"
                return
            if ch == "]":
                self.state = "done"
                return
            self._fail("bad_json", "expected ',' or ']' between groups")
        elif state == "value_start":
            if ch in _WS:
                return
            if ch == "[":
                self._begin_group()
                return
            self._fail("bad_json", "expected a group array")
        elif state == "item_first":
            if ch in _WS:
                return
            if ch == "]":
                self._fail("invalid_group", "a group must not be empty")
            self._begin_number(ch)
        elif state == "number":
            if ch.isdigit():
                self.number.append(ch)
                if len(self.number) > _MAX_NUMBER_CHARS:
                    self._fail("invalid_key", "key number is too long")
                return
            self._finish_number()
            self.state = "after_number"
            self._consume(ch)
        elif state == "after_number":
            if ch in _WS:
                return
            if ch == ",":
                self.state = "number_start"
                return
            if ch == "]":
                self._close_group()
                return
            if ch in ".eE":
                self._fail("invalid_key", "key numbers must be integers")
            self._fail("bad_json", "expected ',' or ']' inside a group")
        elif state == "number_start":
            if ch in _WS:
                return
            self._begin_number(ch)
        elif state == "done":
            if ch in _WS:
                return
            self._fail("bad_json", "unexpected data after the JSON array")
        else:  # pragma: no cover - states are exhaustive
            self._fail("bad_json", "invalid follow data")

    # -- helpers -------------------------------------------------------
    def _begin_group(self) -> None:
        self.keys = []
        self.key_bytes = 0
        self.state = "item_first"

    def _begin_number(self, ch: str) -> None:
        if ch == "-" or ch.isdigit():
            self.number = [ch]
            self.state = "number"
            return
        if ch in ".eE":
            self._fail("invalid_key", "key numbers must be integers")
        self._fail("invalid_group", "a group may contain only key numbers")

    def _finish_number(self) -> None:
        text = "".join(self.number)
        self.number = []
        try:
            value = int(text)
        except ValueError:
            self._fail("invalid_key", "key number %r is not an integer" % text)
            return
        if not 0 <= value <= 127:
            self._fail("invalid_key", "key number %d is outside 0..127" % value)
        if value in self.keys:
            self._fail(
                "invalid_group", "key number %d appears twice in one group" % value
            )
        if len(self.keys) >= MAX_KEYS:
            self._fail("invalid_group", "a group may contain at most %d keys" % MAX_KEYS)
        self.keys.append(value)
        self.key_bytes += len(text) + 1
        if self.key_bytes > MAX_GROUP_BYTES:
            self._fail(
                "group_too_large",
                "a single group exceeds the %d byte limit" % MAX_GROUP_BYTES,
            )

    def _close_group(self) -> None:
        if not self.keys:
            self._fail("invalid_group", "a group must not be empty")
        keys = self.keys
        self.keys = []
        self.state = "after_item"
        self.groups += 1
        self.on_group(keys)


class FollowParser:
    """UTF-8 decoding plus the group scanner (any chunking, byte by byte)."""

    def __init__(self, on_group) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._scanner = GroupScanner(on_group)
        self.complete = False

    @property
    def groups(self) -> int:
        return self._scanner.groups

    def feed(self, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("feed() expects bytes")
        raw = bytes(data)
        if not raw:
            return
        try:
            text = self._decoder.decode(raw, final=False)
        except UnicodeDecodeError as exc:
            raise FollowError(
                "invalid_encoding",
                "follow input is not valid UTF-8",
                group=self._scanner.groups + 1,
                detail=str(exc),
            )
        self._scanner.feed(text)
        if self._scanner.state == "done":
            self.complete = True

    def finish(self) -> None:
        try:
            tail = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise FollowError(
                "invalid_encoding",
                "follow input ends inside a multi-byte character",
                group=self._scanner.groups + 1,
                detail=str(exc),
            )
        if tail:
            self._scanner.feed(tail)
        if self._scanner.state != "done":
            raise FollowError(
                "truncated",
                "the JSON array ended before it was complete",
                group=self._scanner.groups + 1,
            )
        self.complete = True


class Follower:
    """Per-score follow-along state, backed by the score's SQLite store.

    Not thread-safe on its own; the score session serialises calls with its
    lock.
    """

    def __init__(self, store) -> None:
        self.store = store
        self.received = 0
        self.version = 0  # bumped on every change, for optimistic corrections
        self.error = None  # sticky FollowError (from the stream layer)
        self.complete = False
        self.first_mismatch = None

    # -- receiving -----------------------------------------------------
    def _store_group(self, index: int, keys: str, first: bool) -> None:
        if first:
            # A new performance: the first group anchors every possible start.
            self.store.follow_dp_reset()
            self.store.seed_follow_dp(keys)
            self.first_mismatch = None
        else:
            self.store.follow_dp_advance(keys)
        self.store.append_follow_group(index, keys)
        self.received = index
        if self.first_mismatch is None and self.store.follow_dp_empty():
            self.first_mismatch = index

    def add_group(self, keys: str) -> dict:
        self._store_group(self.received + 1, keys, self.received == 0)
        self.version += 1
        return self.locate()

    # -- correction ----------------------------------------------------
    def replace_group(self, index: int, keys: str, expected_revision: int) -> bool:
        """Overwrite group ``index`` and re-align every stored group.

        Returns ``False`` when the group has not been received or when the
        follow-along state is no longer at ``expected_revision`` (the stream
        moved on, or another correction landed first).
        """
        if not 1 <= index <= self.received:
            return False
        if expected_revision != self.version:
            return False
        current = self.store.get_follow_group(index)
        if current is None:
            return False
        if current == keys:
            return True
        revision = self.store.correct_follow_group(
            index, keys, self.store.follow_revision()
        )
        if revision is None:  # pragma: no cover - guarded by the lock
            return False
        self._recompute()
        self.version = expected_revision + 1
        return True

    def _recompute(self) -> None:
        self.store.follow_dp_reset()
        self.first_mismatch = None
        first = True
        for index, keys in enumerate(self.store.follow_keys(), 1):
            if first:
                self.store.seed_follow_dp(keys)
                first = False
            else:
                self.store.follow_dp_advance(keys)
            if self.store.follow_dp_empty():
                self.first_mismatch = index
                break

    # -- views ---------------------------------------------------------
    def locate(self) -> dict:
        if self.received == 0:
            return {
                "state": "empty",
                "groups_received": 0,
                "awaiting_group": 1,
            }
        out = {"groups_received": self.received}
        if self.store.follow_dp_empty():
            out.update(
                {
                    "state": "mismatch",
                    "candidates": 0,
                    "first_mismatch_group": self.first_mismatch or self.received,
                }
            )
            return out
        out["candidates"] = self.store.follow_dp_count()
        landing = self.store.follow_dp_landing()
        if landing is None:
            out["state"] = "ambiguous"
            return out
        measure, time = self.store.score_group_landing(landing)
        out.update(
            {
                "state": "matched",
                "measure": measure,
                "time": time,
                "score_group": landing,
            }
        )
        return out

    def status(self) -> dict:
        out = self.locate()
        out["next_group"] = self.received + 1
        out["complete"] = self.complete
        out["revision"] = self.version
        if self.error is not None:
            out["error"] = self.error.as_dict()
            out["stopped"] = True
        return out
