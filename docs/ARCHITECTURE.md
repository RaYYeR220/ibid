# Ibid architecture

Ibid is one Python application on one Fly.io Sprite. It has two processes, a web app and a worker, that share
one SQLite database and one data directory. Everything outside the Sprite is reached through Sprites Connectors,
except three free public sources (Open-Meteo, loc.gov and a bundled BLS table).

Diagram convention, as in the README: every arrow is built and covered by the offline test suite
(`uv run pytest -q`, providers mocked). A **solid** arrow has been seen working on the live deployment,
[ibid-b64qv.sprites.app](https://ibid-b64qv.sprites.app), on 29 November 2026. A **dotted** arrow has not been
seen working live: the phone line (this deployment has no phone number), and the spoken call itself, whose session
is issued live but which has not yet been recorded end to end on the production Sprite. Each live check and its
evidence is in [CLAIMS.md](../CLAIMS.md).

## 1. Components

```mermaid
flowchart TB
  subgraph sprite["Fly.io Sprite: /home/sprite/ibid, data in /data/ibid"]
    subgraph webp["web process (uvicorn :8080, the Sprite URL)"]
      llm["voice brain<br/>/llm/v1/chat/completions"]
      hooks["hooks<br/>/hooks/wake, /hooks/el-init"]
      api["read API and sessions<br/>/api/families, /api/stories,<br/>/api/ledger, /api/computer,<br/>/api/calls/live, /api/call/session"]
      admin["operator API<br/>/api/setup, /api/admin"]
      writer["writer thread<br/>(all web-side SQLite writes)"]
    end
    subgraph workerp["worker process"]
      queue["job loop<br/>ingest, research, chapter, book,<br/>boxsync, poll, outbound_call"]
    end
    db[("ibid.db (SQLite, WAL)")]
    files["calls/*.json, calls/*.mp3,<br/>chapters/ baselines, secrets.json"]
    sock["Sprite local API<br/>checkpoints, keep-awake tasks"]
  end
  llm --> writer
  hooks --> writer
  admin --> writer
  writer --> db
  api --> db
  queue --> db
  queue --> files
  queue --> sock
  api --> sock
```

| Module | Job |
|---|---|
| `ibid/gateway.py` | The only HTTP client for providers. Builds `https://api.sprites.dev/v1/gateway/<provider>/<connection>/<path>`, discovers connection ids from `/v1/gateway/list` (cached in SQLite), never sends an `Authorization` header, and logs every call (provider, method, path without query string, status, ms, family) to `gateway_log`. |
| `ibid/providers/*` | Thin clients per connector: `ollama`, `jev` (TypeSafe), `pinecone`, `box`, `apify`, `elevenlabs`, `flymachines`. |
| `ibid/sources/*` | Evidence lookups: `weather` (Open-Meteo geocoding + ERA5), `newspapers` (loc.gov, Apify fallback), `web` (Apify), `places` (Apify), `prices` (bundled BLS CPI-U). |
| `ibid/voice/*` | The call side: the streaming brain, per-turn context, steering, the ElevenLabs agent config, outbound calls, the inbound webhook, browser sessions and the live view. |
| `ibid/pipeline/*` | After the call: split, retell, two versions, privacy, claims, route, verify, chapter, publishing, book, reviews. |
| `ibid/boxsync.py` | Reads the family's Box folder back and acts on it. |
| `ibid/schedule.py`, `ibid/jobs.py`, `ibid/worker.py` | When to call, the job queue, the worker loop. |
| `ibid/sprite.py` | Checkpoints and keep-awake tasks through the Sprite's local API socket (no-ops off a Sprite). |
| `ibid/cli.py` | `init` (database, secrets, the guestbook family) and `family add/list`. |
| `scripts/smoke.py` | Live check of every connector and public source, run on the Sprite. |

### Models (Ollama Cloud)

Three roles, each set in config (`IBID_MODELS__<ROLE>`); the defaults are in `src/ibid/config.py`.

| Role | Default | Used for |
|---|---|---|
| `brain` | `glm-5.3-flash` | the live voice, streamed on every turn |
| `extract` | `gpt-oss:120b` | splitting a call into stories, claims, new details, disagreements, the family's corrections, follow-up questions |
| `write` | `kimi-k3` | lightly editing spoken words for the page, behind the word guard |

## 2. Data model

One SQLite file, `/data/ibid/ibid.db` (schema in `src/ibid/db.py`).

| Table | Holds |
|---|---|
| `families` | slug, name, Box folder id, Pinecone namespace, public flag, label |
| `narrators` | name, relation, phone (E.164), time zone, call day and hour, `phone_verified_at` |
| `calls` | ElevenLabs conversation id (or `sim:<ref>`), direction, status (`ingesting`, `ingested`, `parked`, `unparked`), transcript and audio paths |
| `stories` | title, status (`active`, `private`, `merged`), `merged_into` |
| `tellings` | one narrator's telling of a story on one call, with start and end seconds |
| `details` | facts first heard in a later telling (`agent`) or added by the family's edits (`family`) |
| `disagreements` | two versions: field, each side's version, Jev p, the two tellings |
| `claims` | checkable claim, kind, when and where, route, route confidence, status |
| `evidence` | what a source returned: source, url, title, date, excerpt, raw JSON |
| `footnotes` | verdict (`supports`, `contradicts`, `context`), p, text, the evidence it quotes |
| `decisions` | every Jev call: kind, subject, request, response, p or confidence, action taken |
| `reviews` | yes/no questions for the family (same story, privacy), their status |
| `questions` | family-queued questions per narrator, and the call that asked them |
| `box_files` | every Box file Ibid wrote: id, etag, sha1 at the time of writing |
| `gateway_log` | one row per connector call |
| `jobs` | the queue: kind, payload, status, attempts, `run_after`, dedupe key |
| `kv` | small state: connection ids, the agent id, steer notes per call, notes for families |

## 3. Job pipeline

```mermaid
flowchart LR
  wake["hourly wake<br/>/hooks/wake"] --> poll["poll_conversations"]
  wake --> boxsync["boxsync<br/>(per family)"]
  wake -.-> outbound["outbound_call<br/>(per due narrator)"]
  outbound -. "no phone number live" .-> el["ElevenLabs call"]
  el -.-> poll
  poll --> ingest["ingest<br/>(per finished call)"]
  ingest --> research["research<br/>(per claim)"]
  ingest --> chapter["chapter<br/>(per story touched)"]
  research --> chapter
  chapter --> book["book<br/>(per family)"]
  boxsync -- "Home: line added or changed" --> research
  boxsync -- "edits and answers; a yes merges,<br/>then two versions are checked" --> chapter
  boxsync --> book
```

The dotted arrows are the calls: the wake queues weekly phone calls and ElevenLabs places them (not live: no number
on this deployment), or ElevenLabs takes a browser call, and the worker finds the finished conversation on its next
poll. The demo family's conversations enter at `ingest` directly (`ingest_transcript`, below), which is how the
live stories were made.

**Worker loop** (`ibid/worker.py`). Claims the oldest due job, runs it, records the outcome. A failure is retried
up to 3 attempts, 30 s × attempt apart; jobs left `running` by a worker that died are requeued at start. While a
job is running or due within 120 s, the worker holds a Sprite task named `ibid-jobs` (expires after 300 s, renewed
every 60 s) so the Sprite does not sleep mid-job. While a call was active in the last 15 minutes it queues a
conversation poll every 30 s. A locked database never ends the loop; the step is retried.

**poll_conversations.** Lists the agent's conversations since the last mark and queues `ingest` for each finished
one it has not seen.

**ingest** (`pipeline/ingest.py`), one conversation:

1. Fetch the conversation; if it is still in progress, retry later. Save the transcript JSON and the audio to
   `/data/ibid/calls/`.
2. Decide whose call it is (section 5). A call Ibid cannot place with confidence is parked, not ingested.
3. On a call Ibid placed to an unverified number, run the identity check (section 5).
4. Checkpoint `before:ingest:<call>`.
5. Split the transcript into story units: the narrator's words for one episode, joined in order, interviewer lines
   left out; units under 25 words are dropped. The units are saved, so an interrupted ingest resumes without
   redoing paid calls.
6. For each unit: find candidate stories in Pinecone, ask Jev whether it is a retelling (merge, ask or new), list
   new details on a merge, check for two versions when another narrator told the story, run the privacy gate,
   extract up to six claims and queue a `research` job for each, then file the telling in Pinecone.
7. Queue a `chapter` job for every story touched (and a `boxsync` when there are open questions), checkpoint
   `after-call:<call>`, mark the call ingested.

**ingest_transcript** runs the same pipeline from step 5 on for the demo's simulated conversations (`sim:<ref>`
calls, no ElevenLabs, no identity check).

