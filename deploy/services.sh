#!/usr/bin/env bash
# Create (or re-create) the two Sprite services: `web` (uvicorn on 8080, the Sprite URL's port) and `worker`.
#   deploy/services.sh <sprite-name>
# `sprite-env services create` has no update mode, so each service is deleted (a missing one is fine) and
# created again. Both run straight from the project's virtualenv, with the variables in /data/ibid/ibid.env
# (IBID_DATA, IBID_SPRITE_URL, IBID_VERSION, ...), so a cold start does not depend on uv or its cache.
set -euo pipefail

NAME="${1:?usage: deploy/services.sh <sprite-name>}"

sprite exec -s "$NAME" --stdin -- sh -s <<'SH'
set -eu
app="$HOME/ibid"
python_bin="$app/.venv/bin/python"
[ -x "$python_bin" ] || { echo "no virtualenv at $app/.venv: run deploy/deploy.sh first" >&2; exit 1; }
envs="$(grep -v '^#' /data/ibid/ibid.env | grep -v '^$' | paste -sd, -)"

recreate() {
  svc="$1"; shift
  sprite-env services delete "$svc" >/dev/null 2>&1 || true
  sprite-env services create "$svc" --cmd "$python_bin" --dir "$app" --env "$envs" --no-stream "$@"
}

recreate web --args "-m,uvicorn,ibid.server:app,--host,0.0.0.0,--port,8080" --http-port 8080
recreate worker --args "-m,ibid.worker"
sprite-env services list
SH
