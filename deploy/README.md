# Ibid operator runbook

Ibid runs on one Fly.io Sprite: a web app (uvicorn on 8080, the Sprite URL), a worker, and a SQLite file
under `/data/ibid`. Every provider is reached through the Sprites gateway, so no provider key is ever
stored on the Sprite. Nothing in this directory contains a secret.

## 1. Accounts

- Fly.io with Sprites enabled, and the `sprite` CLI logged in (`sprite login`, or `sprite auth setup --token ...` in CI).
  CLI reference: https://docs.fly.io/sprites/cli/commands.md
- ElevenLabs (Conversational AI), Twilio (a voice number), Ollama Cloud, Typesafe (Jev), Pinecone, Box, Apify.
- A Fly org slug for the hourly waker Machine (`IBID_FLY_ORG`).

## 2. Connectors (Fly dashboard, Sprites, Connectors)

Create one connector per provider and attach each to the Sprite. The slug must match exactly:

| connector | slug |
|---|---|
| Ollama Cloud | `ollama` |
| Typesafe | `typesafe` |
| Pinecone | `pinecone` |
| Box | `box` |
| Apify | `apify` |
| ElevenLabs | `elevenlabs` |
| Fly Machines (Custom API preset, base `https://api.machines.dev`, `Authorization: FlyV1 <token>`) | `custom_api` |

Connection ids are discovered from `GET https://api.sprites.dev/v1/gateway/list` at boot and cached; to pin
one, set `IBID_CONNECTION_IDS__<provider>=<id>` in `/data/ibid/ibid.env`.

## 3. Create and deploy the Sprite

```
deploy/setup_sprite.sh ibid-dev          # org-only URL
deploy/setup_sprite.sh ibid              # production: URL auth public
```

It creates the Sprite if missing, sets `sprite url update --auth public` for `ibid`, installs uv, creates
`/data/ibid`, uploads HEAD, runs `uv sync --frozen`, writes `/data/ibid/ibid.env` (`IBID_DATA`,
`IBID_SPRITE_URL`, `IBID_VERSION`), runs `python -m ibid.cli init` once (creates the database,
`secrets.json` and the `guestbook` family before the services start; prints the operator steps with the
derived el-init bearer), and creates the `web` and `worker` services.

Later releases: `deploy/deploy.sh <name>` (push HEAD, sync, run `ibid.cli init` again, which migrates the database
and prints no secret, then re-create services). Services only:
`deploy/services.sh <name>`. Services docs: https://docs.fly.io/sprites/concepts/services.md.

Reading the admin secret (needed for every `/api/setup/*` call below), on the Sprite:

```
sprite exec -s <name> -- python3 -c "import json;print(json.load(open('/data/ibid/secrets.json'))['admin'])"
```

Keep it in your shell only; never paste it into a ticket or chat.

## 4. Set the connectors up and prove them

```
sprite exec -s ibid-dev --dir /home/sprite/ibid -- sh -c 'export IBID_DATA=/data/ibid IBID_FLY_ORG=<org>; ~/.local/bin/uv run --no-dev python scripts/smoke.py'
```