**research**, one claim: skip it if its story is held; ask Jev for a route (act only at confidence ≥ 0.60); run
the source lookup; ask Jev for a verdict on each piece of evidence; store the evidence and at most one footnote;
queue the story's `chapter` job.

**chapter**, one story: render Markdown (title; byline and how many times it was told; the latest telling, lightly
edited; "Told again" details; two-versions blocks; numbered footnotes with source links; a trailer with the
story id and a SHA-256 of the text above it) and publish it to `chapters/` or, for a held story, to
`Held for review/`. A story the family has taken over gets new tellings and footnotes appended below their text
instead (section 7). A merged story's public copy becomes a placeholder.

**book**, one family: download every Markdown file in `chapters/` (Ibid's chapters while their story is active,
and any file the family wrote themselves), typeset with Typst, upload `Book.pdf` (the title page carries the
family's label, such as the demo family's fictional notice).

**boxsync**, one family (section 7): `family.md`, `questions.md`, `review.md`, edited chapters, and re-filing in
Pinecone the tellings a merge moved. Two answers reach back into research and the chapters:

- **The `Home:` line.** `family.md` may carry the family's town (`Home: Stroudsburg, Pennsylvania`). It is stored
  on the family; when it is added or changed, every weather claim that named no place and has no record yet is
  queued for research again, and the weather route looks it up at the Home. The footnote says the place came from
  `family.md`. A removed or unusable line clears the Home. Only the weather route uses it.
