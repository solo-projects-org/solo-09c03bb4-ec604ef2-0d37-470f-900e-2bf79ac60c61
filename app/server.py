"""Audition HTTP service.

Endpoints (all JSON unless noted):

    POST   /v1/scores                       start an upload, returns {score_id}
    PUT    /v1/scores/{id}/stream[?final=1] append raw bytes (any chunking)
    POST   /v1/scores/{id}/finish           mark the stream complete
    GET    /v1/scores/{id}/status           upload/parse status + counts
    GET    /v1/scores/{id}/measures         closed measures (thin list)
    GET    /v1/scores/{id}/measures/{n}     one closed measure + events
    POST   /v1/scores/{id}/transport/play   {measure: n, mode: play|next|replay|seek}
    POST   /v1/scores/{id}/transport/stop   release everything held
    GET    /v1/scores/{id}/transport        position + held keys
    PUT    /v1/scores/{id}/follow           append follow-along JSON bytes
    POST   /v1/scores/{id}/follow/finish    close the follow-along array
    GET    /v1/scores/{id}/follow           groups received + score location
    PUT    /v1/scores/{id}/follow/groups/{n}  correct a received group
    DELETE /v1/scores/{id}                  forget the score

Measure numbers are 1-based positions in the score (11 for the eighth
measure after three empty bars, etc. -- here simply the 11th ``<measure>``).
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

from .errors import MusicXMLError, RequestError
from .follow import FollowError, FollowParser, Follower, decode_correction, keys_key
from .musicxml import MusicXMLStreamParser
from .player import Transport, fresh_measure_events, legato_groups
from .storage import ScoreStore, StoreRegistry

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_MAX_BODY = 64 * 1024 * 1024
_MAX_FOLLOW_BODY = 16 * 1024 * 1024
_STREAM_CHUNK = 64 * 1024


class ScoreSession:
    """One in-flight upload and the measures closed so far."""

    def __init__(self, score_id: str, store: ScoreStore) -> None:
        self.id = score_id
        self.store = store
        self.lock = threading.RLock()
        self.transport = Transport()
        self.parser = MusicXMLStreamParser(
            self._on_measure, self._on_declared
        )
        self.follower = Follower(store)
        self.follow_parser = FollowParser(self._on_follow_group)
        self.error: Optional[MusicXMLError] = None
        self.finished = False
        self.declared: Optional[int] = None
        self.bytes_received = 0
        self._ordinal = 0
        self._group_id = 0
        self._follow_held = None

    # -- parser callbacks ---------------------------------------------
    def _on_measure(self, measure) -> None:
        stored = self.store.add_measure(measure)
        self._ordinal = stored.ordinal
        self._index_measure_groups(stored)

    def _index_measure_groups(self, measure) -> None:
        """Record the measure's key-down groups for follow-along matching.

        Groups are rendered legato from the beginning of the score, so a tie
        carried over the barline yields no key-down at time 0.  Only the
        previous measure's held set is needed, never a whole-score buffer.
        """
        groups, self._follow_held = legato_groups(measure, self._follow_held)
        for time, keys in groups:
            self._group_id += 1
            self.store.add_score_group(
                self._group_id, measure.ordinal, time, keys_key(keys)
            )

    def _on_declared(self, count: int) -> None:
        self.declared = count

    # -- follow-along ---------------------------------------------------
    def _on_follow_group(self, keys) -> None:
        # Called while the follow parser runs, inside feed_follow's lock.
        self.follower.add_group(keys_key(keys))

    def feed_follow(self, data: bytes) -> None:
        with self.lock:
            if not self.finished:
                raise RequestError(
                    409,
                    "score_not_ready",
                    "the score must be fully uploaded before it can be followed",
                )
            if self.follower.error is not None:
                raise self.follower.error
            if self.follower.complete:
                raise RequestError(
                    409, "follow_finished", "the follow-along array is already complete"
                )
            try:
                self.follow_parser.feed(data)
            except FollowError as exc:
                self.follower.error = exc
                raise

    def finish_follow(self) -> None:
        with self.lock:
            if not self.finished:
                raise RequestError(
                    409,
                    "score_not_ready",
                    "the score must be fully uploaded before it can be followed",
                )
            if self.follower.error is not None:
                raise self.follower.error
            if self.follower.complete:
                return
            try:
                self.follow_parser.finish()
            except FollowError as exc:
                self.follower.error = exc
                raise
            self.follower.complete = True

    def follow_status(self) -> dict:
        with self.lock:
            payload = {"score_id": self.id}
            payload.update(self.follower.status())
            payload["score_group_count"] = self.store.score_group_count()
            payload["score_complete"] = self.finished and self.error is None
            payload["measures_ready"] = self.store.count()
            return payload

    def correct_follow_group(self, ordinal: int, body: bytes) -> dict:
        """Teacher correction of one received group (numbering from 1).

        If the body carries ``revision``, the update is conditional: when the
        stream has moved on (a group appended, another correction made) the
        request answers 409 and the teacher can retry, so a correction never
        silently overwrites a fresher one.
        """
        with self.lock:
            if not self.finished:
                raise RequestError(
                    409,
                    "score_not_ready",
                    "the score must be fully uploaded before it can be followed",
                )
            keys, expected = decode_correction(body)
            if ordinal < 1 or ordinal > self.follower.received:
                raise RequestError(
                    404,
                    "group_not_found",
                    "group %d has not been received yet" % ordinal,
                )
            if not self.follower.replace_group(
                ordinal, keys_key(keys), self.follower.version if expected is None else expected
            ):
                raise RequestError(
                    409,
                    "conflict",
                    "the follow-along stream changed; fetch it again and retry",
                )
            return self.follow_status()

    # -- upload --------------------------------------------------------
    def feed(self, data: bytes) -> None:
        with self.lock:
            if self.error is not None:
                raise self.error
            if self.finished:
                raise RequestError(
                    409, "stream_finished", "the stream has already been finished"
                )
            self.bytes_received += len(data)
            try:
                self.parser.feed(data)
            except MusicXMLError as exc:
                self.error = exc
                raise

    def finish(self) -> None:
        with self.lock:
            if self.error is not None:
                # A previous fatal error already ended the stream; keep
                # reporting it so the client learns why.
                raise self.error
            if self.finished:
                return
            try:
                self.parser.finish()
            except MusicXMLError as exc:
                self.error = exc
                raise
            finally:
                self.finished = True

    # -- views ---------------------------------------------------------
    def count(self) -> int:
        return self.store.count()

    def status(self) -> dict:
        with self.lock:
            return {
                "score_id": self.id,
                "state": self._state(),
                "measures_ready": self.store.count(),
                "declared_measures": self.declared,
                "bytes_received": self.bytes_received,
                "error": self.error.as_dict() if self.error else None,
            }

    def _state(self) -> str:
        if self.error is not None:
            return "error"
        if self.finished:
            return "complete"
        return "receiving"

    def measure_list(self, start: int = 1, limit: int = 100) -> dict:
        with self.lock:
            count = self.store.count()
            start = max(1, min(start, count + 1))
            measures = self.store.summaries(start, limit)
            next_start = None
            if measures and measures[-1]["measure"] < count:
                next_start = measures[-1]["measure"] + 1
            return {
                "score_id": self.id,
                "state": self._state(),
                "measures_ready": count,
                "start": start,
                "next": next_start,
                "measures": measures,
                "error": self.error.as_dict() if self.error else None,
            }

    def measure_detail(self, ordinal: int) -> Optional[dict]:
        with self.lock:
            m = self.store.get(ordinal)
            if m is None:
                return None
            return {
                "score_id": self.id,
                "measure": m.ordinal,
                "number": m.number,
                "duration": m.duration,
                "divisions": m.divisions,
                "events": fresh_measure_events(m),
            }

    # -- transport -----------------------------------------------------
    def play(self, ordinal: int, mode: str) -> dict:
        with self.lock:
            if mode == "stop":
                return {"events": self.transport.stop(), "state": self.transport.state()}
            m = self.store.get(ordinal)
            if m is None:
                raise RequestError(
                    409,
                    "measure_not_ready",
                    "measure %d has not been received yet" % ordinal,
                )
            events = self.transport.play(m, mode)
            return {"events": events, "state": self.transport.state()}


class _Registry:
    def __init__(self) -> None:
        self._sessions: Dict[str, ScoreSession] = {}
        self._lock = threading.RLock()
        self.stores = StoreRegistry()

    def create(self) -> ScoreSession:
        score_id = uuid.uuid4().hex
        store = self.stores.create(score_id)
        session = ScoreSession(score_id, store)
        with self._lock:
            self._sessions[score_id] = session
        return session

    def get(self, score_id: str) -> ScoreSession:
        if not _ID_RE.match(score_id or ""):
            raise RequestError(404, "not_found", "unknown score")
        with self._lock:
            session = self._sessions.get(score_id)
        if session is None:
            raise RequestError(404, "not_found", "unknown score")
        return session

    def delete(self, score_id: str) -> None:
        if not _ID_RE.match(score_id or ""):
            raise RequestError(404, "not_found", "unknown score")
        with self._lock:
            session = self._sessions.pop(score_id, None)
        if session is None:
            raise RequestError(404, "not_found", "unknown score")
        self.stores.remove(score_id, session.store)


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AuditionService/1.0"
    registry: _Registry

    # -- plumbing ------------------------------------------------------
    def log_message(self, fmt, *args):  # keep the test output quiet
        pass

    def _send(self, status: int, payload: dict, *, close: bool = False) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if close:
            # An error may have been detected before the request body was
            # fully read; closing keeps the next request from being parsed
            # out of leftover bytes.
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, code: str, message: str, **extra) -> None:
        payload = {"error": {"code": code, "message": message}}
        payload["error"].update(extra)
        self._send(status, payload, close=status >= 400)

    def _read_body(self, limit: int = _MAX_BODY) -> bytes:
        length = self.headers.get("Content-Length")
        if length is None:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                return self._read_chunked(limit)
            return b""
        try:
            size = int(length)
        except ValueError:
            raise RequestError(400, "bad_length", "invalid Content-Length")
        if size < 0 or size > limit:
            raise RequestError(413, "body_too_large", "request body is too large")
        data = self.rfile.read(size)
        if len(data) != size:
            raise RequestError(400, "short_body", "request body was truncated")
        return data

    def _body_chunks(self, size: int = _STREAM_CHUNK):
        """Yield the request body in bounded pieces.

        Neither a ``Content-Length`` body nor a chunked body is ever held in
        full: each piece is handed to the parser as soon as it is read.
        """
        length = self.headers.get("Content-Length")
        te = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in te:
            yield from self._chunked_chunks()
            return
        if length is None:
            return
        try:
            remaining = int(length)
        except ValueError:
            raise RequestError(400, "bad_length", "invalid Content-Length")
        if remaining < 0:
            raise RequestError(400, "bad_length", "invalid Content-Length")
        while remaining > 0:
            piece = self.rfile.read(min(size, remaining))
            if not piece:
                raise RequestError(400, "short_body", "request body was truncated")
            remaining -= len(piece)
            yield piece

    def _chunked_chunks(self, limit: int = _MAX_BODY):
        total = 0
        while True:
            line = self.rfile.readline(1024)
            if not line:
                raise RequestError(400, "bad_chunk", "truncated chunked body")
            try:
                size = int(line.strip().split(b";")[0], 16)
            except ValueError:
                raise RequestError(400, "bad_chunk", "invalid chunked encoding")
            if size == 0:
                while True:
                    trailer = self.rfile.readline(1024)
                    if trailer in (b"\r\n", b"\n", b""):
                        return
            total += size
            if total > limit:
                raise RequestError(413, "body_too_large", "request body is too large")
            remaining = size
            while remaining > 0:
                piece = self.rfile.read(min(_STREAM_CHUNK, remaining))
                if not piece:
                    raise RequestError(400, "bad_chunk", "truncated chunked body")
                remaining -= len(piece)
                yield piece
            self.rfile.read(2)  # trailing CRLF

    @staticmethod
    def _json(body: bytes) -> dict:
        if not body:
            return {}
        try:
            value = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RequestError(400, "bad_json", "request body is not valid JSON")
        if not isinstance(value, dict):
            raise RequestError(400, "bad_json", "request body must be a JSON object")
        return value

    # -- routing -------------------------------------------------------
    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_GET(self):
        self._dispatch("GET")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        query = parse_qs(parsed.query)
        try:
            self._route(method, parts, query)
        except (RequestError, MusicXMLError):
            raise
        except Exception as exc:  # pragma: no cover - last-resort guard
            self._error(500, "internal_error", str(exc))

    def _route(self, method: str, parts, query) -> None:
        try:
            self._route_inner(method, parts, query)
        except RequestError as exc:
            self._error(exc.status, exc.code, exc.message)
        except FollowError as exc:
            score_id = parts[2] if len(parts) > 2 else None
            location = None
            if score_id:
                try:
                    location = self.registry.get(score_id).follow_status()
                except RequestError:
                    pass
            self._send(
                422,
                {
                    "error": exc.as_dict(),
                    "score_id": score_id,
                    "follow": location,
                },
                close=True,
            )
        except MusicXMLError as exc:
            score_id = parts[2] if len(parts) > 2 else None
            measures_ready = 0
            if score_id:
                try:
                    measures_ready = self.registry.get(score_id).store.count()
                except RequestError:
                    pass
            self._send(
                422,
                {
                    "error": exc.as_dict(),
                    "score_id": score_id,
                    "measures_ready": measures_ready,
                    "playable": measures_ready > 0,
                    "state": "error",
                },
                close=True,
            )

    def _finish_follow(self, session: "ScoreSession") -> None:
        """Close the follow array.  A failure still reports the last location."""
        try:
            session.finish_follow()
        except FollowError as exc:
            payload = session.follow_status()
            payload["error"] = exc.as_dict()
            payload["stopped"] = True
            self._send(422, payload, close=True)
            return
        self._send(200, session.follow_status())

    def _route_inner(self, method: str, parts, query) -> None:
        # /v1/scores
        if parts[:2] != ["v1", "scores"]:
            if method == "GET" and parts == ["healthz"]:
                self._send(200, {"ok": True})
                return
            raise RequestError(404, "not_found", "unknown endpoint")
        if len(parts) == 2:
            if method != "POST":
                raise RequestError(405, "method_not_allowed", "use POST here")
            session = self.registry.create()
            self._send(
                201,
                {
                    "score_id": session.id,
                    "stream_url": "/v1/scores/%s/stream" % session.id,
                    "finish_url": "/v1/scores/%s/finish" % session.id,
                    "follow_url": "/v1/scores/%s/follow" % session.id,
                },
            )
            return

        score_id = parts[2]
        session = self.registry.get(score_id)
        rest = parts[3:]

        # /stream  - body is consumed incrementally, never buffered whole
        if rest == ["stream"] and method in ("PUT", "POST"):
            final = query.get("final", ["0"])[0] in ("1", "true", "yes")
            received = 0
            # MusicXMLError from feed/finish propagates to _route, which
            # renders the 422 with the measures that did survive.
            for piece in self._body_chunks():
                received += len(piece)
                session.feed(piece)
            if final:
                session.finish()
            self._send(
                200,
                {
                    "score_id": score_id,
                    "state": session._state(),
                    "received": received,
                    "bytes_received": session.bytes_received,
                    "measures_ready": session.store.count(),
                },
            )
            return

        if rest == ["finish"] and method == "POST":
            session.finish()
            self._send(
                200,
                {
                    "score_id": score_id,
                    "state": session._state(),
                    "measures_ready": session.store.count(),
                },
            )
            return

        if rest == ["status"] and method == "GET":
            self._send(200, session.status())
            return

        if rest == ["measures"] and method == "GET":
            start = _query_int(query, "start", 1)
            limit = _query_int(query, "limit", 100)
            if start < 1:
                raise RequestError(400, "bad_measure", "measures are numbered from 1")
            if limit < 1:
                raise RequestError(400, "bad_limit", "limit must be positive")
            self._send(200, session.measure_list(start, min(limit, 1000)))
            return

        if len(rest) == 2 and rest[0] == "measures" and method == "GET":
            try:
                ordinal = int(rest[1])
            except ValueError:
                raise RequestError(400, "bad_measure", "measure must be an integer")
            if ordinal < 1:
                raise RequestError(400, "bad_measure", "measures are numbered from 1")
            detail = session.measure_detail(ordinal)
            if detail is None:
                raise RequestError(
                    404,
                    "measure_not_ready",
                    "measure %d has not been received yet" % ordinal,
                )
            self._send(200, detail)
            return

        if rest == ["transport"] and method == "GET":
            self._send(
                200,
                {
                    "score_id": score_id,
                    "state": session._state(),
                    **session.transport.state(),
                },
            )
            return

        if rest == ["transport", "play"] and method == "POST":
            payload = self._json(self._read_body(limit=64 * 1024))
            try:
                ordinal = int(payload.get("measure"))
            except (TypeError, ValueError):
                raise RequestError(400, "bad_measure", "measure must be an integer")
            if ordinal < 1:
                raise RequestError(400, "bad_measure", "measures are numbered from 1")
            mode = payload.get("mode", "auto")
            if not isinstance(mode, str) or mode not in (
                "auto",
                "play",
                "start",
                "seek",
                "continue",
                "next",
                "replay",
            ):
                raise RequestError(
                    400,
                    "bad_mode",
                    "mode must be one of auto|play|start|seek|continue|next|replay",
                )
            result = session.play(ordinal, mode)
            self._send(
                200,
                {
                    "score_id": score_id,
                    "measure": ordinal,
                    "mode": mode,
                    **result,
                },
            )
            return

        if rest == ["transport", "stop"] and method == "POST":
            result = session.play(0, "stop")
            self._send(200, {"score_id": score_id, **result})
            return

        # -- follow-along ------------------------------------------------
        # The body is consumed incrementally: a group is matched the moment
        # its closing ] arrives, and nothing is buffered per request.
        if rest == ["follow"] and method == "PUT":
            final = query.get("final", ["0"])[0] in ("1", "true", "yes")
            received = 0
            for piece in self._body_chunks():
                received += len(piece)
                session.feed_follow(piece)
            if final:
                self._finish_follow(session)
                return
            payload = session.follow_status()
            payload["received"] = received
            self._send(200, payload)
            return

        if rest == ["follow"] and method == "GET":
            self._send(200, session.follow_status())
            return

        if rest == ["follow", "finish"] and method == "POST":
            self._read_body(limit=0)
            self._finish_follow(session)
            return

        if len(rest) == 3 and rest[:2] == ["follow", "groups"] and method == "PUT":
            try:
                ordinal = int(rest[2])
            except ValueError:
                raise RequestError(400, "bad_group", "group must be an integer")
            if ordinal < 1:
                raise RequestError(400, "bad_group", "groups are numbered from 1")
            body = self._read_body(limit=64 * 1024)
            self._send(200, session.correct_follow_group(ordinal, body))
            return

        if rest == [] and method == "DELETE":
            self.registry.delete(score_id)
            self._send(200, {"score_id": score_id, "deleted": True})
            return

        raise RequestError(404, "not_found", "unknown endpoint")


def _query_int(query: dict, name: str, default: int) -> int:
    values = query.get(name)
    if not values:
        return default
    try:
        return int(values[0])
    except ValueError:
        raise RequestError(400, "bad_query", "%s must be an integer" % name)


def make_server(host: str = "0.0.0.0", port: int = 8000) -> ThreadingHTTPServer:
    registry = _Registry()
    handler = type("BoundHandler", (Handler,), {"registry": registry})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    server.registry = registry  # type: ignore[attr-defined]
    return server


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="MusicXML audition service")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server = make_server(args.host, args.port)
    print("audition service listening on %s:%d" % (args.host, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
