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
the Sprite, or how fast anything is. Those are live checks, listed in [CLAIMS.md](CLAIMS.md) as VERIFIED-LIVE with
their date and evidence, or as pending with the reason.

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

**The family's edits in Box are made by the operator.** A real family would open their Box folder, write a
`Home:` line into `family.md` and tick yes or no in `review.md`. The Hallorans cannot, so the operator did it for
them, acting as that fictional family: the `Home: Stroudsburg, Pennsylvania` line and the ticks were uploaded as new
file versions through the Box API, from the same Box account Ibid's connector uses. Ibid read them back on its next
sync exactly as it reads a real family's edit: the `Home:` line gave the weather footnote its town, a yes merged
June's Thanksgiving telling into Walt's story, and the family's answer kept June's story about her sister Ruth in
`Held for review/`. What Ibid did with each edit is real; who made the edit is simulated.

**The rest is real.** Jev makes the decisions, Pinecone holds the memory, the research hits the real sources
(ERA5, BLS CPI-U, the web through Apify), and the chapters and `Book.pdf` go to a real Box folder, shared publicly
for viewing and download at [app.box.com/s/spcu0k9yaat8bhsr5fa4fyyg2aveuhny](https://app.box.com/s/spcu0k9yaat8bhsr5fa4fyyg2aveuhny).
The book's title page and the family's API record carry the label "Fictional demo family — every person and line
is invented; dates, weather and prices are real records".

The demo runs six conversations in order, on suggested Sunday dates from 25 October to 29 November 2026: Walt on
the flood of 1955, Walt on Thanksgiving 1971, June on how they met (and, in passing, Thanksgiving 1971), Walt
retelling the flood, Gene on the flood, and June on a hard winter she rarely talks about. Whatever Ibid decides about
them (merged or asked, held or published, which footnotes) is its live output, not a script; the results are at
[ibid-b64qv.sprites.app/family/hallorans](https://ibid-b64qv.sprites.app/family/hallorans).

**The demo video.** The demo video's caller is a synthetic test voice; the agent, the Sprite and the pipeline are
real.

**The eval sets** (`eval/retell/dataset.jsonl`, `eval/footnotes/dataset.jsonl`) are separate from the demo: synthetic
tellings by fictional narrators about real background events, with sources per row ([eval/DATASETS.md](eval/DATASETS.md)).

## 3. In production

The live deployment is [ibid-b64qv.sprites.app](https://ibid-b64qv.sprites.app).

Real and checked live on 29 November 2026: Ibid's brain on the Sprite, every connector through the Sprites gateway
(Ollama Cloud, TypeSafe Jev, Pinecone, Box, Apify, ElevenLabs, the Fly Machines custom API), Open-Meteo, Sprite
checkpoints, the hourly waker Machine (`ibid-prod-waker`), and signed browser sessions from the ElevenLabs agent,
which runs with authentication on. Guests who talk to it from the browser are real people, told at the start that
the call is recorded and may appear on a public page and in a public book; they are filed only under the public
guestbook family.

Built but not live: phone calls. The code imports a Twilio number into ElevenLabs, places the weekly outbound calls
and recognises callers by number, all tested with mocks, but this deployment has no phone number (a Twilio trial
account without a verified caller ID). A full spoken browser call on the production Sprite is still pending.

Blocked: loc.gov answers scripted requests with a challenge page, so newspaper claims fall back to reading its search
page through Apify, which can only give a context footnote.

Not present in production: no fakes, no simulated narrators outside the Halloran family, no hard-coded footnotes
or decisions. The only hand-made inputs are the fictional family's Box edits, described above.

Not built yet: newspaper page images, a one-time-code phone check, and self-serve deletion. See the honest limits in
the [README](README.md#honest-limits).