- **A yes to "same story?".** Ibid checkpoints `before:merge:<review>`, moves the telling into the story, and, when
  the two tellings are by different narrators, runs the same two-versions check as at ingest. A failed check never
  blocks the merge.

On the live demo both happened: the `Home:` line gave the Thanksgiving 1971 story its ERA5 footnote, and the family's
yes merged June's telling into Walt's story and found the snow-against-rain disagreement (p 0.90). The Hallorans are
fictional, so those edits were made by the operator acting as the family ([MOCKS.md](../MOCKS.md)).

**outbound_call**, one narrator: place the weekly call (section 5).

## 4. Decisions (TypeSafe Jev)

Every decision is one `POST /v1/systemone` through the `typesafe` connector, recorded in `decisions` with its
request, response and the action Ibid took. Thresholds live in `Thresholds` in `src/ibid/config.py` and can be
overridden with `IBID_THRESHOLDS__<NAME>`.

| Decision | Jev question type | Rule |
|---|---|---|
| Same story? (`retell_s<id>`) | `noul`, one per candidate, one request | best p ≥ 0.85 merge; 0.50 ≤ p < 0.85 ask the family in `review.md`; below 0.50 new story |
| Candidates for it | Pinecone | up to 5 stories, rerank score ≥ 0.35, same family namespace only |
| Two versions (`two_versions_<i>`) | `noul` per listed difference (≤ 5) | kept at p ≥ 0.80; only across different narrators; checked on a merge at ingest and again when the family confirms a merge in `review.md` |
| Privacy (`privacy`) | `noul` | held at p ≥ 0.50 |
| Route (`route`) | `choice`: weather, newspaper, web, place, price, skip | act when not skip and confidence ≥ 0.60 |
| Verdict (`verdict_e<i>`) | `choice`: supports, contradicts, unrelated | supports at ≥ 0.70 (supporting evidence always outranks contradicting); contradicts only with no support and ≥ 0.85; else context if p(unrelated) < 0.5; else no footnote |
| Next question (`next_question`) | `choice` among ≤ 5 candidates and `stay` | the pick is injected into the next turn's notes |
| Wrap-up (`wrap_up`) | `noul` | offer to stop at p ≥ 0.75 |
| Identity (`confirm_identity`, `wrong_number`) | two `noul`s over the whole call | verified at confirm ≥ 0.85; wrong number only at wrong ≥ 0.85 with confirm < 0.50 |

