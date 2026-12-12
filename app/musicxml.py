"""Incremental MusicXML parser.

The parser is fed raw bytes in arbitrary chunks (including one byte at a
time).  It never retains the whole document, nor more than the current
measure.  Each time a ``</measure>`` closes, the measure is finalised and
handed to ``on_measure``; the caller is expected to persist it immediately.

The outer document is tokenised by :mod:`app.xmlstream`, so closure happens
the instant the closing tag is consumed regardless of chunk boundaries.  A
completed ``<measure>`` element is re-parsed with expat as a standalone
fragment; the fragment is small and self-contained, and expat's
document-end buffering therefore cannot delay it.

Supported subset (validated, not guessed):

* ``<score-partwise>`` with exactly one ``<part>``
* a fixed ``<divisions>`` (declared once; re-declaring the same value is OK)
* monophonic voices; at most one ``<backup>``, splitting the measure into two
  equal-length voices
* ``<note>``, ``<rest>``, ``<forward>``, ``<backup>``
* ties via ``<tie type="start|stop|continue"/>``; ``<tied>`` is accepted as a
  fallback when no ``<tie>`` element is present

Constructs that would silently change the audio - chords, grace notes,
unpitched notes, a second part, a divisions change, unequal voices - are
reported as errors rather than approximated.
"""

from __future__ import annotations

import codecs
from typing import Callable, Dict, List, Optional

import xml.parsers.expat

from .errors import MusicXMLError
from .pitch import midi_number, parse_float, parse_int
from .xmlstream import Tokenizer, check_text_entities

# expat error codes that mean "the fragment just stopped early".
INCOMPLETE_CODES = {3, 5, 11, 13, 15, 18}

_LEAF_TAGS = ("step", "alter", "octave", "duration", "voice", "type")


class Measure:
    """A closed, parsed measure ready to be persisted."""

    __slots__ = ("index", "number", "duration", "divisions", "events", "voice_count")

    def __init__(
        self,
        index: int,
        number: str,
        duration: int,
        divisions: int,
        events: List[dict],
        voice_count: int,
    ) -> None:
        self.index = index
        self.number = number
        self.duration = duration
        self.divisions = divisions
        self.events = events
        self.voice_count = voice_count


class _MeasureFragment:
    """Accumulates the raw XML of one measure and parses it at the end."""

    __slots__ = ("parts", "size")

    def __init__(self) -> None:
        self.parts: List[str] = []
        self.size = 0

    def add(self, text: str) -> None:
        self.parts.append(text)
        self.size += len(text)

    def text(self) -> str:
        return "".join(self.parts)


