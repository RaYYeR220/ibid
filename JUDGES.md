# Review Ibid in 5 minutes

Everything below is the live deployment; nothing needs an account.

| | |
|---|---|
| Live app | https://ibid-b64qv.sprites.app |
| The Hallorans' Box folder (fictional demo family, view and download) | https://app.box.com/s/spcu0k9yaat8bhsr5fa4fyyg2aveuhny |
| Video | [youtu.be/9UBClKZ_t3k](https://youtu.be/9UBClKZ_t3k) |
| Code | https://github.com/RaYYeR220/ibid |
| Phone | Not live: the phone side is built and tested, but this deployment has no phone number. Use the browser call. |

An idle Sprite sleeps; the first request can take 11 to 30 seconds while it wakes. After that, pages answer at once.

## The path

1. **Open the landing page**, https://ibid-b64qv.sprites.app: what Ibid does, served by the one Sprite it lives on.
2. **Press Talk** (90 s, or skip it): a browser call as a guest. Ibid never corrects you, and your story is filed only
   in the public guestbook, at [/api/families/guestbook/stories](https://ibid-b64qv.sprites.app/api/families/guestbook/stories).
3. **Open [/family/hallorans](https://ibid-b64qv.sprites.app/family/hallorans)**: a fictional family's stories, built
   by Ibid's real pipeline from simulated narrators ([MOCKS.md](MOCKS.md)).
4. **Open [/story/20](https://ibid-b64qv.sprites.app/story/20)**, "Thanksgiving 1971 Snowed In": proves Ibid keeps
   both people's memories and footnotes them without correcting anyone.
   - Walt's and June's tellings in one story: Jev put them at p 0.77, inside the ask band (0.50 to 0.85), so Ibid
     asked, and the family confirmed the merge in `review.md`.
   - **Two versions**: Walt remembers snow, June remembers rain (Jev p 0.90 that they genuinely differ). Both kept.
   - An ERA5 footnote for Stroudsburg, Pennsylvania, a town neither of them named: it comes from the family's `Home:`
     line in `family.md`. November 1971 there: 131.0 mm, wettest day the 25th (47.2 mm), snowiest the 10th (1.0 cm);
     verdict *context*, not *contradicts*.
   - A calendar footnote (*supports*): Thanksgiving 1971 was Thursday 25 November.
   - June's "heavy rain caused a power outage" was looked up and got no footnote: Jev judged the weather record
     unrelated to the outage. It is listed under "Looked up, no footnote".
5. **Open [the Box folder](https://app.box.com/s/spcu0k9yaat8bhsr5fa4fyyg2aveuhny)**: proves the family's folder is
   the archive and the control panel. `family.md` holds the `Home:` line, `review.md` the ticked merge question,
   `chapters/` the Markdown chapters, `Book.pdf` the typeset book, and `Held for review/` June's private story about
   her sister Ruth, kept out of the book by the family's answer. The Hallorans are fictional, so their edits were
   made by the operator acting as the family and uploaded as new file versions; Ibid read them back like any edit.
6. **Open [/computer](https://ibid-b64qv.sprites.app/computer)**: proves no provider key is on the box. Every provider
   call leaves the Sprite without a key and picks one up at the Sprites gateway; the connector log lists the public
   families' calls (provider, path, status, ms). Also shown: the checkpoint count (one before and one after every
   call), the hourly waker's last wake, and the commit the Sprite runs.
7. **Read [the evals](README.md#evals)** in the README: 0 of 42 different stories merged by mistake (a tuned cosine
   threshold: 11.9%), 0 of 52 false "contradicts" (an LLM from memory: 5), and the honest cost under
   [Honest limits](README.md#honest-limits).

## Going deeper (optional)

- The same data as JSON: [/api/families/hallorans/stories](https://ibid-b64qv.sprites.app/api/families/hallorans/stories),
  [/api/stories/20](https://ibid-b64qv.sprites.app/api/stories/20) (tellings, claims, evidence URLs, footnotes with
  their p, the two-versions row, every Jev decision),
  [/api/computer](https://ibid-b64qv.sprites.app/api/computer),
  [/api/ledger/gateway](https://ibid-b64qv.sprites.app/api/ledger/gateway) (provider, method, path, status, ms; ids
  shown as `:id`) and
  [/api/ledger/decisions?family=hallorans](https://ibid-b64qv.sprites.app/api/ledger/decisions?family=hallorans)
  (each decision's p and what Ibid did: `auto`, `ask`, `skip`, `hold`).
- Open an ERA5 evidence URL from the story JSON yourself; it is the public Open-Meteo archive.
- Run the tests, with no network and no keys (every provider is a fake or mocked HTTP):

  ```
  uv sync
  uv run pytest -q
  ```

  At the current commit: 863 passed, 4 skipped (those need POSIX file modes or bash).
- [CLAIMS.md](CLAIMS.md): every claim in the docs with the test or live check behind it, and what Ibid does not
  claim. [MOCKS.md](MOCKS.md): what is real, simulated or invented.
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): the job pipeline, identity, privacy, the Box rules and the voice path.