## 5. Identity

The phone paths in this section (phone verification, inbound calls, outbound calls) are built and tested with
mocks; the live deployment has no phone number, so on it every caller is a browser guest.

**Ibid's own secrets.** `ibid.cli init` creates four random secrets in `/data/ibid/secrets.json` (mode 0600):
`llm` (the bearer ElevenLabs sends to `/llm`, stored at ElevenLabs as a workspace secret), `wake` (the bearer the
waker Machine sends), `admin` (operator API), and `init`. The `init` secret never leaves the Sprite: the call-token
key and the inbound-webhook bearer are HMAC subkeys derived from it with different labels.

**Narrator call tokens.** `<narrator id>.<expiry>.<signature>`, signed with HMAC-SHA256 (128-bit tag) under the
derived key. A token goes out only on a call Ibid places to that narrator, or to an inbound caller whose number a
narrator confirmed, and lives 2 hours. It travels as the ElevenLabs dynamic variable `ibid_call`, which the agent's
own system prompt carries as `[[ibid_call=…]]`. The brain reads it only from the first system message; anything a
caller says or sends that looks like a narrator id is ignored. Ingest checks the token again against the call's
start time: expired, or naming a narrator who is gone, and the call is parked.

**Guest tokens.** `g.<128-bit random nonce>.<expiry>.<signature>`, 4 hours, issued with every browser session and
to every inbound caller Ibid does not recognise. A guest reaches only the family with slug `guestbook`, never
another public family; if the guestbook is missing, the call waits instead of landing elsewhere. Neither token
parser accepts the other's form. Per-call state is keyed by the SHA-256 of the token, never the token itself.

**Signed sessions only.** The ElevenLabs agent is created with authentication required, so a browser conversation
must start from a signed URL, which `/api/call/session` hands out together with a guest token. A browserless
conversation without a valid guest token (a test call from the dashboard, say) is parked as an `unsigned session`.

**Phone verification.** A number in `family.md` starts unverified. The first call Ibid places to it opens with
"Hi, is this Walt? This is Ibid, calling for the Halloran family. The call is recorded for the family's book." and
stays a warm first conversation: no family stories, questions or other relatives come up. After the call, Jev reads
the whole transcript (up to 40 turns) and answers two questions:

- confirmed at p ≥ 0.85: the number is verified for that narrator;
- a wrong number only when someone said the narrator cannot be reached there (p ≥ 0.85) **and** nobody confirmed
  being them (p < 0.50). Then the number is cleared, the call is parked with its files kept, and the family gets a
  note. A spouse answering, voicemail, or a puzzled "who's this?" is not a wrong number;
- three identity calls in a row without a result pause the narrator until the family edits their line in
  `family.md`.

**Inbound calls.** ElevenLabs asks `/hooks/el-init` who is calling before it connects. A verified number gets that
narrator's token; a verified line shared inside one family gets the family's household stand-in (the agent then
asks who is speaking); anything else gets a guest token. A call from a number that is unverified, or that belongs to
narrators in more than one family, is parked at ingest, never filed in the guestbook.

**Parking.** A parked call keeps its transcript and audio on the Sprite and is never ingested on its own. The
operator sees it in `GET /api/admin/notes`, and the family sees a note in `review.md` when Ibid knows which family
it may belong to. `POST /api/admin/calls/<id>/unpark` files it under a narrator the operator chooses.

**Outbound calls.** The hourly wake queues a call for each narrator whose call day and hour it is in their time
zone, who has a number, is not paused, and was not called in the last six days; nobody in the guestbook is ever
phoned. Before the request Ibid writes a `dialing` marker. A definite refusal (a 4xx, or ElevenLabs saying it did
not place the call) clears the marker and retries; a timeout or 5xx after sending keeps it and does not retry. A
missed week is better than ringing twice. A call more than 2 hours late is skipped.

