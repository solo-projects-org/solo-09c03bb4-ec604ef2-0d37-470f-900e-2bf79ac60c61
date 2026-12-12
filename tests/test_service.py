"""End-to-end tests for the audition service (stdlib unittest, no deps).

Run with:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import socket
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from app.errors import MusicXMLError
from app.musicxml import MusicXMLStreamParser
from app.player import Transport, fresh_measure_events
from app.server import make_server
from app.storage import ScoreStore, StoredMeasure

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(os.path.dirname(HERE), "fixtures")


def load(name: str) -> bytes:
    with open(os.path.join(FIXTURES, name), "rb") as fh:
        return fh.read()


def score_xml(measures: str, divisions: int = 4, extra_header: str = "") -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<score-partwise version="4.0"><part-list><score-part id="P1">'
        "<part-name>P</part-name></score-part></part-list>"
        '<part id="P1">%s%s</part></score-partwise>' % (extra_header, measures)
    ).encode("utf-8")


def note(step, octave, duration, voice=None, tie=None, rest=False, chord=False,
         dots=False, alter=None) -> str:
    out = ["<note>"]
    if chord:
        out.append("<chord/>")
    if rest:
        out.append("<rest/>")
    else:
        out.append(
            "<pitch><step>%s</step>%s<octave>%d</octave></pitch>"
            % (step, "<alter>%s</alter>" % alter if alter is not None else "", octave)
        )
    out.append("<duration>%d</duration>" % duration)
    if dots:
        out.append("<dot/>")
    if voice:
        out.append("<voice>%s</voice>" % voice)
    if tie:
        out.append('<tie type="%s"/>' % tie)
    out.append("</note>")
    return "".join(out)


def measure(number: int, body: str) -> str:
    return '<measure number="%d">%s</measure>' % (number, body)


def divisions(d: int = 4) -> str:
    return "<attributes><divisions>%d</divisions></attributes>" % d


def parse(xml: bytes, chunk: int = 0):
    measures = []
    parser = MusicXMLStreamParser(measures.append)
    if chunk <= 0:
        parser.feed(xml)
    else:
        for i in range(0, len(xml), chunk):
            parser.feed(xml[i:i + chunk])
    parser.finish()
    return measures


def stored(measure_obj) -> StoredMeasure:
    return StoredMeasure(
        measure_obj.index + 1,
        measure_obj.number,
        measure_obj.duration,
        measure_obj.divisions,
        measure_obj.events,
    )


def events_of(stored_measure) -> list:
    return [
        (e["type"], e["midi"], e["time"], e["reason"])
        for e in fresh_measure_events(stored_measure)
    ]


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class ParserTests(unittest.TestCase):
    def test_chunking_is_irrelevant(self):
        xml = load("eight.xml")
        baseline = parse(xml)
        for chunk in (1, 2, 3, 5, 17, 64, 1024, len(xml)):
            got = parse(xml, chunk)
            self.assertEqual(len(got), len(baseline), chunk)
            for a, b in zip(baseline, got):
                self.assertEqual((a.index, a.number, a.duration, a.events),
                                 (b.index, b.number, b.duration, b.events), chunk)

    def test_measure_durations_and_notes(self):
        measures = parse(load("eight.xml"))
        self.assertEqual(len(measures), 8)
        self.assertEqual([m.duration for m in measures], [8, 8, 8, 8, 6, 8, 8, 8])
        self.assertTrue(all(m.divisions == 4 for m in measures))
        self.assertEqual(measures[0].events[0]["midi"], 60)

    def test_two_voices(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 4, voice="1") + note("D", 4, 4, voice="1")
                    + "<backup><duration>8</duration></backup>"
                    + note("C", 3, 8, voice="2"))
        )
        m = parse(xml)[0]
        self.assertEqual(m.duration, 8)
        self.assertEqual(m.voice_count, 2)
        self.assertEqual(len(m.events), 3)

    def test_rests_occupy_time_without_events(self):
        xml = score_xml(measure(1, divisions() + note(None, 0, 4, rest=True) + note("C", 4, 4)))
        m = parse(xml)[0]
        self.assertEqual(m.duration, 8)
        self.assertEqual([e["start"] for e in m.events], [4])

    def test_ties_parsed(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 8, tie="start"))
            + measure(2, note("C", 4, 8, tie="stop"))
        )
        a, b = parse(xml)
        self.assertTrue(a.events[0]["tie_start"])
        self.assertTrue(b.events[0]["tie_stop"])

    def test_notations_tied_fallback(self):
        body = ('<note><pitch><step>C</step><octave>4</octave></pitch><duration>8</duration>'
                '<notations><tied type="start"/></notations></note>')
        m = parse(score_xml(measure(1, divisions() + body)))[0]
        self.assertTrue(m.events[0]["tie_start"])

    def test_chord_rejected(self):
        xml = score_xml(measure(1, divisions() + note("C", 4, 4)
                                + note("E", 4, 4, chord=True)))
        with self.assertRaises(MusicXMLError) as ctx:
            parse(xml)
        self.assertEqual(ctx.exception.code, "unsupported_chord")

    def test_multiple_parts_rejected(self):
        xml = (
            '<score-partwise><part-list><score-part id="P1"/><score-part id="P2"/>'
            "</part-list><part id=\"P1\">%s</part><part id=\"P2\">%s</part></score-partwise>"
            % (measure(1, divisions() + note("C", 4, 4)),
               measure(1, note("C", 4, 4)))
        ).encode()
        with self.assertRaises(MusicXMLError) as ctx:
            parse(xml)
        self.assertEqual(ctx.exception.code, "multiple_parts")

    def test_divisions_must_be_fixed(self):
        xml = score_xml(
            measure(1, divisions(4) + note("C", 4, 4))
            + measure(2, divisions(8) + note("C", 4, 8))
        )
        with self.assertRaises(MusicXMLError) as ctx:
            parse(xml)
        self.assertEqual(ctx.exception.code, "divisions_changed")

    def test_unequal_voices_rejected(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 4, voice="1")
                    + "<backup><duration>4</duration></backup>"
                    + note("C", 3, 8, voice="2"))
        )
        with self.assertRaises(MusicXMLError) as ctx:
            parse(xml)
        self.assertEqual(ctx.exception.code, "unequal_voices")

    def test_truncated_document_keeps_closed_measures(self):
        measures = []
        parser = MusicXMLStreamParser(measures.append)
        data = load("eight_truncated.xml")
        with self.assertRaises(MusicXMLError) as ctx:
            for i in range(0, len(data), 9):
                parser.feed(data[i:i + 9])
            parser.finish()
        self.assertEqual(ctx.exception.code, "truncated")
        self.assertEqual(len(measures), 8)

    def test_invalid_utf8(self):
        xml = score_xml(measure(1, divisions() + note("C", 4, 4)))
        broken = xml.replace(b"<part-name>P</part-name>", b"<part-name>\xff</part-name>")
        with self.assertRaises(MusicXMLError) as ctx:
            parse(broken)
        self.assertEqual(ctx.exception.code, "invalid_encoding")

    def test_non_utf8_declaration_still_validated_as_utf8(self):
        xml = (
            '<?xml version="1.0" encoding="ISO-8859-1"?><score-partwise>'
            "<part id=\"P1\">%s</part></score-partwise>"
            % measure(1, divisions() + note("C", 4, 4))
        ).encode("latin-1")
        # ASCII-only payload happens to be valid UTF-8, so it parses.
        self.assertEqual(len(parse(xml)), 1)
        bad = xml.replace(b"<step>C</step>", b"<step>\xe9</step>")
        with self.assertRaises(MusicXMLError) as ctx:
            parse(bad)
        self.assertEqual(ctx.exception.code, "invalid_encoding")

    def test_xml_error(self):
        xml = score_xml(measure(1, divisions())).replace(b"</measure>", b"</mesure>")
        with self.assertRaises(MusicXMLError) as ctx:
            parse(xml)
        self.assertEqual(ctx.exception.code, "xml_error")

    def test_chunk_boundary_inside_multibyte(self):
        xml = score_xml(measure(1, divisions() + note("C", 4, 4))).replace(
            b"<part-name>P</part-name>", "<part-name>琴手</part-name>".encode()
        )
        self.assertEqual(len(parse(xml, 1)), 1)


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------


class PlayerTests(unittest.TestCase):
    def _measure(self, notes):
        xml = score_xml(measure(1, divisions() + "".join(notes)))
        return stored(parse(xml)[0])

    def test_overlap_presses_once_and_releases_last(self):
        m = self._measure([
            note("C", 4, 4, voice="1"),
            note("D", 4, 2, voice="1"),
            "<backup><duration>6</duration></backup>",
            note("C", 4, 6, voice="2"),
        ])
        ev = [e for e in fresh_measure_events(m) if e["midi"] == 60]
        self.assertEqual([e["type"] for e in ev], ["key_down", "key_up"])
        self.assertEqual(ev[0]["time"], 0)
        self.assertEqual(ev[1]["time"], 6)  # when the *last* C4 ends

    def test_touching_same_key_is_rearticulated(self):
        m = self._measure([note("C", 4, 4), note("C", 4, 4)])
        ev = [e for e in fresh_measure_events(m) if e["midi"] == 60]
        self.assertEqual([(e["type"], e["time"]) for e in ev],
                         [("key_down", 0), ("key_up", 4), ("key_down", 4), ("key_up", 8)])

    def test_tie_at_barline(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 8, tie="start"))
            + measure(2, note("C", 4, 8, tie="stop"))
        )
        m1, m2 = [stored(x) for x in parse(xml)]
        t = Transport()
        first = t.play(m1)
        self.assertEqual(t.held_keys(), [60])  # tie leaves it down
        second = t.play(m2)  # auto -> continuous
        # No press or release of 60 at the barline: it just continues.
        self.assertEqual([e for e in second if e["midi"] == 60],
                         [dict(e, time=8, reason="note_end") for e in second
                          if e["midi"] == 60 and e["type"] == "key_up"])
        self.assertEqual(t.held_keys(), [])

    def test_seek_releases_then_represses_sustain(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 8, tie="start"))
            + measure(2, note("C", 4, 8, tie="stop"))
        )
        m1, m2 = [stored(x) for x in parse(xml)]
        t = Transport()
        t.play(m1)
        second = t.play(m2, "start")  # start in the middle of the tie
        self.assertEqual(
            [(e["type"], e["time"], e["reason"]) for e in second if e["midi"] == 60],
            [("key_up", 0, "seek"), ("key_down", 0, "note"), ("key_up", 8, "note_end")],
        )

    def test_gap_breaks_tie(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 8, tie="start"))
            + measure(2, note("C", 4, 8, tie="stop"))
            + measure(3, note("E", 4, 8))
        )
        m1, m2, m3 = [stored(x) for x in parse(xml)]
        t = Transport()
        t.play(m1)
        t.play(m3)  # jump: release C, play E
        self.assertEqual(t.held_keys(), [])
        third = t.play(m2, "continue")  # explicit continue but not adjacent
        types = [(e["type"], e["midi"]) for e in third]
        self.assertIn(("key_down", 60), types)

    def test_replay_releases_held(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 8, tie="start"))
            + measure(2, note("C", 4, 8, tie="stop"))
        )
        m1, m2 = [stored(x) for x in parse(xml)]
        t = Transport()
        t.play(m1)
        t.play(m2)
        replay = t.play(m2, "replay")
        self.assertEqual(replay[0]["reason"], "note")  # nothing was held
        # Build a held key, then replay the measure where it started.
        t2 = Transport()
        t2.play(m1)
        replayed = t2.play(m1, "replay")
        self.assertEqual(replayed[0]["reason"], "replay")  # held C released first

    def test_stop_releases_everything(self):
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 8, voice="1", tie="start")
                    + "<backup><duration>8</duration></backup>"
                    + note("E", 4, 8, voice="2", tie="start"))
        )
        m = stored(parse(xml)[0])
        t = Transport()
        t.play(m)
        self.assertEqual(t.held_keys(), [60, 64])
        stopped = t.stop()
        self.assertEqual(
            [(e["type"], e["midi"], e["reason"]) for e in stopped],
            [("key_up", 60, "stop"), ("key_up", 64, "stop")],
        )
        self.assertEqual(t.held_keys(), [])

    def test_unclosed_measure_does_not_disturb_transport(self):
        xml = score_xml(measure(1, divisions() + note("C", 4, 8, tie="start")))
        m = stored(parse(xml)[0])
        t = Transport()
        t.play(m)
        self.assertEqual(t.held_keys(), [60])
        # A "not ready" request simply must not call play(); state stays put.
        self.assertEqual(t.state()["position"], 1)

    def test_voice_tie_requires_same_voice(self):
        # The tie-stop is in a different voice, so the key must be re-pressed.
        xml = score_xml(
            measure(1, divisions() + note("C", 4, 8, voice="1", tie="start"))
            + measure(2, note("C", 4, 8, voice="2", tie="stop"))
        )
        m1, m2 = [stored(x) for x in parse(xml)]
        t = Transport()
        t.play(m1)
        second = t.play(m2)
        self.assertEqual(
            [(e["type"], e["reason"]) for e in second if e["midi"] == 60],
            [("key_up", "tie_ended"), ("key_down", "note"), ("key_up", "note_end")],
        )


# ---------------------------------------------------------------------------
# HTTP / service
# ---------------------------------------------------------------------------


class ServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = make_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, data=None, headers=None):
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers or {}
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def new_score(self):
        status, body = self.request("POST", "/v1/scores")
        self.assertEqual(status, 201)
        return body["score_id"]

    def upload(self, sid, data, chunk=None):
        if chunk is None:
            status, body = self.request(
                "PUT", "/v1/scores/%s/stream" % sid, data=data,
                headers={"Content-Type": "application/octet-stream"},
            )
            self.assertEqual(status, 200, body)
            return body
        last = None
        for i in range(0, len(data), chunk):
            status, last = self.request(
                "PUT", "/v1/scores/%s/stream" % sid, data=data[i:i + chunk],
            )
            self.assertEqual(status, 200, last)
        return last

    def finish(self, sid):
        status, body = self.request("POST", "/v1/scores/%s/finish" % sid)
        return status, body

    def play(self, sid, measure_no, mode=None):
        payload = {"measure": measure_no}
        if mode:
            payload["mode"] = mode
        return self.request(
            "POST", "/v1/scores/%s/transport/play" % sid,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )


class ServiceTests(ServerTestCase):
    def test_measure_playable_as_soon_as_it_closes(self):
        sid = self.new_score()
        data = load("eight.xml")
        # Send one byte at a time; stop right after the 1st </measure>.
        first_end = data.index(b"</measure>") + len(b"</measure>")
        self.upload(sid, data[:first_end], chunk=1)
        status, body = self.request("GET", "/v1/scores/%s/status" % sid)
        self.assertEqual(body["state"], "receiving")
        self.assertEqual(body["measures_ready"], 1)
        status, body = self.request("GET", "/v1/scores/%s/measures/1" % sid)
        self.assertEqual(status, 200)
        self.assertEqual(body["duration"], 8)
        self.assertEqual([(e["type"], e["midi"], e["time"]) for e in body["events"]],
                         [("key_down", 60, 0), ("key_up", 60, 4),
                          ("key_down", 62, 4), ("key_up", 62, 8)])
        status, body = self.play(sid, 1)
        self.assertEqual(status, 200)
        # Measure 2 is not there yet -> wait, without disturbing playback.
        status, body = self.play(sid, 2)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "measure_not_ready")
        status, state = self.request("GET", "/v1/scores/%s/transport" % sid)
        self.assertEqual(state["position"], 1)

    def test_byte_by_byte_equals_whole_upload(self):
        scenarios = {}
        for label, chunk in (("whole", None), ("bytes", 1), ("odd", 13)):
            sid = self.new_score()
            self.upload(sid, load("eight.xml"), chunk=chunk)
            self.finish(sid)
            _, listing = self.request("GET", "/v1/scores/%s/measures?limit=1000" % sid)
            details = []
            for m in listing["measures"]:
                _, d = self.request("GET", "/v1/scores/%s/measures/%d" % (sid, m["measure"]))
                details.append((d["duration"], d["events"]))
            scenarios[label] = (listing["measures"], details)
        self.assertEqual(scenarios["whole"], scenarios["bytes"])
        self.assertEqual(scenarios["whole"], scenarios["odd"])

    def test_invalid_encoding_keeps_closed_measures(self):
        sid = self.new_score()
        good = load("eight.xml")
        prefix = good[: good.index(b"</measure>") + 10]
        self.upload(sid, prefix)
        status, body = self.request(
            "PUT", "/v1/scores/%s/stream" % sid,
            data=b'<measure number="2"><note>\xff\xfe</note>',
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_encoding")
        status, body = self.finish(sid)
        self.assertEqual(status, 422)
        status, body = self.request("GET", "/v1/scores/%s/status" % sid)
        self.assertEqual(body["state"], "error")
        self.assertEqual(body["error"]["code"], "invalid_encoding")
        self.assertGreaterEqual(body["measures_ready"], 1)
        status, _ = self.play(sid, 1)
        self.assertEqual(status, 200)

    def test_truncated_stream_keeps_closed_measures(self):
        sid = self.new_score()
        self.upload(sid, load("eight_truncated.xml"), chunk=1)
        status, body = self.finish(sid)
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "truncated")
        self.assertEqual(body["measures_ready"], 8)
        for n in range(1, 9):
            status, _ = self.play(sid, n)
            self.assertEqual(status, 200, n)
        status, _ = self.play(sid, 9)
        self.assertEqual(status, 409)

    def test_xml_error_keeps_closed_measures(self):
        sid = self.new_score()
        good = load("eight.xml")
        prefix = good[: good.index(b"</measure>") + len(b"</measure>")]
        self.upload(sid, prefix)
        # A genuinely mismatched end tag fails the request immediately.
        status, body = self.request(
            "PUT", "/v1/scores/%s/stream" % sid, data=b"</not-the-part>"
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "xml_error")
        self.assertEqual(body["measures_ready"], 1)
        status, _ = self.play(sid, 1)
        self.assertEqual(status, 200)

    def test_sequential_playback_keeps_tie(self):
        sid = self.new_score()
        self.upload(sid, load("eight.xml"))
        self.finish(sid)
        _, first = self.play(sid, 7)
        # Measure 7: E5 struck twice (touching, no tie between them) and the
        # second one ties into measure 8.  So it is pressed, released at 2,
        # pressed again, and stays down at the barline.
        e5 = [(e["type"], e["time"], e["reason"]) for e in first["events"] if e["midi"] == 76]
        self.assertEqual(
            e5,
            [
                ("key_down", 0, "note"),
                ("key_up", 2, "note_end"),
                ("key_down", 2, "note"),
            ],
        )
        _, second = self.play(sid, 8)
        # Measure 8 opens with a tie-stop: no re-press, release at its end.
        e5_next = [(e["type"], e["midi"]) for e in second["events"] if e["midi"] == 76]
        self.assertEqual(e5_next, [("key_up", 76)])
        _, stop = self.request("POST", "/v1/scores/%s/transport/stop" % sid, data=b"")
        self.assertEqual(stop["state"]["held_keys"], [])

    def test_jump_releases_held_keys(self):
        sid = self.new_score()
        self.upload(sid, load("eight.xml"))
        self.finish(sid)
        self.play(sid, 7)  # leaves E5 (76) held
        _, state = self.request("GET", "/v1/scores/%s/transport" % sid)
        self.assertEqual(state["held_keys"], [76])
        status, jumped = self.play(sid, 1)
        self.assertEqual(status, 200)
        self.assertEqual(jumped["events"][0]["type"], "key_up")
        self.assertEqual(jumped["events"][0]["midi"], 76)
        self.assertEqual(jumped["events"][0]["reason"], "seek")

    def test_replay_and_stop_release(self):
        sid = self.new_score()
        self.upload(sid, load("eight.xml"))
        self.finish(sid)
        self.play(sid, 7)
        _, replay = self.play(sid, 7, "replay")
        self.assertEqual((replay["events"][0]["type"], replay["events"][0]["reason"]),
                         ("key_up", "replay"))
        self.play(sid, 7)
        _, stopped = self.request("POST", "/v1/scores/%s/transport/stop" % sid, data=b"")
        self.assertEqual([(e["type"], e["midi"]) for e in stopped["events"]],
                         [("key_up", 76)])
        self.assertEqual(stopped["state"]["held_keys"], [])

    def test_clean_upload_and_delete(self):
        sid = self.new_score()
        self.upload(sid, load("eight.xml"))
        status, body = self.finish(sid)
        self.assertEqual(status, 200)
        self.assertEqual(body["measures_ready"], 8)
        status, body = self.request("DELETE", "/v1/scores/%s" % sid)
        self.assertEqual(status, 200)
        status, _ = self.request("GET", "/v1/scores/%s/status" % sid)
        self.assertEqual(status, 404)

    def test_chunked_transfer_upload(self):
        """A single chunked request must behave like any other chunking."""
        sid = self.new_score()
        data = load("eight.xml")
        body = b"".join(
            b"%x\r\n" % len(piece) + piece + b"\r\n"
            for piece in (data[i:i + 11] for i in range(0, len(data), 11))
        ) + b"0\r\n\r\n"
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            request = (
                "PUT /v1/scores/%s/stream?final=1 HTTP/1.1\r\n"
                "Host: localhost\r\nTransfer-Encoding: chunked\r\n"
                "Connection: close\r\n\r\n" % sid
            ).encode("ascii") + body
            sock.sendall(request)
            response = b""
            while True:
                piece = sock.recv(4096)
                if not piece:
                    break
                response += piece
        finally:
            sock.close()
        head, _, payload = response.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 200"), head)
        parsed = json.loads(payload)
        self.assertEqual(parsed["measures_ready"], 8)
        status, _ = self.play(sid, 8)
        self.assertEqual(status, 200)

    def test_measure_listing_is_paginated(self):
        sid = self.new_score()
        self.upload(sid, load("eight.xml"))
        self.finish(sid)
        _, page = self.request("GET", "/v1/scores/%s/measures?limit=3" % sid)
        self.assertEqual(len(page["measures"]), 3)
        self.assertEqual([m["measure"] for m in page["measures"]], [1, 2, 3])
        self.assertEqual(page["next"], 4)
        _, page = self.request("GET", "/v1/scores/%s/measures?start=4&limit=3" % sid)
        self.assertEqual([m["measure"] for m in page["measures"]], [4, 5, 6])


# ---------------------------------------------------------------------------
# Follow-along
# ---------------------------------------------------------------------------

# The score fixture's key-down groups, in order (measure, time, keys):
#   1:0 [60]  1:4 [62]  2:0 [64]  2:4 [65]  3:0 [64]  3:4 [67]
#   4:0 [69]  4:4 [69]  5:0 [71]  5:4 [72]  6:0 [48,72] 6:4 [74]
#   7:0 [52,76] 7:2 [76] 8:0 [55]
# Note 76 occurs once and 69 twice, so the fixture exercises both unique and
# non-unique landings.


class FollowScannerTests(unittest.TestCase):
    def scan(self, data, chunk=0):
        from app.follow import FollowParser, keys_key

        groups = []
        parser = FollowParser(lambda keys: groups.append(keys_key(keys)))
        if chunk <= 0:
            parser.feed(data)
        else:
            for i in range(0, len(data), chunk):
                parser.feed(data[i:i + chunk])
        parser.finish()
        return groups

    def test_any_chunking_gives_the_same_groups(self):
        data = b'[[60, 64], [62], [48,72]]'
        baseline = self.scan(data)
        self.assertEqual(baseline, ["60,64", "62", "48,72"])
        for chunk in (1, 2, 3, 5, 7, len(data)):
            self.assertEqual(self.scan(data, chunk), baseline, chunk)

    def test_group_complete_before_the_array_ends(self):
        from app.follow import FollowParser

        groups = []
        parser = FollowParser(lambda keys: groups.append(list(keys)))
        parser.feed(b'[[60]')
        self.assertEqual(groups, [[60]])  # emitted as soon as ] is consumed
        parser.feed(b',[62]]')
        self.assertEqual(groups, [[60], [62]])
        self.assertTrue(parser.complete)

    def test_invalid_input_is_rejected_with_its_group(self):
        from app.follow import FollowError

        cases = [
            (b"[[60,60]]", "invalid_group", 1),
            (b"[[]]", "invalid_group", 1),
            (b"[[128]]", "invalid_key", 1),
            (b"[[-1]]", "invalid_key", 1),
            (b"[[1.5]]", "invalid_key", 1),
            (b"[[true]]", "invalid_group", 1),
            (b"[60]", "bad_json", 1),
            (b"[[60]] x", "bad_json", 2),
            (b"[[60] [62]]", "bad_json", 2),
            (b"[[60],[62]", "truncated", 3),
        ]
        for data, code, group in cases:
            parser = None
            with self.assertRaises(FollowError) as ctx:
                from app.follow import FollowParser

                parser = FollowParser(lambda keys: None)
                parser.feed(data)
                parser.finish()
            self.assertEqual(ctx.exception.code, code, data)
            self.assertEqual(ctx.exception.group, group, data)

    def test_invalid_utf8(self):
        from app.follow import FollowError, FollowParser

        parser = FollowParser(lambda keys: None)
        with self.assertRaises(FollowError) as ctx:
            parser.feed(b'[[60],[6\xff]]')
        self.assertEqual(ctx.exception.code, "invalid_encoding")

    def test_split_multibyte_character_is_decoded_not_misread(self):
        from app.follow import FollowError, FollowParser

        parser = FollowParser(lambda keys: None)
        data = "[[60]]　".encode("utf-8")  # U+3000, three bytes
        parser.feed(data[:-1])
        with self.assertRaises(FollowError) as ctx:
            parser.feed(data[-1:])  # the character completes here
        # Decoded cleanly, then rejected as JSON - never an encoding error.
        self.assertEqual(ctx.exception.code, "bad_json")


class FollowServiceTests(ServerTestCase):
    def ready_score(self):
        sid = self.new_score()
        self.upload(sid, load("eight.xml"))
        self.finish(sid)
        return sid

    def follow(self, sid, data=None, final=False):
        path = "/v1/scores/%s/follow" % sid
        if final:
            path += "?final=1"
        return self.request("PUT", path, data=data or b"")

    def follow_get(self, sid):
        return self.request("GET", "/v1/scores/%s/follow" % sid)

    def correct(self, sid, group, keys):
        return self.request(
            "PUT",
            "/v1/scores/%s/follow/groups/%d" % (sid, group),
            data=json.dumps(keys).encode(),
            headers={"Content-Type": "application/json"},
        )

    def test_follow_requires_a_finished_score(self):
        sid = self.new_score()
        status, body = self.follow(sid, b"[[60]]")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "score_not_ready")

    def test_start_from_the_middle_of_a_measure(self):
        sid = self.ready_score()
        status, body = self.follow(sid, b"[[76]]")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "matched")
        self.assertEqual((body["measure"], body["time"]), (7, 2))
        self.assertEqual(body["groups_received"], 1)

    def test_measure_and_time_are_the_only_landing(self):
        sid = self.ready_score()
        status, body = self.follow(sid, b"[[60]")
        self.assertEqual((body["measure"], body["time"]), (1, 0))
        status, body = self.follow(sid, b",[62]]")
        self.assertEqual((body["measure"], body["time"]), (1, 4))
        self.assertEqual(body["groups_received"], 2)

    def test_more_than_one_landing_reports_no_position(self):
        sid = self.ready_score()
        # 69 occurs at 4:0 and 4:4.
        status, body = self.follow(sid, b"[[69]")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "ambiguous")
        self.assertEqual(body["candidates"], 2)
        self.assertNotIn("measure", body)
        self.assertNotIn("time", body)
        status, body = self.follow(sid, b",[69]]")
        self.assertEqual(body["state"], "matched")
        self.assertEqual((body["measure"], body["time"]), (4, 4))

    def test_one_score_group_may_be_missed(self):
        sid = self.ready_score()
        status, body = self.follow(sid, b"[[69],[71]]")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "matched")
        self.assertEqual((body["measure"], body["time"]), (5, 0))

    def test_two_missed_groups_are_a_mismatch(self):
        sid = self.ready_score()
        status, body = self.follow(sid, b"[[69],[71],[74]]")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "mismatch")
        self.assertEqual(body["first_mismatch_group"], 3)

    def test_mismatch_is_reported_and_receiving_continues(self):
        sid = self.ready_score()
        status, body = self.follow(sid, b"[[60]")
        self.assertEqual(body["state"], "matched")
        status, body = self.follow(sid, b",[70]")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "mismatch")
        self.assertEqual(body["groups_received"], 2)
        self.assertEqual(body["first_mismatch_group"], 2)
        # Still receiving: the next group is accepted, and the run that
        # started at the still-correct group 1 is not resurrected.
        status, body = self.follow(sid, b",[62]]")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["groups_received"], 3)
        self.assertEqual(body["state"], "mismatch")
        self.assertEqual(body["first_mismatch_group"], 2)

    def test_teacher_correction_replays_every_stored_group(self):
        sid = self.ready_score()
        self.follow(sid, b"[[60],[70],[62]]")
        _, body = self.follow_get(sid)
        self.assertEqual(body["first_mismatch_group"], 2)
        # Fixing only group 2 is not enough: group 3 is wrong as well.
        status, body = self.correct(sid, 2, [62])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "mismatch")
        self.assertEqual(body["first_mismatch_group"], 3)
        # Fixing the later group re-aligns everything after it.
        status, body = self.correct(sid, 3, [64])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "matched")
        self.assertEqual((body["measure"], body["time"]), (2, 0))
        # Re-writing an already-correct group changes nothing.
        status, body = self.correct(sid, 1, [60])
        self.assertEqual(status, 200, body)
        self.assertEqual((body["measure"], body["time"]), (2, 0))

    def test_correction_body_forms_and_validation(self):
        sid = self.ready_score()
        self.follow(sid, b"[[60],[70]]")
        status, body = self.correct(sid, 2, [64])
        self.assertEqual(status, 200, body)
        self.assertEqual((body["measure"], body["time"]), (2, 0))
        status, body = self.request(
            "PUT", "/v1/scores/%s/follow/groups/2" % sid,
            data=b'{"keys": [62], "revision": 3}',
        )
        self.assertEqual(status, 200, body)
        self.assertEqual((body["measure"], body["time"]), (1, 4))
        for bad in (b"[65,65]", b"[]", b"[128]", b'{"keys": "x"}', b"not json"):
            status, body = self.request(
                "PUT", "/v1/scores/%s/follow/groups/2" % sid, data=bad
            )
            self.assertEqual(status, 422, bad)
            self.assertIn(body["error"]["code"], ("invalid_group", "invalid_key", "bad_json"))
        status, body = self.correct(sid, 9, [60])
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "group_not_found")

    def test_correction_can_conflict_and_be_retried(self):
        sid = self.ready_score()
        _, body = self.follow(sid, b"[[60],[70]]")
        revision = body["revision"]
        status, body = self.request(
            "PUT", "/v1/scores/%s/follow/groups/2" % sid,
            data=json.dumps({"keys": [62], "revision": revision}).encode(),
        )
        self.assertEqual(status, 200, body)
        # The stream moved on: a correction based on the old view is refused.
        status, body = self.request(
            "PUT", "/v1/scores/%s/follow/groups/2" % sid,
            data=json.dumps({"keys": [64], "revision": revision}).encode(),
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "conflict")

    def test_byte_chunked_follow_equals_whole(self):
        data = b'[[69],[69],[71],[48,72]]'
        results = []
        for chunk in (None, 1, 3):
            sid = self.ready_score()
            if chunk is None:
                status, body = self.follow(sid, data)
            else:
                body = None
                for i in range(0, len(data), chunk):
                    status, body = self.follow(sid, data[i:i + chunk])
                    self.assertEqual(status, 200, body)
            status, body = self.request("POST", "/v1/scores/%s/follow/finish" % sid)
            self.assertEqual(status, 200, body)
            self.assertTrue(body["complete"])
            results.append(body)
        simplified = [
            (r["state"], r["groups_received"], r.get("measure"), r.get("time"))
            for r in results
        ]
        self.assertEqual(simplified[0], simplified[1])
        self.assertEqual(simplified[0], simplified[2])
        self.assertEqual(simplified[0], ("matched", 4, 6, 0))

    def test_error_stops_receiving_but_keeps_the_last_location(self):
        sid = self.ready_score()
        status, body = self.follow(sid, b"[[69],[69]")
        self.assertEqual(status, 200, body)
        self.assertEqual((body["measure"], body["time"]), (4, 4))
        status, body = self.follow(sid, b",[abc]]")
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_group")
        self.assertEqual(body["error"]["group"], 3)
        self.assertEqual(body["follow"]["state"], "matched")
        self.assertEqual(body["follow"]["measure"], 4)
        # Sticky: nothing more is accepted, the old answer stays available.
        status, body = self.follow(sid, b",[71]]")
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_group")
        status, body = self.request("POST", "/v1/scores/%s/follow/finish" % sid)
        self.assertEqual(status, 422)
        status, body = self.follow_get(sid)
        self.assertEqual(status, 200)
        self.assertEqual(body["groups_received"], 2)
        self.assertEqual((body["measure"], body["time"]), (4, 4))

    def test_incomplete_array_at_finish_keeps_the_location(self):
        sid = self.ready_score()
        self.follow(sid, b"[[76],[55]")
        status, body = self.request("POST", "/v1/scores/%s/follow/finish" % sid)
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "truncated")
        self.assertEqual(body["groups_received"], 2)
        self.assertEqual((body["measure"], body["time"]), (8, 0))

    def test_invalid_utf8_stops_receiving(self):
        sid = self.ready_score()
        status, body = self.follow(sid, b"[[60]]")
        self.assertEqual(status, 200)
        status, body = self.follow(sid, b",[[\xff]]")
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_encoding")
        self.assertEqual(body["follow"]["groups_received"], 1)

    def test_follow_leaves_the_transport_alone(self):
        sid = self.ready_score()
        self.play(sid, 7)
        _, before = self.request("GET", "/v1/scores/%s/transport" % sid)
        self.follow(sid, b"[[60],[62],[64]]")
        self.follow(sid, b",[99]")
        self.correct(sid, 3, [64])
        _, after = self.request("GET", "/v1/scores/%s/transport" % sid)
        self.assertEqual(after, before)

    def test_transport_does_not_change_following(self):
        sid = self.ready_score()
        self.follow(sid, b"[[76]]")
        self.play(sid, 1)
        self.play(sid, 8)
        _, body = self.follow_get(sid)
        self.assertEqual((body["measure"], body["time"]), (7, 2))



if __name__ == "__main__":
    unittest.main()