Add `--write` to also exercise Pinecone upsert and Box upload/version. Every required row must read `ok`.
Also run (admin only) `GET /api/debug/headers` through the public URL. The Sprites proxy sets
`sprite-client-ip` and overwrites any value a client sends (checked live by sending a forged one), while it only
appends to `x-forwarded-for`; so put `IBID_TRUST_PROXY_IP=true` in `ibid.env` and the per-IP session limit keys on
`Sprite-Client-IP`. Only the one header `IBID_PROXY_IP_HEADER` names is read (default `sprite-client-ip`; set
`fly-client-ip` behind Fly's edge), never a second one the proxy leaves alone. Without it every browser caller shares one address and
the per-IP session limit becomes a global one.

## 5. ElevenLabs

1. Import the Twilio number in ElevenLabs (Phone numbers, Import from Twilio) and note its phone number id.
2. Create a workspace secret holding Ibid's LLM bearer: its value is the `llm` entry of `secrets.json`
   (read it the same way as the admin secret). The ElevenLabs connector does not allow the secrets
   endpoint, so create it in the ElevenLabs dashboard, or from your own machine with your ElevenLabs key
   (`POST https://api.elevenlabs.io/v1/convai/secrets` with `{"type":"new","name":...,"value":...}`).
   Note the secret id.
3. Create the agent and assign the number:
   ```
   curl -X POST $URL/api/setup/agent -H "Authorization: Bearer <admin>" -H 'Content-Type: application/json' \
        -d '{"voice_id":"<voice>","llm_secret_id":"<secret id>","phone_number_id":"<number id>"}'
   ```
4. Conversation initiation webhook: in the agent's security settings set the URL to `$URL/hooks/el-init` and
   add a workspace-secret header `Authorization` whose value is the el-init bearer printed by `ibid.cli init`
   (or `GET $URL/api/setup/el-init-secret` with the admin bearer). The bearer is a derived key: the init
   secret itself never leaves the Sprite.
5. The agent is created with authentication on (`platform_settings.auth.enable_auth: true`, the field the
   ElevenLabs create-agent reference documents: "starting a conversation with an agent will require a signed
   token"), so a browser call needs the signed URL `/api/call/session` hands out with its guest token. Every
   opening tells the caller the call is recorded (guests: that what they share may appear on a public page and
   in a public book). Live smoke checks: a session from `/api/call/session` connects; a test call started from
   the ElevenLabs dashboard is refused, or if it gets through, ingest parks it as an `unsigned session` (see
   `/api/admin/notes`); inbound and outbound phone calls still connect with authentication on.

Without a phone number, skip steps 1 and 4 and leave `phone_number_id` out of step 3: browser calls work on their
own. The public deployment runs this way.

## 6. Waker

An hourly Fly Machine calls `POST /hooks/wake`, which only queues work:

```
curl -X POST $URL/api/setup/waker -H "Authorization: Bearer <admin>" -H 'Content-Type: application/json' \
     -d '{"org_slug":"<fly org>"}'
```

The Fly app is named `ibid-waker-<org>` unless the body gives `"app"`; the public deployment's is `ibid-prod-waker`.

## 7. Families and the guestbook

Every guest (a browser session from the public page, or a phone caller Ibid does not know) is filed under the
family with slug `guestbook`, and nowhere else: while it is missing, guest calls fail to ingest (and are retried
on later polls) instead of landing in another public family. `ibid.cli init` creates it (public, label "Stories from callers to the public
demo line", memory namespace `guestbook`); it only needs a Box folder:

```
uv run python -m ibid.cli family add guestbook Guestbook --public --create-box-folder
```

`--create-box-folder` makes `Ibid — <name>` at the root of the Box connector's account (reused if it exists);
`--box-folder <id>` uses a folder you made and shared with that account as editor instead. Other families the
same way, private unless `--public`:

```
uv run python -m ibid.cli family add smiths "Smith" --home "Stroudsburg, Pennsylvania" --create-box-folder
uv run python -m ibid.cli family list
```

`family add` is safe to repeat: it fills in what is missing (memory namespace = slug, the Box folder) and never
moves a family to another Box folder. The guestbook's `family.md` is not read for narrators (nobody is phoned from
it), and its book is titled "The Ibid guestbook". The first wake after that queues a Box sync; chapters,
`review.md` and `Book.pdf` appear in the folder.

`--home` is optional. A family can also write it themselves as a line of its own in `family.md`
(`Home: Stroudsburg, Pennsylvania`). When a story names no town, Ibid looks up the weather there, and the
footnote says the place came from `family.md`. Adding or changing the line re-checks the weather for those stories
on the next sync. The guestbook has no home.

Notes Ibid leaves for a family (a line in `family.md` or `questions.md` it could not use, a wrong number, a
paused narrator, a call it set aside, a chapter or book it would not overwrite) appear under "Notes from Ibid" at
the end of that family's `review.md`. The operator's view of the same across families, plus outbound calls that
may have rung:

```
curl $URL/api/admin/notes -H "Authorization: Bearer <admin>"
```

A call Ibid set aside (parked) can be filed under a narrator you choose; ingest then runs as for any call,
without the caller-ID and identity checks:

```
curl -X POST $URL/api/admin/calls/<conversation id>/unpark -H "Authorization: Bearer <admin>" \
     -H 'Content-Type: application/json' -d '{"narrator_id": <id>}'
```

## 7b. The Halloran demo family (fictional, simulated narrators)

Run on the Sprite from the repo root, after the Sprite works end to end (section 4). Stop the worker first: the
demo runs the job queue itself and refuses to start while a job is running.

```
sprite-env services stop worker
uv run python -m demo.run --pilot      # conversation 1 only; prints the estimate next to the usage it observed
uv run python -m demo.run              # all six, in order; skips what is already ingested
sprite-env services start worker
```

- Cost cap: a full run is estimated at about $2.04 and the default cap is **$2.50**. The run refuses to start when
  its estimate is over the cap; raise it deliberately with `IBID_DEMO_MAX_USD=3.00 uv run python -m demo.run`.
  The rates in `demo/cost.py` are unmeasured guesses; correct them only from a pilot's printed figures.
- Delete `demo/transcripts/01-walt-flood.json` and the pilot's DB rows (`--reset`) if the pilot conversation is not
  good enough; re-running without `--reset` reuses saved transcripts instead of paying again. `--reset` also starts
  a new Box folder (`... — reset N`) and leaves the old one as it was (delete it in Box by hand); the old story,
  telling and review ids are never given to new rows, so nothing from the pilot can reappear in the book.
- `uv run python -m demo.seed` only re-ingests transcripts already saved in `demo/transcripts/`.
- Afterwards check the Box folder `Ibid — The Hallorans (fictional demo)` (after a reset, its newest `— reset N`
  copy): chapters, a merged retelling, a two-versions
  block, the ERA5 footnotes, `Book.pdf` (its title page carries the fictional label).

## 8. Checks after a deploy

- `GET $URL/healthz` returns `{"ok": true}`.
- `GET $URL/api/computer` lists the connectors by name, job counts, checkpoints, last wake.
- `GET $URL/api/families/guestbook` returns the guestbook family (and `/api/families/hallorans` the fictional demo
  family once seeded); any private family is a 404 without the admin bearer.
