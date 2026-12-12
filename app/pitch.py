"""Pitch spelling and MIDI number helpers."""

from __future__ import annotations

_STEPS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def midi_number(step: str, octave: int, alter: float) -> int:
    """Return the MIDI note number, or raise ValueError for nonsense input."""
    step = (step or "").strip().upper()
    if step not in _STEPS:
        raise ValueError("invalid step %r" % (step,))
    if octave < -1 or octave > 9:
        raise ValueError("octave out of range: %r" % (octave,))
    # An alter that is not a whole number cannot be expressed as a MIDI key.
    rounded = int(round(alter))
    if abs(alter - rounded) > 1e-9:
        raise ValueError("non-integer alter %r is not playable" % (alter,))
    midi = (octave + 1) * 12 + _STEPS[step] + rounded
    if midi < 0 or midi > 127:
        raise ValueError("MIDI number out of range: %r" % (midi,))
    return midi


def parse_int(text: str, what: str) -> int:
    try:
        return int(text.strip())
    except (TypeError, ValueError):
        raise ValueError("%s must be an integer, got %r" % (what, text))


def parse_float(text: str, what: str) -> float:
    try:
        return float(text.strip())
    except (TypeError, ValueError):
        raise ValueError("%s must be a number, got %r" % (what, text))


def pitch_string(step: str, alter: float, octave: int) -> str:
    suffix = ""
    if alter:
        suffix = "#" * int(alter) if alter > 0 else "b" * int(-alter)
    return "%s%s%s" % (step, suffix, octave)


def note_name(midi: int) -> str:
    names = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
    return "%s%d" % (names[midi % 12], midi // 12 - 1)
