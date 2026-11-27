# Real and simulated

Where the line sits between what Ibid really does and what is faked, simulated or invented, in three places: the
test suite, the demo family, and production.

## 1. In the tests

`uv run pytest -q` runs with no network and no keys. Every provider is replaced, for one of two reasons: the suite
must run anywhere for free, and decision thresholds have to be tested at their exact edges (p = 0.50, 0.85), which a
live model cannot be made to produce on demand.

| Real service | Replaced by | What the fake does |
|---|---|---|
| Sprites gateway | `respx` routes on `api.sprites.dev/v1/gateway/<provider>/<connection>/…` | checks the URL, that no `Authorization` header is sent, and maps 401, 403, 5xx and timeouts to typed errors (`tests/test_gateway.py`) |
| Ollama Cloud | `FakeOllama` (`tests/fakes.py`); `respx` for the HTTP shape (`tests/test_ollama.py`) | scripted replies, JSON outputs, streamed chunks, stalls and error chunks for the voice bounds |
| TypeSafe Jev | `FakeJev`; `respx` in `tests/test_jev.py` | answers with the p, label or probabilities a test sets, and writes real `decisions` rows; a test checks its request matches the real client's shape (`tests/test_fakes.py`) |
| Pinecone | `FakePinecone`; `respx` in `tests/test_pinecone.py` | in-memory records per namespace, scored hits |
| Box | `FakeBox`; `respx` in `tests/test_box.py` | in-memory folders and files with sha1 and a fresh etag per version, `If-Match` conflicts, 409 on a name clash, files "edited by a person" between syncs |
| Apify | `FakeApify`; `respx` in `tests/test_apify.py` | the dataset items a test configures, failed and timed-out runs |
| ElevenLabs | `FakeElevenLabs`; `respx` in `tests/test_elevenlabs.py` | conversations, transcripts, audio, outbound calls that succeed, are refused, or fail after sending |
| Fly Machines | `FakeFly`; `respx` in `tests/test_flymachines.py` | app and Machine creation, an existing waker to update |
| The Sprite's local API | a missing socket, or an in-memory transport (`tests/test_sprite.py`); `CheckpointRecorder` | checkpoints and keep-awake tasks recorded instead of made |
| Open-Meteo, loc.gov | `respx` with recorded response shapes (`tests/test_sources.py`) | the Stroudsburg geocode and ERA5 days, empty days, a Cloudflare challenge page, HTML where JSON was expected |
| The clock | `FakeClock` | fixed time that tests advance, for schedules, token expiry and retries |

What is **real** in the tests: SQLite (a fresh database file per test), the HMAC call and guest tokens, the job
queue and the worker loop, the FastAPI app (driven in-process), Server-Sent Events, the word guard, chapter
Markdown, Typst compiling real PDFs, the bundled BLS CPI-U table, and the `review.md` / `family.md` /
`questions.md` parsers.

What the tests **cannot** show: that a live model returns sensible probabilities, that ElevenLabs actually calls
the Sprite, or how fast anything is. Those are live checks, listed in [CLAIMS.md](CLAIMS.md) as VERIFIED-LIVE
(pending).

## 2. The demo family

**The Hallorans are fictional.** Walt (b. 1944, grew up on Main Street in Stroudsburg, Pennsylvania), his wife June
(b. 1947) and his brother Gene are invented, with every line of their fact sheet tagged in
[demo/halloran.yaml](demo/halloran.yaml):

- `real`: historical events and measured records (Hurricane Connie's rain on 13 August 1955 and Diane's on the
  18th, the calendar date of Thanksgiving 1971);
- `fictional`: their memories and family details;
- `derived`: computed from another fact (Gene's birth year).

Records the personas must never recite, such as the ERA5 figures, are kept on the sheet with `tell: false` so a
reader can see what the footnotes should find, while the simulated narrator never says it. A test refuses any
persona file containing an unsourced fact, a newspaper reference or a scan (`tests/test_demo.py`).

**The narrators are simulated, the agent is not.** `demo/simulate.py` has an Ollama model play one Halloran from
their sheet, in text, while Ibid's real brain answers with a narrator token Ibid signed, so recall, family questions
and steering work as on a real call. The topic hint goes only to the persona. Each transcript is saved labelled
`simulated narrator` and ingested with `ingest_transcript`, the same pipeline as a phone call from the story split
on, filed as a `sim:<ref>` call with direction `simulated`. No voice was ever recorded or synthesized for them.

**The rest is real.** Jev makes the decisions, Pinecone holds the memory, the research hits the real sources
(ERA5, BLS CPI-U, the web through Apify), and the chapters and `Book.pdf` go to a real Box folder,
`Ibid — The Hallorans (fictional demo)`. The book's title page and the family's API record carry the label
"Fictional demo family — every person and line is invented; dates, weather and prices are real records".

The demo runs five conversations in order, on suggested Sunday dates from 25 October to 22 November 2026: Walt on
the flood of 1955, Walt on Thanksgiving 1971, June on how they met (and, in passing, Thanksgiving 1971), Walt retelling
the flood, Gene on the flood. Whatever Ibid decides about them (merged or asked, which footnotes) is its live
output, not a script.

**The eval sets** (`eval/retell/dataset.jsonl`, `eval/footnotes/dataset.jsonl`) are separate from the demo: synthetic
tellings by fictional narrators about real background events, with sources per row ([eval/DATASETS.md](eval/DATASETS.md)).

## 3. In production

Real: phone calls through a Twilio number imported into ElevenLabs, browser calls through ElevenLabs signed
sessions, Ibid's brain on the Sprite, every connector (Ollama Cloud, TypeSafe Jev, Pinecone, Box, Apify, ElevenLabs,
Fly Machines), the public sources, Sprite checkpoints, and the hourly waker Machine. Guests who call the public
demo line are real people, told at the start that the call is recorded and may appear on a public page and in a
public book; they are filed only under the public guestbook family.

Not present in production: no fakes, no simulated narrators outside the Halloran family, no hard-coded footnotes
or decisions.

Not built yet: newspaper page images, a one-time-code phone check, and self-serve deletion. See the honest limits in
the [README](README.md#honest-limits).
