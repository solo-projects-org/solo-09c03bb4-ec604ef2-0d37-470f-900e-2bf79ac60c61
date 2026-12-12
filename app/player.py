"""Transport / player state machine.

Turns closed measures into key-down / key-up events.  Times are in the same
unit as the measure ``duration`` (MusicXML divisions).

Rules:

* Two sounding notes on the same key are pressed once; the key is released
  only when the last of them ends.
* Notes that merely touch (one ends exactly where the next starts) are
  re-articulated, unless playback is continuous and the same voice carries a
  tie across the barline.
* Any jump, replay or stop releases everything still held first; playback
  started in the middle of a sustain re-presses the note.
* A request for a measure that is not closed never touches transport state.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set

from .storage import StoredMeasure

# Sorting at equal times: releases before presses, so a re-articulated key is
# lifted and pressed again in that order.
_UP = 0
_DOWN = 1

# Reasons attached to key-up events.
_REASON_TIE_ENDED = "tie_ended"
_REASON_NOTE_END = "note_end"
_REASON_SEEK = "seek"
_REASON_REPLAY = "replay"
_REASON_STOP = "stop"


def _event(
    kind: str,
    midi: int,
    time: int,
    ordinal: int,
    reason: str,
    voices: Optional[Iterable[str]] = None,
) -> dict:
    event = {
        "type": kind,
        "action": "press" if kind == "key_down" else "release",
        "midi": midi,
        "key": midi,
        "time": time,
        "measure": ordinal,
        "reason": reason,
    }
    if voices:
        event["voices"] = sorted({str(v) for v in voices})
    return event


def _sort_events(events: List[dict]) -> List[dict]:
    for i, event in enumerate(events):
        event["_seq"] = i
    events.sort(
        key=lambda e: (e["time"], _UP if e["type"] == "key_up" else _DOWN, e["_seq"])
    )
    for event in events:
        event.pop("_seq", None)
    return events


class _Interval:
    __slots__ = ("start", "end", "midi", "voice", "tie_from", "tie_to")

    def __init__(self, note: dict, measure_duration: int) -> None:
        self.start = int(note["start"])
        self.end = self.start + int(note["duration"])
        self.midi = int(note["midi"])
        self.voice = str(note.get("voice", "0"))
        # A tie into this measure can only arrive at the barline; a tie out of
        # it can only leave at the barline.
        self.tie_from = bool(note.get("tie_stop")) and self.start == 0
        self.tie_to = bool(note.get("tie_start")) and self.end == measure_duration


class _Group:
    __slots__ = ("start", "end", "intervals")

    def __init__(self, first: _Interval) -> None:
        self.start = first.start
        self.end = first.end
        self.intervals = [first]

    def could_continue_with(self, nxt: _Interval) -> bool:
        if nxt.start > self.end:
            return False
        if nxt.start < self.end:
            return True  # genuine overlap: one continuous sound
        # Touching: only a same-voice tie joins the two sounds.
        return nxt.tie_from and any(
            iv.end == self.end and iv.tie_to and iv.voice == nxt.voice
            for iv in self.intervals
        )

    def add(self, nxt: _Interval) -> None:
        self.intervals.append(nxt)
        if nxt.end > self.end:
            self.end = nxt.end

    def open_voices_at_end(self) -> Set[str]:
        return {iv.voice for iv in self.intervals if iv.end == self.end and iv.tie_to}

    def voices_ending_here(self) -> Set[str]:
        return {iv.voice for iv in self.intervals if iv.end == self.end}

    def starting_voices(self) -> Set[str]:
        return {iv.voice for iv in self.intervals if iv.start == self.start}


def render_measure_events(
    measure: StoredMeasure,
    *,
    held: Optional[Dict[int, Set[str]]] = None,
    carry_ties: bool = False,
) -> tuple:
    """Render one measure's key events.

    ``held`` maps keys physically down at the barline to the voices whose
    ties are still open.  ``carry_ties`` lets such a tie continue without a
    re-press.  Otherwise the measure is rendered from silence.

    Returns ``(events, held_after)``.
    """
    held = dict(held or {}) if carry_ties else {}
    duration = int(measure.duration)
    ordinal = measure.ordinal
    events: List[dict] = []
    held_after: Dict[int, Set[str]] = {}

    by_key: Dict[int, List[_Interval]] = {}
    for note in measure.notes:
        interval = _Interval(note, duration)
        if interval.end > interval.start:
            by_key.setdefault(interval.midi, []).append(interval)

    for midi in sorted(set(by_key) | set(held)):
        intervals = sorted(
            by_key.get(midi, []), key=lambda iv: (iv.start, iv.end, iv.voice)
        )
        held_voices = set(held.get(midi, ()))

        # A held tie survives only if a matching tie-stop starts the measure.
        continues = [
            iv for iv in intervals if iv.start == 0 and iv.tie_from and iv.voice in held_voices
        ]
        if held_voices and not continues:
            events.append(
                _event("key_up", midi, 0, ordinal, _REASON_TIE_ENDED, held_voices)
            )
            held_voices = set()
        key_down_at_zero = bool(held_voices)

        if not intervals:
            continue

        groups: List[_Group] = []
        for interval in intervals:
            if groups and groups[-1].could_continue_with(interval):
                groups[-1].add(interval)
            else:
                groups.append(_Group(interval))

        for group in groups:
            if not (key_down_at_zero and group.start == 0):
                reason = "restart" if key_down_at_zero else "note"
                events.append(
                    _event(
                        "key_down",
                        midi,
                        group.start,
                        ordinal,
                        reason,
                        group.starting_voices(),
                    )
                )
            open_voices = group.open_voices_at_end()
            if open_voices:
                held_after.setdefault(midi, set()).update(open_voices)
                continue
            events.append(
                _event(
                    "key_up",
                    midi,
                    group.end,
                    ordinal,
                    _REASON_NOTE_END,
                    group.voices_ending_here(),
                )
            )

    return _sort_events(events), held_after


def fresh_measure_events(measure: StoredMeasure) -> List[dict]:
    """Events for playing this measure from silence, without side effects."""
    events, _ = render_measure_events(measure)
    return events


def legato_groups(measure: StoredMeasure, held=None) -> tuple:
    """Key-down groups of ``measure`` when played legato from the start.

    Returns ``(groups, held_after)``: ``groups`` is a list of
    ``(time, (key, ...))`` in score order, one entry per instant at which at
    least one key goes down.  ``held_after`` feeds the next measure, so a tie
    carried across the barline produces no key-down at time 0.
    """
    events, held_after = render_measure_events(
        measure, held=held or {}, carry_ties=held is not None
    )
    groups: Dict[int, Set[int]] = {}
    for event in events:
        if event["type"] == "key_down":
            groups.setdefault(int(event["time"]), set()).add(int(event["midi"]))
    return [(time, tuple(sorted(keys))) for time, keys in sorted(groups.items())], held_after


class Transport:
    """Per-score playback state.

    Holds one integer position and at most 128 held keys.
    """

    def __init__(self) -> None:
        self.position: Optional[int] = None  # 1-based ordinal
        self.held: Dict[int, Set[str]] = {}
        self.last_action: str = "idle"

    # -- state ---------------------------------------------------------
    def held_keys(self) -> List[int]:
        return sorted(self.held)

    def state(self) -> dict:
        return {
            "position": self.position,
            "held_keys": self.held_keys(),
            "last_action": self.last_action,
        }

    # -- helpers -------------------------------------------------------
    def _release_all(self, reason: str, ordinal: Optional[int]) -> List[dict]:
        events = [
            _event("key_up", midi, 0, ordinal or 0, reason, voices)
            for midi, voices in sorted(self.held.items())
        ]
        self.held.clear()
        return events

    # -- operations ----------------------------------------------------
    def play(self, measure: StoredMeasure, mode: str = "auto") -> List[dict]:
        """Play ``measure`` and return the full ordered event list.

        ``mode``:

        ``auto`` (default)
            Infer from the transport.  Directly after the previous measure,
            this is legato; the same measure means replay; anything else is
            a jump.  Gaps in playback always re-press held notes.
        ``continue`` / ``next``
            Request legato.  Ties survive only if this measure directly
            follows the previous one; otherwise this degrades to a seek.
        ``replay``
            Replay the current measure, releasing held keys first.
        ``start`` / ``seek``
            Begin from silence even if this measure follows the previous.
            A note sustaining across the barline is pressed afresh.
        """
        aliases = {"play": "auto", "next": "continue"}
        mode = aliases.get(mode, mode)
        if mode not in ("auto", "continue", "replay", "start", "seek"):
            raise ValueError("unknown playback mode %r" % (mode,))

        position = self.position
        if mode == "auto":
            if position is None:
                effective = "start"
            elif measure.ordinal == position + 1:
                effective = "continue"
            elif measure.ordinal == position:
                effective = "replay"
            else:
                effective = "seek"
        else:
            effective = "start" if mode == "seek" else mode

        contiguous = (
            effective == "continue"
            and position is not None
            and position + 1 == measure.ordinal
        )
        if effective == "continue" and not contiguous:
            effective = "seek"

        events: List[dict] = []
        if not contiguous:
            # Jump, fresh start, replay: nothing may stay down across the cut.
            reason = _REASON_REPLAY if effective == "replay" else _REASON_SEEK
            events.extend(self._release_all(reason, measure.ordinal))

        measure_events, held_after = render_measure_events(
            measure, held=self.held, carry_ties=contiguous
        )
        events.extend(measure_events)
        self.held = held_after
        self.position = measure.ordinal
        self.last_action = effective
        return _sort_events(events)

    def stop(self) -> List[dict]:
        events = self._release_all(_REASON_STOP, self.position)
        self.position = None
        self.held = {}
        self.last_action = "stop"
        return _sort_events(events)
