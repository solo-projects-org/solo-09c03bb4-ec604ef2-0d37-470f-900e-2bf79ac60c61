# MusicXML audition service

A small HTTP service that lets a player audition a score measure by measure
while it is still being uploaded.  Feed it UTF‑8 MusicXML (`score-partwise`,
one part, fixed `divisions`) in arbitrary chunks; each measure becomes
playable the instant its closing `</measure>` tag is consumed — no need to
wait for the whole score.

The service returns **key-down / key-up events** (MIDI key number and an
in-measure time in the same unit as the measure `duration`, i.e. MusicXML
divisions) rather than audio.  A client drives a synth or sampler with them.

No third-party packages are used: Python's standard library provides XML
tokenising, SQLite storage and the HTTP server.

## Quick start

```bash
docker compose up --build
# service on http://localhost:8000
curl -s localhost:8000/healthz
```

Or run it directly:

```bash
python3 -m app.server --host 0.0.0.0 --port 8000
python3 -m unittest discover -s tests -v   # tests
```

## API

All endpoints are JSON.  Paths are versioned under `/v1`.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/v1/scores` | Start an upload → `{score_id, stream_url, finish_url}` |
| `PUT` | `/v1/scores/{id}/stream` | Append raw bytes. Add `?final=1` to finish in the same request |
| `POST` | `/v1/scores/{id}/finish` | Mark the byte stream complete (no body) |
| `GET` | `/v1/scores/{id}/status` | `state`, `measures_ready`, `declared_measures`, `error` |
| `GET` | `/v1/scores/{id}/measures?start=1&limit=100` | Closed measures (paginated, thin) |
| `GET` | `/v1/scores/{id}/measures/{n}` | One closed measure with fresh events |
| `POST` | `/v1/scores/{id}/transport/play` | `{measure: n, mode?: ...}` → events |
| `POST` | `/v1/scores/{id}/transport/stop` | Release everything held |
| `GET` | `/v1/scores/{id}/transport` | `position` and `held_keys` |
| `DELETE` | `/v1/scores/{id}` | Forget the score and its data |

Measures are addressed by their **1-based position** in the score.

### Uploading

Send the bytes however you like: one big request, fixed-size chunks, chunks
that split a multi-byte UTF‑8 character, or HTTP `Transfer-Encoding:
chunked`.  The parsed result is identical in every case.  Bytes must be valid
UTF‑8; the XML declaration cannot override that.

A measure is playable as soon as it closes, even while the rest of the score
is still in flight:

```bash
id=$(curl -s -XPOST localhost:8000/v1/scores | jq -r .score_id)
curl -XPUT --data-binary @fixtures/eight.xml localhost:8000/v1/scores/$id/stream
curl -s localhost:8000/v1/scores/$id/measures/8 | jq
curl -s -XPOST localhost:8000/v1/scores/$id/transport/play \
     -H 'Content-Type: application/json' -d '{"measure": 8}' | jq
```

### Event shape

```json
{
  "score_id": "…",
  "measure": 8,
  "duration": 8,
  "divisions": 4,
  "events": [
    {"type": "key_down", "action": "press",   "midi": 55, "key": 55, "time": 0, "measure": 8, "reason": "note", "voices": ["2"]},
    {"type": "key_up",   "action": "release", "midi": 55, "key": 55, "time": 8, "measure": 8, "reason": "note_end", "voices": ["2"]}
  ]
}
```

`time` is in the same unit as `duration` (divisions).  Events are ordered by
time; at the same instant releases precede presses.

### Playback modes

`POST /transport/play` accepts `mode`:

| mode | behaviour |
| --- | --- |
| `auto` (default) | Directly after the previous measure → legato; same measure → replay; otherwise → jump |
| `start` / `seek` | Start from silence. Held keys are released first; a note sustaining across the barline is pressed afresh |
| `continue` / `next` | Legato if this measure directly follows the last one; ties survive; otherwise degrades to a seek |
| `replay` | Replay, releasing held keys first |

Requesting a measure that has not been received returns **409
`measure_not_ready`** and never changes transport state, so asking for the
next measure early cannot interrupt the current playback.

### Event rules

* **Overlapping same key** — pressed once; released only when the last note
  on that key ends.
* **Touching same key** (one ends where the next starts) — re-articulated,
  unless playback is contiguous and the same voice carries a tie across the
  barline, in which case the key stays down.
* **Jump, replay, stop** — everything still held is released first.
* **Starting mid-sustain** — a tied-into note is re-pressed at the start.

`reason` on a release explains it: `note_end`, `tie_ended` (a tie ran out at
the barline), `seek`, `replay`, `stop`.

### Errors

Malformed input never discards already-closed measures; they remain listable
and playable, and `GET /status` reports the error.  Error responses are HTTP
`422` with `{error: {code, message}, measures_ready}`.

| code | meaning |
| --- | --- |
| `invalid_encoding` | bytes are not valid UTF‑8 |
| `xml_error` | malformed XML / mismatched tags |
| `truncated` | the stream ended before the document completed |
| `not_score_partwise`, `not_score` | not a single-part `score-partwise` score |
| `multiple_parts` | more than one `<part>` |
| `divisions_changed`, `missing_divisions`, `invalid_divisions` | `divisions` not fixed/valid |
| `unsupported_chord`, `unsupported_note`, `unsupported_backup`, `unsupported_voice` | outside the supported subset |
| `unequal_voices` | the two voices after `<backup>` differ in length |
| `invalid_note`, `invalid_measure`, `empty_measure` | inconsistent measure content |
| `measure_too_large`, `token_too_large` | a single measure/token exceeds the size cap |

### Resource use

Measures are written to a per-score SQLite database (WAL, ~2 MiB page cache)
and only one measure is held in memory while parsing.  With fixed chunk and
measure sizes, resident memory does not grow with the number of measures
(20 000 measures processed with ≈2.7 MB of additional RSS in testing).

## Docker

```bash
docker compose up --build          # port 8000 (override with AUDITION_PORT)
docker compose down -v             # also drop the score database volume
```

The image runs as an unprivileged user and exposes a `HEALTHCHECK` against
`/healthz`.
