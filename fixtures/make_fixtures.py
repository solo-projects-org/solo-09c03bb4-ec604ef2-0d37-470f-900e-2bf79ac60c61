"""Generate MusicXML fixtures used by the tests (run: python3 fixtures/make_fixtures.py)."""
import os

HERE = os.path.dirname(os.path.abspath(__file__))

def score(measures, divisions=4, measure_count=None):
    count = ' measure-count="%d"' % (measure_count if measure_count is not None else len(measures))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<score-partwise version="4.0"><part-list><score-part id="P1">'
            '<part-name>Piano</part-name></score-part></part-list>'
            '<part id="P1"%s>%s</part></score-partwise>' % (count, "".join(measures))).encode()

def note(step, octave, duration, voice=None, tie=None, alter=None, rest=False, chord=False):
    parts = ['<note>']
    if chord: parts.append('<chord/>')
    if rest:
        parts.append('<rest/>')
    else:
        parts.append('<pitch><step>%s</step>%s<octave>%d</octave></pitch>' % (step, '<alter>%s</alter>' % alter if alter is not None else '', octave))
    parts.append('<duration>%d</duration>' % duration)
    if voice: parts.append('<voice>%s</voice>' % voice)
    if tie == 'start': parts.append('<tie type="start"/>')
    elif tie == 'stop': parts.append('<tie type="stop"/>')
    elif tie == 'continue': parts.append('<tie type="continue"/>')
    parts.append('</note>')
    return ''.join(parts)

def measure(number, body):
    return '<measure number="%d">%s</measure>' % (number, body)

# 8 closed measures + a 9th left open for truncation tests.
m = []
m.append(measure(1, '<attributes><divisions>4</divisions></attributes>'
                 + note('C', 4, 4) + note('D', 4, 4)))
m.append(measure(2, note('E', 4, 4, tie='start') + note('F', 4, 4)))
# measure 3 starts with the tie-stop of E
m.append(measure(3, note('E', 4, 4, tie='stop') + note('G', 4, 4)))
# measure 4: same key twice, touching, no tie (must re-press)
m.append(measure(4, note('A', 4, 4) + note('A', 4, 4)))
# measure 5: same key overlapping across two voices (one press, release at end)
m.append(measure(5, note('B', 4, 4) + note('C', 5, 2)
                 + '<backup><duration>6</duration></backup>'
                 + note('B', 4, 6, voice='2')))
# measures 6-8: a simple run, each with two voices of equal length
m.append(measure(6, note('C', 5, 4, voice='1') + note('D', 5, 4, voice='1')
                 + '<backup><duration>8</duration></backup>'
                 + note('C', 3, 8, voice='2')))
m.append(measure(7, note('E', 5, 2, voice='1') + note('E', 5, 6, tie='start', voice='1')
                 + '<backup><duration>8</duration></backup>'
                 + note('E', 3, 8, voice='2')))
m.append(measure(8, note('E', 5, 8, tie='stop', voice='1')
                 + '<backup><duration>8</duration></backup>'
                 + note('G', 3, 8, voice='2')))

full = score(m, measure_count=8)
truncated = score(m + [measure(9, note('C', 4, 4) + '<note><pitch><step>D</step>')], measure_count=9)

open(os.path.join(HERE, 'eight.xml'), 'wb').write(full)
open(os.path.join(HERE, 'eight_truncated.xml'), 'wb').write(truncated[:-120])
print('wrote fixtures:', len(full), 'bytes,', len(truncated[:-120]), 'truncated bytes')