## 6. Privacy

**The gate.** Section "Held for review" in the README describes the rule (p ≥ 0.50, `Held for review/`, the yes/no
question in `review.md`, sticky across merges, a new question id when the held text changes).

**Anonymous API scope.** The web API answers anyone, but only about the public families (the guestbook and the
fictional Hallorans):

- A private family is a 404, never a 403. Only active stories are listed or shown; held and merged stories are 404.
- Guest and household stand-in narrators are not listed. No response carries a phone number or a call token.
- Privacy questions are never shown; a same-story question is hidden when either story is held.
- A two-versions row is shown only when both sides are active stories in public families.
- The decision ledger shows only decisions whose subject belongs to a public family and does not hang off a held or
  merged story.
- The connector log shows only rows stamped with a public family's id, never Box, Fly Machines, ElevenLabs
  conversations, outbound calls or phone numbers, and Pinecone only in public namespaces. Ids in paths become
  `:id`; query strings are never stored.
- `/api/computer` shows connector names, the last wake, how many jobs are waiting and how many checkpoints exist;
  connection ids never appear. The admin bearer sees checkpoint names and jobs by kind.

**The live call view** (`/api/calls/live?ref=…`, Server-Sent Events) carries only guest calls into the guestbook.
The ref is the 64-hex SHA-256 of the call's guest token and must have been registered when the session was issued;
up to 3 viewers per call, 30 minutes at most.

**Browser sessions** are limited per address to 10 a minute and 20 a day, and to 200 opened sessions a day in total.
Failed sessions do not count against the daily total. The address is read from the one header
`IBID_PROXY_IP_HEADER` names when `IBID_TRUST_PROXY_IP=true`; on the Sprite that is `Sprite-Client-IP`, which the
Sprites proxy overwrites (a forged value does not survive, checked live), while it only appends to
`X-Forwarded-For`, which Ibid never reads.

## 7. Box: never clobber the family

Folder per family, created by `family add --create-box-folder` and filled on the first sync:

```
Ibid — <Family>/
  family.md          who to call, when, at what number; "Home: <town>" (the family edits)
  questions.md       "- [ ] @Walt What did the bridge look like?" (ticked "(asked <date>)" once asked)
  review.md          Ibid's yes/no questions, and "Notes from Ibid" at the end
  chapters/NNN-<title>.md
  Held for review/NNN-<title>.md
  Book.pdf
```

Rules every write follows:

- **Only Ibid's own, untouched files are rewritten.** Before updating a file Ibid compares Box's sha1 with the
  sha1 it recorded when it wrote the file, then uploads the new version with `If-Match` on the recorded etag. Any
  difference, a 412, or a 409 on create means a person got there first: Ibid stops, records why, and the family sees
  a note in `review.md`.
- **A name Ibid has not written is never taken.** If `chapters/` already holds a file with the name Ibid would use,
  Ibid does not overwrite it.
- **An edited chapter becomes the family's.** On the next sync Ibid compares the family's text with the one it
  published, stores what they changed as `family` details on the story, and marks the chapter family-owned. From
  then on new tellings and footnotes are appended in a dated section below the family's text, which is never
  rewritten.
- **A removed chapter stays removed.** Ibid does not put back a file a person deleted.
- **An edited `Book.pdf` is left alone**; the new book goes to `Book-<date>.pdf`.
- **`review.md` is rewritten only with `If-Match`.** A conflict waits for the next sync; answers are read first, so
  a tick is never lost. A tick binds to a question by its id and its wording, so a tick under a stale question
  applies nothing.
- **No deletes.** The Box connector cannot delete, so a merged or newly held story's public copy is replaced with a
  one-line placeholder.

## 8. The voice path

ElevenLabs runs speech-to-text, turn-taking and speech; Ibid's brain writes every reply. Per turn:

1. ElevenLabs posts an OpenAI-compatible chat completion request to `/llm/v1/chat/completions` with Ibid's `llm`
   bearer. Ibid answers with Server-Sent Events and always ends with `[DONE]`.
