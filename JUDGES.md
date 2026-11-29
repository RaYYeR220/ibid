# Review Ibid in 5 minutes

A guided path for reviewers. Every step is a link you can open or a command you can run; nothing needs an account.

| | |
|---|---|
| Live app | `<LIVE_URL>` |
| Phone (US) | `<PHONE_NUMBER>` |
| The Hallorans' Box folder (fictional demo family, read-only) | `<BOX_SHARED_LINK>` |
| Video | `<VIDEO_URL>` |

The links are filled in once the public Sprite and phone number are live. The API paths below work against
`<LIVE_URL>` and return JSON.

## 1. Talk to it and watch your story land in the guestbook (90 s)

Open `<LIVE_URL>` and press **Talk**, or call `<PHONE_NUMBER>`. You join as a guest. Ibid opens by saying the call
is recorded and that what you share may appear on a public page and in a public book, then asks about a Thanksgiving
you remember. Mention a year, a town and the weather (or what something cost), so there is something to footnote.
Your turns appear on the live call view while you talk.

After you hang up, the worker picks the call up on its next poll (every 30 s while a call is active) and files it
under the public guestbook family:

- `<LIVE_URL>/api/families/guestbook/stories`: your story, with its title and how many footnotes it has so far.
- `<LIVE_URL>/api/stories/<id>`: your telling, the claims Ibid pulled out, the evidence it found and the footnotes,
  as research finishes.

What to notice: on the call Ibid never corrected you, whatever the record says. If your story touched health, money,
conflict or grief, the privacy gate may have held it; then it does not appear here at all.

## 2. Open the Hallorans' flood chapter and its footnotes (60 s)

The Hallorans are a fictional demo family; their narrators are simulated, everything else ran for real (see
[MOCKS.md](MOCKS.md)).

- `<LIVE_URL>/api/families/hallorans/stories`: find the story about the August 1955 flood.
- `<LIVE_URL>/api/stories/<id>`: the tellings (in the demo Walt tells it twice, his brother Gene once), the details first heard
  in the retelling, the claims with their ERA5 evidence URL, each footnote's verdict and p, and every Jev decision
  behind the story.
- Open an ERA5 evidence URL yourself. For Stroudsburg the archive has 104.1 mm on 13 August 1955 (Hurricane Connie)
  and 80.1 mm on 18 August (Diane).
- The same chapter as Markdown: `<BOX_SHARED_LINK>` → `chapters/`. The typeset book is `Book.pdf` in the same folder.

## 3. See two versions, and how a held story looks (60 s)

- In the flood story's JSON, `disagreements` lists where Gene's telling differs from Walt's (the hour, which hill,
  socks or bare feet), each with its Jev p. In the chapter it reads "**Two versions.** … Both kept." Thanksgiving
  1971 is the other one to check: Walt remembers snow, June remembers rain.
- `review.md` in the Box folder holds Ibid's open questions for the family, each with its p: "Is this the same story
  as …?" when a retelling landed between 0.50 and 0.85, and "Keep … out of the family book?" for a held story.
- A held story is a 404 on `/api/stories/<id>` and never reaches `Book.pdf`. The demo's last conversation (June, "a hard
  winter") is one she would keep private, so look in `chapters/` for its placeholder, which reads *This chapter is
  held for family review.*, and for its "Keep … out of the family book?" line in `review.md`. The offline reference
  for the same behaviour is `uv run pytest -q tests/test_chapter.py::test_publish_held_replaces_public_copy_with_placeholder`.

What Ibid actually decided for each story is its live output, not a script; the decisions are listed in the next step.

## 4. Open the agent's computer (60 s)

- `<LIVE_URL>/api/computer`: the Sprite, the connectors by name, the last hourly wake, the jobs waiting, how many
  checkpoints exist. No connection ids.
- `<LIVE_URL>/api/ledger/gateway`: the connector log for the public families. Every row is a call through the
  Sprites gateway (provider, method, path, status, milliseconds), ids in paths shown as `:id`. Ibid sends no
  `Authorization` header on any of them: the keys live in the connectors, not on the Sprite
  (`tests/test_gateway.py::test_no_authorization_header_sent`).
- `<LIVE_URL>/api/ledger/decisions?family=hallorans`: each Jev decision with its p or confidence and what Ibid did
  with it (`auto`, `ask`, `skip`, `hold`).

## 5. Read the eval numbers and the run log (30 s)

- The numbers block in the [README](README.md#evals), written by `scripts/render_readme_numbers.py` from
  `results/*.json`. If it still says "not run yet", no run has finished.
- [eval/TARGETS.md](eval/TARGETS.md): the targets, written before the first run.
- `results/eval-runs.jsonl`: every run start and finish, including runs that stopped early; a second full run of
  the same eval needs a stated reason.

## 6. Run the tests (60 s)

```
uv sync
uv run pytest -q
```

No network and no keys: every provider is a fake or mocked HTTP. At the current commit: 801 passed, 4 skipped
(those need POSIX file modes or bash).

## Read next

- [CLAIMS.md](CLAIMS.md): every claim in the docs, with the test or live check behind it, and what Ibid does not
  claim.
- [MOCKS.md](MOCKS.md): what is real, simulated or invented.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): the job pipeline, identity, privacy, the Box rules and the voice
  path's bounds.
