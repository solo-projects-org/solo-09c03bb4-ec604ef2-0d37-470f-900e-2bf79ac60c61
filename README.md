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
| `PUT` | `/v1/scores/{id}/follow` | Append follow-along JSON bytes. Add `?final=1` to close the array |
| `POST` | `/v1/scores/{id}/follow/finish` | Mark the follow-along JSON array complete (no body) |
| `GET` | `/v1/scores/{id}/follow` | Groups received and the score location |
| `PUT` | `/v1/scores/{id}/follow/groups/{n}` | Correct the keys of received group `n` |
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

### Follow-along

A student may start anywhere in the score, so the play request cannot tell
the page-turner where they are.  The transcription model streams the pressed
keys instead: a UTF‑8 JSON array of **groups**, each group the array of MIDI
key numbers pressed at the same instant.  Groups are non-empty, contain no
duplicate key, and arrive in order.

```bash
curl -XPUT --data-binary '[[69],[69],[71],[48,72]]' \
     'localhost:8000/v1/scores/$id/follow?final=1'
```

```json
{
  "score_id": "…",
  "state": "matched",
  "groups_received": 4,
  "next_group": 5,
  "candidates": 1,
  "measure": 6,
  "time": 0,
  "score_group": 11,
  "score_group_count": 15,
  "score_complete": true,
  "complete": true,
  "revision": 4
}
```

(The example uses the `eight.xml` fixture: its measure 6 begins with the
chord-like group `[48, 72]`, i.e. two keys struck at once.)

Score groups are the score's own key-down instants, rendered legato from the
beginning; a group is the set of keys struck together.  Matching is a small
dynamic program over score positions, so its cost does not depend on how many
groups have been received.

* The student may start at **any** score group.
* From there, groups must equal consecutive score groups one for one.
* **At most one score group may be missed** in the whole performance.
* Anything received before a group can anchor a plausible start is ignored.

`state` is one of:

| state | meaning |
| --- | --- |
| `empty` | no group has arrived yet (`awaiting_group` is the next one) |
| `matched` | exactly one landing: `measure` (1-based) and `time` (divisions) |
| `ambiguous` | several landings fit (`candidates`); no position is returned |
| `mismatch` | no alignment survives: `first_mismatch_group` is the culprit |

`groups_received` is the number of groups stored; `next_group` is the number
the next group will get.  Receiving continues after a mismatch.

The response to a `PUT` is the location *after* the groups in that request.
Bytes may be split anywhere (inside a multi-byte character too), and any
chunking gives the same locations and the same errors.

#### Corrections

A teacher can replace the keys of any group already received:

```bash
curl -XPUT -H 'Content-Type: application/json' \
     -d '[71]' localhost:8000/v1/scores/$id/follow/groups/3
```

The body is `[...]`, `{"keys": [...]}` or `{"keys": [...], "revision": n}`.
Every stored group — including those received after a mismatch — is
re-aligned, and the response is the new location.  With `revision` (the value
`GET /follow` returned) the update is conditional: if a group was appended or
another correction landed meanwhile, the request answers **409 `conflict`**
and can be retried against the fresh state.  Without it the correction simply
wins.  A correction never blocks an upload in progress: groups are stored one
at a time under one lock, and a partially transmitted group resumes normally.

#### Errors

Encoding problems, malformed JSON, bad key numbers (not integers in `0..127`,
duplicates, empty groups) and an array left open at `finish` answer **422**
and stop receiving.  The response still carries the location computed from
the groups that arrived before the error:

```json
{
  "error": {"code": "invalid_group", "message": "…", "group": 3},
  "follow": {"state": "matched", "groups_received": 2, "measure": 4, "time": 4, …}
}
```

The last location also stays available from `GET /follow` and stays
correctable.  Group numbers in errors count from 1.

Following never touches the transport: the audition position and held keys
are exactly as playback left them.  `POST /transport/*` likewise does not
disturb the follow-along state.

Follow data lives in the same per-score SQLite file as the measures; only the
group in flight and the current alignment are held in memory, so with fixed
chunk sizes resident memory does not grow with the score or the performance.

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
and only one measure is held in memory while parsing.  Follow-along input,
the score's key-down groups and the alignment frontier live in the same
database; only the group currently being parsed is buffered.  With fixed
chunk and measure sizes, resident memory does not grow with the number of
measures or received groups (20 000 measures processed with ≈2.7 MB of
additional RSS in testing).

## Docker

```bash
docker compose up --build          # port 8000 (override with AUDITION_PORT)
docker compose down -v             # also drop the score database volume
```

The image runs as an unprivileged user and exposes a `HEALTHCHECK` against
`/healthz`.
