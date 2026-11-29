# Ibid

**A family keeps every story its elders tell, footnoted against the public record and never corrected.**
<!-- tagline-number -->

Walt Halloran (a fictional demo narrator) tells Ibid on a Sunday call that at Thanksgiving 1971 they got snowed
in at June's mother's house and couldn't get the car up the hill. A week later June, his wife, tells it her way:
it rained so hard the power went out before the turkey was in. Ibid corrects neither of them. The chapter keeps
both versions, and the footnote carries the record: for 25 November 1971 the ERA5 reanalysis has 47.2 mm of
precipitation over Stroudsburg, Pennsylvania, 0.0 cm of snowfall, and the day between 0 and 2.2 °C.

*The Hallorans and their calls are invented for the demo. The weather figures are real:
[ERA5 through the Open-Meteo archive](https://archive-api.open-meteo.com/v1/archive?latitude=40.9865&longitude=-75.1946&start_date=1971-11-25&end_date=1971-11-25&daily=precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min&timezone=America/New_York).*

Thanksgiving week is when families sit down with their oldest relatives. Since 2015, StoryCorps'
[Great Thanksgiving Listen](https://storycorps.org/discover/the-great-thanksgiving-listen/) has asked people to
record a conversation over the holiday with an elder, a mentor or a friend. Ibid is for the weeks after. It calls
every week, remembers what was said, asks for what was left out last time, and writes a book the family owns.

## What it does

- **Calls.** Phones each elder once a week, on the day and at the hour the family wrote in `family.md`, in the
  elder's own time zone. Elders can call in too, and anyone can talk to it from a browser.
- **Remembers.** Every telling goes into the family's memory. On each turn of a call Ibid recalls up to three
  stories this narrator told before, so it can say "last time you mentioned the Millers' house".
- **Notices a retelling and asks what was left out.** When a story comes back, Ibid decides whether it is the
  same event. If it is, the new details go under "Told again", and on later calls it steers toward details nobody
  has told yet.
- **Footnotes against the record, never corrects.** After the call, dated weather, prices, public events and
  places are looked up in public sources. The footnote quotes the source. On the call, Ibid says nothing about it.
- **Keeps both versions.** When two people remember the same event differently, the chapter keeps both.
- **Writes into your family's Box folder.** Chapters are Markdown files the family can edit. Ibid reads the
  edits back as corrections and never overwrites a person's text.
- **Typesets the book.** Every chapter in the folder, the family's own pages included, becomes `Book.pdf` with
  real footnotes, set with Typst on the Sprite.

## How it works

```mermaid
flowchart LR
  phone["Phone<br/>Twilio number"]
  browser["Browser<br/>public page"]
  el["ElevenLabs agent<br/>speech in and out"]
  waker["Fly Machine<br/>hourly schedule"]

  subgraph sprite["One Fly.io Sprite"]
    web["web<br/>FastAPI :8080"]
    worker["worker<br/>job queue"]
    store[("SQLite + call files<br/>/data/ibid")]
    local["Typst + BLS CPI-U table"]
  end

  gw{{"Sprites Connectors gateway<br/>provider keys stay here"}}

  ollama["Ollama Cloud<br/>voice, extraction, editing"]
  jev["TypeSafe Jev<br/>every decision"]
  pine["Pinecone<br/>story memory"]
  box["Box<br/>family folder + Book.pdf"]
  apify["Apify<br/>web and places research"]
  flym["Fly Machines API"]
  era5["Open-Meteo<br/>ERA5 archive"]
  loc["loc.gov<br/>Chronicling America"]

  phone -.-> el
  browser -- "/api/call/session" --> web
  browser -. "signed voice session" .-> el
  el -. "custom LLM: /llm" .-> web
  el -. "who is calling: /hooks/el-init" .-> web
  waker -. "/hooks/wake" .-> web
  web --> store
  worker --> store
  worker --> local
  web --> gw
  worker --> gw
  gw --> ollama
  gw --> jev
  gw --> pine
  gw --> box
  gw --> apify
  gw --> flym
  gw -- "outbound calls, transcripts" --> el
  worker --> era5
  worker -. "often blocked, falls back to Apify" .-> loc
```

**Legend.** Solid arrow: wired in this repository and covered by the offline test suite, with every provider's
requests and responses mocked. Dotted arrow: depends on settings made outside this repository (the ElevenLabs
dashboard, the Twilio number import, the browser voice widget, the Machine's schedule firing) or on a source that
blocks scripted access, and not yet verified on the live deployment.

**Live status:** pending. No arrow has been checked against the live services yet. The live check is
`scripts/smoke.py` on the Sprite ([deploy/README.md §4](deploy/README.md)); results go into [CLAIMS.md](CLAIMS.md).

**Fly.io.** Ibid lives on one Sprite: a web process (FastAPI behind the Sprite URL), a worker draining a SQLite job
queue, and the database, transcripts and audio under `/data/ibid`. Every provider call goes through Sprites
Connectors (`api.sprites.dev/v1/gateway/<provider>/<connection>`), and the client strips any `Authorization`
header it is handed, so no provider key is ever on the Sprite. Ibid takes a Sprite checkpoint before it ingests a
call (`before:ingest:<call>`), after the call is filed (`after-call:<call>`) and before it merges two stories on the
family's say-so (`before:merge:<review>`). Sprites have no cron, so Ibid creates, through the Fly Machines
connector, a scheduled Machine that posts to `/hooks/wake` every hour. A wake only queues work; while jobs are
pending the worker holds a Sprite task (300 s, renewed every 60 s) so the Sprite stays awake until it is done.

**Ollama Cloud.** The brain. The live voice streams from Ollama Cloud on every turn, and three model roles are set
in config: one for the voice, one for extraction (splitting a call into stories, pulling out claims, new details
and disagreements), one for lightly editing spoken words for the page. A word guard rejects any edit that adds,
changes or drops a meaningful word; the chapter then uses the transcript with only fillers removed.

**TypeSafe Jev.** Every judgement call is a Jev decision, recorded with its request, its response and the action
Ibid took (`auto`, `ask`, `skip`, `hold`) in a decision ledger anyone can read for the public families. Same
story: merge at p ≥ 0.85, ask the family at 0.50 ≤ p < 0.85, new story below 0.50. Two versions: p ≥ 0.80.
Research a claim only when the route's confidence is ≥ 0.60. Footnote verdicts: supports at ≥ 0.70, contradicts
only at ≥ 0.85. Privacy hold: p ≥ 0.50. Offer to stop the call: p ≥ 0.75. Phone identity confirmed: p ≥ 0.85.

**Pinecone.** Story memory. One namespace per family in an index with integrated embedding
(`llama-text-embed-v2`) and reranking (`bge-reranker-v2-m3`). Ingest asks it for the five likeliest earlier stories
(score ≥ 0.35) before Jev judges a retelling; the voice brain asks it, mid-call, for this narrator's three closest
stories.

**Box.** The family's archive and its control panel. One folder per family: `family.md` (who to call, when, at
what number, and a `Home:` line with the family's town), `questions.md` (questions for the next call), `review.md`
(Ibid's yes/no questions and its notes), `chapters/`, `Held for review/` and `Book.pdf`. Ibid reads the family's
edits back on every sync and writes with Box's `If-Match`, so a person's edit is never overwritten. When a story
names no town, Ibid looks up the weather at the family's `Home:`, and the footnote says the place came from
`family.md`.

**Apify.** Research beyond the free sources: `apify/rag-web-browser` reads the web for dated public events (and is
the fallback when loc.gov refuses scripted access), `compass/crawler-google-places` checks whether a named place
exists or has closed.

**ElevenLabs.** The voice. Ibid provisions its own Conversational AI agent through the connector, with the
Sprite's `/llm/v1/chat/completions` as the agent's custom LLM, a Twilio number for phone calls, signed URLs for
browser calls, and weekly outbound calls placed through the connector. Every opening says the call is recorded.

The deeper version, with the data model, the job pipeline, identity and the voice latency bounds, is in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Never correcting a narrator

On the call, the agent's rules say it never corrects the narrator and never mentions footnotes, sources, records
or fact-checking. To "we got snowed in", the whole reaction is something like "Snowed in! What did everyone do all
day?" The checking happens afterwards, in the worker:

1. **Claims.** Up to six checkable claims per story: dated weather, prices with a year, named public events,
   named places. Feelings and private family facts are not claims.
2. **Route.** Jev picks where a claim could be checked: weather (ERA5, 1940 on), newspaper (Chronicling America,
   before 1964), web, place, price (BLS CPI-U), or skip. Ibid looks only when the pick is not skip and Jev's
   confidence is at least **0.60**.
3. **Verdict.** For each piece of evidence Jev answers supports, contradicts or unrelated.
   A footnote says **supports** at p ≥ **0.70**, and any supporting evidence outranks contradicting evidence.
   It says **contradicts** only when nothing supports and p ≥ **0.85**. Otherwise, if the evidence is on topic
   (p of unrelated below 0.5), it is a **context** footnote that quotes the record without taking a side; if not,
   there is no footnote.
4. **Wording.** A contradiction reads "The record says: … Walt remembers it differently." The words *wrong*,
   *incorrect* and *false* never appear in a footnote; when a source excerpt contains one, the footnote falls back
   to the bare citation.

## Two versions

When a retelling is merged into a story that a different narrator already told, Ibid lists up to five facts on which
the two accounts differ and asks Jev about each: do these tellings genuinely disagree about this? At p ≥ **0.80**
the chapter gets a block like this (Halloran example, fictional):

> **Two versions.** June remembers where they met as the church picnic, July 1965. Walt remembers it as the Grange
> dance in Sciota, September 1965. Both kept.

Ibid does not pick a winner. The same narrator telling a story twice never produces two versions; their new
details go under "Told again" instead. Guests in the public guestbook are strangers to each other, so their stories
are never merged or set against one another.

## Held for review

Before a story can reach the book, Jev answers: *Would a reasonable narrator want this kept out of a book the whole
family reads (health, money, conflict, grief details)?* At p ≥ **0.50**, a deliberately low bar, the story is held:

- its chapter goes to `Held for review/` instead of `chapters/`, and stays out of `Book.pdf`;
- `review.md` asks `Keep "<title>" out of the family book? (p=0.62)` with yes and no boxes. **no** releases the
  story (research and the chapter follow); **yes** keeps it held;
- its claims are not researched, and it never appears in the public API, the live call view, the call openings or
  the public decision ledger;
- a held story stays held through merges, and its question gets a new id whenever the held text changes, so a tick
  on an older `review.md` never releases words the family has not seen.

The Box connector cannot delete files. When a story that was already in `chapters/` becomes held, Ibid replaces that
file with a one-line placeholder: *This chapter is held for family review.* A story merged into another gets
*Merged into "…"* the same way.

## Try it

**Coming online.** The links below are filled in once the public Sprite and the phone number are live.

- **Talk in your browser:** `<LIVE_URL>`. You join as a guest, and Ibid asks about a Thanksgiving you remember.
  Your turns appear on the live call view while you talk.
- **Call:** `<PHONE_NUMBER>`. A number Ibid does not know is a guest too.
- **See your story in the guestbook:** after you hang up, the worker files the call under the public guestbook
  family: `<LIVE_URL>/api/families/guestbook/stories`. If the privacy gate holds your story, it stays out of public
  view, which is the point.
- **Browse the Hallorans**, the fictional demo family: `<LIVE_URL>/api/families/hallorans`, and their Box folder
  `<BOX_SHARED_LINK>`.

Every call is recorded and the opening says so. Guests are also told that what they share may appear on a public
page and in a public book. Browser sessions are limited to 10 a minute and 20 a day per address, and 200 a day in
total.

A five-minute review path is in [JUDGES.md](JUDGES.md).

## Run it yourself

- **Deploy:** [deploy/README.md](deploy/README.md) covers the accounts, the connectors, `deploy/setup_sprite.sh`,
  the connector smoke test, the ElevenLabs agent, the hourly waker, families and the demo family.
- **Web app:** `web/` (React + Vite). The built `web/dist` is committed and served by the Sprite at `/`. To work on
  it without any provider: `uv run python scripts/dev_fixture.py` writes a local fixture database, then
  `IBID_DATA=./.data/dev-fixture uv run uvicorn ibid.server:app --port 8787` and, in `web/`, `npm ci && npm run dev`
  (Vite forwards `/api` to port 8787). `npm run build` rebuilds `web/dist`.
- **Tests:** `uv sync`, then `uv run pytest -q`. The suite needs no network and no keys: providers are fakes or
  mocked HTTP. At the current commit: 862 passed, 4 skipped (they need POSIX file modes or bash).

| Setting | What it does |
|---|---|
| `IBID_DATA` | data directory (`/data/ibid` on the Sprite, `./.data` locally) |
| `IBID_SPRITE_URL` | the Sprite's public https URL; the agent's custom LLM and the waker point here |
| `IBID_FLY_ORG` | Fly org for the waker Machine |
| `IBID_VOICE_ID` | the ElevenLabs voice the agent speaks with |
| `IBID_CONNECTION_IDS__<provider>` | pin a connector's connection id (otherwise discovered from the gateway) |
| `IBID_MODELS__BRAIN`, `__EXTRACT`, `__WRITE` | Ollama Cloud models for the three roles |
| `IBID_THRESHOLDS__<name>` | any decision threshold, e.g. `IBID_THRESHOLDS__RETELL_AUTO=0.9` |
| `IBID_PINECONE_INDEX` | memory index name (default `ibid-stories`) |
| `IBID_TRUST_PROXY_IP` | read the proxy's client-IP header for per-caller session limits |
| `IBID_PROXY_IP_HEADER` | which header that is: `sprite-client-ip` (default) or `fly-client-ip` |
| `IBID_EVAL_MAX_USD`, `IBID_DEMO_MAX_USD` | spend caps for the eval and demo runs (default 2.00 each) |

## Evals

Two evals with targets written down before the first run ([eval/TARGETS.md](eval/TARGETS.md)). **Retelling**:
78 labelled pairs of tellings; the headline is the false-merge rate (two different events filed as one story),
compared with a Pinecone cosine threshold and a single-LLM yes/no judge. Targets: Ibid ≤ 5.0%, and at most half the
cosine baseline. **Footnotes**: 52 claims with known ground truth; the headline is false "contradicts" (telling a
narrator the record disagrees when it doesn't), compared with an Ollama model answering from memory. Target: at
most 2 of 52, and strictly fewer than the baseline. The numbers below are written by
`scripts/render_readme_numbers.py` from `results/*.json`, not typed by hand. Every run start and finish is appended
to `results/eval-runs.jsonl`, and a second full run of the same eval needs a stated reason, printed with the
numbers. How the ground truth was gathered: [eval/DATASETS.md](eval/DATASETS.md).

<!-- ibid:numbers:start -->
### Retelling: same story or a different one?

78 of 78 items, generated 2026-11-29T12:52:46+00:00.

This is full run attempt 2 of this eval — every attempt is listed in results/eval-runs.jsonl. Reason for the rerun: The demo showed two narrators' tellings of one Thanksgiving scored p 0.40 because they disagree on the weather; the retell question now says that a disagreement between narrators about details is still the same event when the occasion, date and people match.

| Method | Scored (errors) | False merges | Merged (recall) | Sent to review |
|---|---|---|---|---|
| Cosine of embeddings (tuned threshold, cross-fitted) | 78 (0) | 11.9% | 86.1% | none |
| Single LLM yes/no | 78 (0) | 0.0% | 100.0% | none |
| Ibid (Jev, auto above the ask band) | 78 (0) | 0.0% | 97.2% | 1.3% |

Cosine thresholds: 0.654 tuned on even ids (false merges 20.0% on odd ids), 0.752 tuned on odd ids (false merges 0.0% on even ids). At Ibid's auto-merge recall, cosine would make 11.9% false merges.

Ibid sends 2.8% of same-story pairs and 0.0% of different-story pairs to the family for review. Brier score of Jev's probability: 0.006. Same story told by a different narrator (6 pairs): Ibid auto-merges 83.3%, cosine 50.0%, LLM yes/no 100.0%.

T1 (Ibid false-merge rate ≤ 5.0%): met. T2 (Ibid false-merge rate ≤ half of the cosine baseline's false-merge rate, on the 78 pairs both scored: Ibid 0.0%, cosine 11.9%): met. Retell target: met. Ibid still auto-merges 97.2% of same-story pairs and sends 1.3% of pairs to review.

### Footnotes: what the record says

52 of 52 items, generated 2026-11-29T04:09:24+00:00.

This is full run attempt 1 of this eval — every attempt is listed in results/eval-runs.jsonl.

| Method | Scored (errors) | False "contradicts" | Supported claims confirmed | Abstains |
|---|---|---|---|---|
| LLM from memory | 52 (0) | 9.6% | 67.9% | 26.9% |
| Ibid (route, public record, verdict) | 52 (0) | 0.0% | 32.1% | 65.4% |

Ibid catches 56.2% of the claims the record contradicts (LLM from memory: 62.5%).

T3 (Ibid false-contradicts ≤ 2 of 52 AND strictly below the LLM-memory baseline; on the 52 claims both scored: Ibid 0, LLM from memory 5). Footnotes target (T3): met. Ibid still confirms 32.1% of supported claims and abstains on 65.4%.

Eval notes: Ibid's retell state is built without a story title or summary (the eval stories have none), so Ibid is slightly handicapped against production. The cosine false-merge rate at Ibid's auto-merge recall is computed in-sample (threshold picked on the same pairs it is scored on), which is generous to cosine. The footnotes eval scores extracted claims, not full tellings; extracting claims from a telling is not evaluated. The "newspaper" kind includes events after 1964, and Wikipedia stands in for the newspaper archive. Costs in the results are estimates from per-call rates; check the provider balances before and after a run.
<!-- ibid:numbers:end -->

## Honest limits

- **Phone identity is a name, not a proof.** A number from `family.md` is trusted only after the person who
  answered a call Ibid placed confirmed, by name, that they are that narrator. There is no one-time code. It proves
  someone answers to "Walt" at that number, not that they are the family's Walt, and caller ID can be spoofed: a
  verified number calling in is greeted as that narrator.
- **No newspaper scans yet.** loc.gov answers scripted requests with a challenge page. The newspaper route then
  reads the Chronicling America search page through Apify, and a search page can at most give a context footnote
  labelled as a search. It is never cited as an article, never supports or contradicts, and no page image is shown.
- **ERA5 is a reanalysis, not a rain gauge.** It is one value per grid cell (Stroudsburg's cell sits at 135 m),
  smoothed over the area. 0.0 cm of snowfall in that cell does not prove the hill above town had no snow, which is
  one reason the bar for "contradicts" is 0.85 and a footnote never says a narrator is wrong.
- **Prices are national averages.** The price route converts with BLS CPI-U annual averages to 2025 dollars (the
  2025 average covers 11 months). A local price can legitimately differ.
- **The footnotes eval scores extracted claims.** Pulling claims out of a full telling is not evaluated, and in
  the eval set Wikipedia stands in for the newspaper archive.
- **Demo narrators are simulated.** The Hallorans are fictional. An Ollama model plays each of them from a fact
  sheet, in text, talking to Ibid's real brain; the transcripts are labelled simulated and never had a voice.
- **The Box connector cannot delete.** Ibid writes placeholders and new versions instead, and a file a person has
  touched is never overwritten: a chapter it may not rewrite gets a note in `review.md`, and an edited `Book.pdf`
  gets a dated `Book-<date>.pdf` beside it.
- **One Sprite, one database.** One web process, one worker, one SQLite file. Browser-session limits and the live
  call view live in memory and reset when the web process restarts.
- **No self-serve forgetting yet.** Transcripts and audio stay on the Sprite under `/data/ibid/calls`; removing a
  story or a narrator is an operator task today.
- **Latency bounds, not measurements.** The voice path has hard bounds in code (see the architecture doc); the
  time to first token is measured by the smoke test on the live Sprite and is not published yet.

## License

MIT, see [LICENSE](LICENSE).