class MusicXMLStreamParser:
    """SAX-style incremental parser.

    Feed bytes with :meth:`feed`; call :meth:`finish` once the stream is
    complete.  ``on_measure(Measure)`` is invoked as each measure closes.
    ``on_declared_measures(count)`` fires if ``<part measure-count=...>``
    announces the score length (optional in MusicXML).
    """

    MAX_MEASURE_BYTES = 4 * 1024 * 1024

    def __init__(
        self,
        on_measure: Callable[[Measure], None],
        on_declared_measures: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._on_measure = on_measure
        self._on_declared = on_declared_measures
        self._offset = 0
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._tokenizer = Tokenizer(self._xml)
        self.failed: Optional[MusicXMLError] = None
        self.finished = False
        self.measure_count = 0

        # Document state.
        self._seen_root = False
        self._root_closed = False
        self._saw_doctype = False
        self._part_count = 0
        self._in_part = False
        self._declared_measures: Optional[int] = None

        # Divisions (document wide, fixed).
        self._divisions: Optional[int] = None

        # Element stack while walking the document.
        self._stack: List[str] = []
        self._capture: Optional[str] = None
        self._capture_parts: List[str] = []

        # Current measure fragment.
        self._fragment: Optional[_MeasureFragment] = None
        self._measure_depth = 0
        self._measure_number: Optional[str] = None
        self._measure_id: Optional[str] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    @property
    def declared_measures(self) -> Optional[int]:
        return self._declared_measures

    def feed(self, data: bytes) -> None:
        if self.failed is not None:
            raise self.failed
        if self.finished:
            raise MusicXMLError(
                "stream_finished", "data received after the stream was finished"
            )
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("feed() expects bytes")
        raw = bytes(data)
        if not raw:
            return
        start = self._offset
        self._offset += len(raw)
        try:
            text = self._decoder.decode(raw, final=False)
        except UnicodeDecodeError as exc:
            self.failed = MusicXMLError(
                "invalid_encoding",
                "input is not valid UTF-8",
                detail=str(exc),
                byte_offset=start,
            )
            raise self.failed
        if text:
            self._guard(start, lambda: self._tokenizer.feed(text))

    def finish(self) -> None:
        if self.failed is not None:
            raise self.failed
        if self.finished:
            return
        self.finished = True
        try:
            tail = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            self.failed = MusicXMLError(
                "invalid_encoding",
                "input is not valid UTF-8 (incomplete multi-byte sequence)",
                detail=str(exc),
                byte_offset=self._offset,
            )
            raise self.failed
        try:
            if tail:
                self._tokenizer.feed(tail)
            self._tokenizer.finish()
        except MusicXMLError as exc:
            self.failed = exc
            raise
        if self._fragment is not None:
            self.failed = MusicXMLError(
                "truncated", "upload ended inside a measure"
            )
            raise self.failed
        if not self._seen_root:
            self.failed = MusicXMLError(
                "not_score", "uploaded document is not a MusicXML score"
            )
            raise self.failed
        if self._stack:
            self.failed = MusicXMLError(
                "truncated",
                "upload ended before <%s> was closed" % self._stack[-1],
            )
            raise self.failed
        if not self._root_closed:
            self.failed = MusicXMLError(
                "truncated", "document ended before </score-partwise>"
            )
            raise self.failed
        if self._part_count == 0:
            self.failed = MusicXMLError("not_score", "document has no <part>")
            raise self.failed
        if self.measure_count == 0:
            self.failed = MusicXMLError(
                "empty_score", "the score contains no measures"
            )
            raise self.failed

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _guard(self, offset: int, action) -> None:
        try:
            action()
        except MusicXMLError as exc:
            if exc.byte_offset is None:
                exc.byte_offset = offset
            self.failed = exc
            raise

    def _fail(self, code: str, message: str, detail: Optional[str] = None) -> None:
        err = MusicXMLError(code, message, detail=detail)
        self.failed = err
        raise err

    # -- token handler -------------------------------------------------
    def _xml(self, kind: str, payload) -> None:
        if kind == "start":
            self._start(payload)
        elif kind == "end":
            self._end(payload)
        elif kind == "text":
            self._text(payload)
        elif kind == "declaration":
            body = payload[2:].lstrip()
            if body.upper().startswith("DOCTYPE"):
                self._saw_doctype = True
            elif body.upper().startswith("ENTITY"):
                pass
            # Other declarations carry nothing we need.
        # comments, CDATA and processing instructions carry no relevant data

    def _text(self, data: str) -> None:
        if not data:
            return
        if self._fragment is not None:
            self._fragment.add(data)
            if self._fragment.size > self.MAX_MEASURE_BYTES:
                self._fail(
                    "measure_too_large",
                    "a single measure exceeds the %d byte limit"
                    % self.MAX_MEASURE_BYTES,
                )
            return
        if self._root_closed:
            if data.strip():
                self._fail("xml_error", "text after the document element")
            return
        if not self._seen_root:
            # A UTF-8 BOM (decoded to U+FEFF) and prolog whitespace are fine;
            # anything else would make the document not well-formed.
            if not data.strip("\ufeff \t\r\n"):
                return
            self._fail("not_score", "unexpected text before the root element")
        check_text_entities(data)
        if self._capture is not None:
            if len(self._capture_parts) > 64 or sum(map(len, self._capture_parts)) > 4096:
                self._fail("invalid_divisions", "unexpectedly long text in <divisions>")
            self._capture_parts.append(data)

    def _start(self, tag) -> None:
        name = tag.name
        if self._fragment is not None:
            self._fragment.add(tag.raw)
            if not tag.self_closing:
                self._measure_depth += 1
            if self._fragment.size > self.MAX_MEASURE_BYTES:
                self._fail(
                    "measure_too_large",
                    "a single measure exceeds the %d byte limit"
                    % self.MAX_MEASURE_BYTES,
                )
            return

        if not self._seen_root:
            if name != "score-partwise":
                self._fail(
                    "not_score_partwise",
                    "root element must be <score-partwise>",
                    detail="found <%s>" % name,
                )
            self._seen_root = True
            if not tag.self_closing:
                self._stack.append(name)
            return

        if self._root_closed:
            # A second document element is not well-formed.
            self._fail(
                "xml_error",
                "unexpected element <%s> after the document element" % name,
            )

        if tag.self_closing:
            # An empty element; only matters if it is a measure.
            if name == "measure" and self._in_part:
                self._begin_measure(tag)
                self._close_measure()
            return

        if name == "part":
            self._begin_part(tag)
            return

        if name == "measure":
            if self._in_part:
                self._begin_measure(tag)
            else:
                self._stack.append(name)
            return

        if self._in_part and name == "divisions" and self._capture is None:
            # <divisions> may sit directly in <part> or in <measure>.  Inside
            # a measure it is handled by the fragment parser; here it is only
            # captured if it appears outside a measure.
            self._begin_capture("divisions")
            self._stack.append(name)
            return

        self._stack.append(name)

    def _end(self, name: str) -> None:
        if self._fragment is not None:
            self._fragment.add("</%s>" % name)
            self._measure_depth -= 1
            if self._measure_depth <= 0:
                self._close_measure()
            return

        if not self._stack or self._stack[-1] != name:
            expected = self._stack[-1] if self._stack else None
            self._fail(
                "xml_error",
                "mismatched end tag </%s>" % name
                + (" (expected </%s>)" % expected if expected else ""),
            )

        if name == "divisions" and self._capture == "divisions":
            self._finish_capture()
        elif name == "part" and self._in_part:
            self._in_part = False
        elif name == "score-partwise" and not self._stack[1:]:
            self._root_closed = True
        self._stack.pop()

    def _begin_capture(self, what: str) -> None:
        self._capture = what
        self._capture_parts = []

    def _finish_capture(self) -> None:
        what = self._capture
        self._capture = None
        text = "".join(self._capture_parts)
        self._capture_parts = []
        if what == "divisions":
            self._set_divisions(text)

    def _set_divisions(self, text: str) -> None:
        try:
            value = parse_int(_unescape(text), "divisions")
        except ValueError as exc:
            self._fail("invalid_divisions", str(exc))
            return
        if value <= 0:
            self._fail("invalid_divisions", "<divisions> must be positive")
            return
        if self._divisions is None:
            self._divisions = value
        elif value != self._divisions:
            self._fail(
                "divisions_changed",
                "divisions changed from %d to %d; a fixed value is required"
                % (self._divisions, value),
            )

    # -- document structure --------------------------------------------
    def _begin_part(self, tag) -> None:
        self._part_count += 1
        if self._part_count > 1:
            self._fail("multiple_parts", "only a single <part> is supported")
        if self._saw_doctype:
            self._fail("doctype_unsupported", "DOCTYPE declarations are not allowed")
        self._in_part = True
        self._stack.append(tag.name)
        declared = tag.attrs.get("measure-count")
        if declared:
            try:
                count = int(declared)
            except ValueError:
                count = -1
            if count > 0:
                self._declared_measures = count
                if self._on_declared is not None:
                    self._on_declared(count)

    # -- measures ------------------------------------------------------
    def _begin_measure(self, tag) -> None:
        self._fragment = _MeasureFragment()
        self._fragment.add(tag.raw)
        self._measure_depth = 1
        self._measure_number = tag.attrs.get("number")
        self._measure_id = tag.attrs.get("id")
        if tag.self_closing:
            self._fragment = None
            self._measure_depth = 0
        self._stack.append(tag.name)

    def _close_measure(self) -> None:
        fragment = self._fragment
        self._fragment = None
        self._measure_depth = 0
        self._stack.pop()
        if fragment is None:
            self._fail("empty_measure", "empty <measure/>")
        raw = fragment.text()
        if len(raw) > self.MAX_MEASURE_BYTES:
            self._fail(
                "measure_too_large",
                "a single measure exceeds the %d byte limit"
                % self.MAX_MEASURE_BYTES,
            )
        index = self.measure_count
        events, duration, voices, divisions = _parse_measure_fragment(
            raw,
            divisions=self._divisions,
            number=(
                self._measure_number
                if self._measure_number is not None
                else self._measure_id
            ),
            index=index,
        )
        if self._divisions is None:
            # <divisions> may legally appear in the first measure's
            # <attributes>; adopt it from there.
            self._divisions = divisions
        elif divisions != self._divisions:
            self._fail(
                "divisions_changed",
                "divisions changed from %d to %d; a fixed value is required"
                % (self._divisions, divisions),
            )
        measure = Measure(
            index=index,
            number=(
                str(self._measure_number)
                if self._measure_number is not None
                else str(index + 1)
            ),
            duration=duration,
            divisions=self._divisions,
            events=events,
            voice_count=voices,
        )
        self.measure_count += 1
        self._on_measure(measure)


# ---------------------------------------------------------------------------
# Measure fragment parsing
# ---------------------------------------------------------------------------


def _parse_measure_fragment(
    raw: str, *, divisions: int, number: Optional[str], index: int
):
    events: List[dict] = []
    parser = xml.parsers.expat.ParserCreate(encoding="UTF-8")
    parser.buffer_text = True

    state = {
        "cursor": 0,
        "voice_serial": 0,
        "voice_ends": [],
        "backup_seen": False,
        "note": None,
        "notate": 0,
        "text_key": None,
        "text_parts": [],
        "voices": set(),
        "divisions": divisions,
    }

    def fail(code: str, message: str) -> None:
        raise MusicXMLError(code, message)

    def reset_text():
        state["text_key"] = None
        state["text_parts"] = []

    def read_text():
        text = "".join(state["text_parts"])
        reset_text()
        return text

    def start(name, attrs):
        note = state["note"]
        if name == "note":
            if note is not None:
                fail("invalid_note", "nested <note> elements are not valid")
            state["note"] = {
                "start": state["cursor"],
                "duration": None,
                "step": None,
                "alter": None,
                "octave": None,
                "rest": False,
                "chord": False,
                "grace": False,
                "unpitched": False,
                "voice": None,
                "ties": set(),
                "has_tie": False,
            }
            state["notate"] = 0
            reset_text()
            return
        if note is not None:
            if name == "rest":
                note["rest"] = True
            elif name == "chord":
                note["chord"] = True
            elif name == "grace":
                note["grace"] = True
            elif name == "unpitched":
                note["unpitched"] = True
            elif name == "notations":
                state["notate"] += 1
            elif name == "tie":
                note["ties"].add(attrs.get("type"))
                note["has_tie"] = True
            elif name == "tied":
                if not note["has_tie"]:
                    note["ties"].add(attrs.get("type"))
            elif name in _LEAF_TAGS:
                reset_text()
                state["text_key"] = name
            return
        if name in ("backup", "forward"):
            reset_text()
            state["text_key"] = name
        elif name == "divisions":
            reset_text()
            state["text_key"] = "divisions"

    def end(name):
        note = state["note"]
        if name == "note":
            _finish_note(state, events, divisions, index, fail)
            state["note"] = None
            state["notate"] = 0
            reset_text()
            return
        if note is not None:
            if name == "notations":
                state["notate"] = max(0, state["notate"] - 1)
                return
            if name in _LEAF_TAGS and state["text_key"] == name:
                text = read_text()
                note[name] = text
                return
            return
        if name in ("backup", "forward"):
            text = "".join(state["text_parts"])
            reset_text()
            try:
                duration = parse_int(text, "%s duration" % name)
            except ValueError as exc:
                fail("invalid_%s" % name, str(exc))
                return
            if duration < 0:
                fail("invalid_%s" % name, "%s duration must not be negative" % name)
                return
            if name == "forward":
                state["cursor"] += duration
                return
            if state["backup_seen"]:
                fail(
                    "unsupported_backup",
                    "only one <backup> (two equal voices) is supported per measure",
                )
            if duration != state["cursor"]:
                fail(
                    "unequal_voices",
                    "<backup> of %d does not return to the start of the measure "
                    "(previous voice ended at %d)" % (duration, state["cursor"]),
                )
                return
            state["backup_seen"] = True
            state["voice_ends"].append(state["cursor"])
            state["voice_serial"] += 1
            state["cursor"] = 0
            return
        if name == "divisions" and state["text_key"] == "divisions":
            text = read_text()
            try:
                value = parse_int(_unescape(text), "divisions")
            except ValueError as exc:
                fail("invalid_divisions", str(exc))
                return
            if value <= 0:
                fail("invalid_divisions", "<divisions> must be positive")
                return
            state["divisions"] = value
            return
        if name == "duration" and state["text_key"] == "duration":
            # A bare <duration> directly under <measure> is not valid; ignore.
            reset_text()

    def chars(data):
        if state["text_key"] is not None:
            state["text_parts"].append(data)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    try:
        parser.Parse(raw, True)
    except xml.parsers.expat.ExpatError as exc:
        if getattr(exc, "code", 0) in INCOMPLETE_CODES:
            raise MusicXMLError("truncated", "measure ended unexpectedly")
        raise MusicXMLError(
            "xml_error", "invalid XML inside measure", detail=str(exc)
        )

    state["voice_ends"].append(state["cursor"])
    ends = state["voice_ends"]
    if state["backup_seen"]:
        if len(ends) != 2:
            fail("unequal_voices", "measure does not contain exactly two voices")
        if ends[0] != ends[1]:
            fail(
                "unequal_voices",
                "voices in measure %r have different lengths (%d and %d)"
                % (number, ends[0], ends[1]),
            )
        duration = ends[0]
    else:
        duration = ends[0]
    if duration <= 0:
        fail("empty_measure", "measure %r has no duration" % (number,))
    for event in events:
        if event["start"] < 0 or event["start"] + event["duration"] > duration:
            fail(
                "invalid_measure",
                "note extends outside measure %r" % (number,),
            )
    return events, duration, len(state["voices"]), state["divisions"]


def _finish_note(state, events, divisions, index, fail) -> None:
    note = state["note"]
    if note is None:
        return
    if note["grace"]:
        fail("unsupported_note", "grace notes are not supported")
    if note["chord"]:
        fail("unsupported_chord", "chords are not supported")
    if note["unpitched"]:
        fail("unsupported_note", "unpitched notes are not supported")
    if note["duration"] is None:
        fail("invalid_note", "note is missing <duration>")
        return
    try:
        duration = parse_int(note["duration"], "note duration")
    except ValueError as exc:
        fail("invalid_note", str(exc))
        return
    if duration <= 0:
        fail("invalid_note", "note duration must be positive")
        return
    start = state["cursor"]
    state["cursor"] = start + duration
    if note["rest"]:
        if note["step"] is not None:
            fail("invalid_note", "a note cannot be both a rest and pitched")
        return
    if note["step"] is None or note["octave"] is None:
        fail("invalid_note", "pitched note is missing <step> and <octave>")
        return
    try:
        alter = parse_float(note["alter"], "alter") if note["alter"] is not None else 0.0
        octave = parse_int(note["octave"], "octave")
        midi = midi_number(note["step"], octave, alter)
    except ValueError as exc:
        fail("invalid_note", str(exc))
        return
    ties = set(note["ties"])
    if "continue" in ties:
        ties.add("start")
        ties.add("stop")
    voice = note["voice"] if note["voice"] is not None else str(state["voice_serial"])
    state["voices"].add(voice)
    events.append(
        {
            "start": start,
            "duration": duration,
            "midi": midi,
            "voice": voice,
            "tie_start": "start" in ties,
            "tie_stop": "stop" in ties,
        }
    )


def _unescape(text: str) -> str:
    return (
        text.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .replace("&amp;", "&")
    )