2. The brain resolves the caller from the signed token, marks the call active (for the worker's poll), and for a
   guest call publishes the turn to the live view.
3. It builds the turn's notes concurrently: up to 3 recalled stories (Pinecone, this narrator's own active stories,
   2.5 s limit), up to 5 queued family questions, and the last steering note. The notes are passed as quoted JSON in
   an `<ibid-data>` block with an explicit rule that it is data, not instructions.
4. **Bounds** (`src/ibid/voice/brain.py`):

   | Bound | Value | What happens |
   |---|---|---|
   | context budget | 600 ms | if the notes are not ready, the buffer phrase "Mm, let me think... " goes out first |
   | dead air | 1.5 s | if no words have gone out 1.5 s after the request, the buffer phrase goes out (once per turn) |
   | context limit | 3 s | the turn goes on without notes |
   | first token | 8 s | the turn ends with "Sorry — could you say that again?" |
   | gap between chunks | 10 s | same |

   These are limits in code, not measured latencies. One measurement on the live Sprite, with the brain model's
   reasoning off: 764 ms median to the first word of a reply (three turns: 988, 764 and 697 ms), end to end from a
   laptop through the public URL, the Sprite and the gateway to Ollama Cloud. ElevenLabs' speech recognition and
   speech come on top. A Sprite that has gone to sleep takes about 11 to 30 s to wake on its first request, so
   `/talk` fetches the call session before the call starts, which wakes it.
5. The model's chunks stream straight through; tool calls such as `end_call` pass through unchanged.
6. After `[DONE]`: mark which family questions were asked (matched on their key words), then start one steer per
   call (at most one in flight, 20 s limit): Jev picks the next question among family questions and up to two
   follow-ups on details of a recalled story nobody has told yet, or `stay`, and judges wrap-up. The result shapes
   the next turn and expires after two turns.
7. The web process never waits on SQLite during a call. All its writes go to one writer thread; the event loop's
   connection only reads, with a 200 ms busy timeout.

The agent itself (`src/ibid/voice/agentcfg.py`): one question at a time, short turns, slow pace, never correct,
never mention footnotes or research, offer to stop when the narrator is tired, a 20 s turn timeout and a 3-minute
silence limit. Every opening says the call is recorded.

## 9. Wake and checkpoints

The Sprite sleeps when nothing is happening. `POST /api/setup/waker` creates, through the Fly Machines connector (a
Sprites Custom API connector on `https://api.machines.dev`), an app (`ibid-waker-<org>` unless the request names
one) with one Machine: image `curlimages/curl`, schedule `hourly`, 256 MB, running
`curl -fsS -X POST <sprite url>/hooks/wake -H "Authorization: Bearer <wake secret>"`. The wake handler only queues
work (a poll, a Box sync per family, the calls that are due) and answers 202; the worker does the rest. On the live
deployment the app is `ibid-prod-waker`, and `/api/computer` shows the last wake.

Checkpoints go through the Sprite's local API (`/.sprite/api.sock`): `before:ingest:<call>`, `after-call:<call>`
and `before:merge:<review>`. Ibid only creates them. Restoring one is an operator action with the Sprite CLI, never
something the app or a caller can trigger. The live Sprite holds one pair for every call it has filed plus one for
each merge the family confirmed (31 on 29 November 2026).

## 10. Sources

| Route | Source | Notes |
|---|---|---|
| weather | Open-Meteo geocoding + ERA5 archive (daily precipitation, snowfall, max and min temperature) | 1940 on; US places by default; city and state must match the geocoder's answer; vague dates are skipped; a claim that names no place uses the family's `Home:` from `family.md`, and the excerpt says so |
| newspaper | loc.gov Chronicling America search API | up to 1963; loc.gov answers scripted requests with a challenge page (checked live), and then Apify reads the search page instead, which can only ever be context |
| web | Apify `apify/rag-web-browser` | top 3 pages |
| place | Apify `compass/crawler-google-places` | one listing; "open" only when both closed flags say not closed |
| price | BLS CPI-U annual averages, bundled (FRED series CPIAUCNS, 1913 to 2025) | converts to 2025 dollars; one unambiguous amount and a year are required |
