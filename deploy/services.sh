#!/usr/bin/env bash
# Create (or re-create) the two Sprite services: `web` (uvicorn on 8080, the Sprite URL's port) and `worker`.
#   deploy/services.sh <sprite-name>
# `sprite-env services create` has no update mode, so an existing service is deleted and created again.
# Both services get the variables in /data/ibid/ibid.env (IBID_DATA, IBID_SPRITE_URL, IBID_VERSION, ...).
set -euo pipefail

NAME="${1:?usage: deploy/services.sh <sprite-name>}"

sprite exec -s "$NAME" --stdin -- sh -s <<'SH'
set -eu
export PATH="$HOME/.local/bin:$PATH"
app="$HOME/ibid"
uv_bin="$(command -v uv)"
envs="$(grep -v '^#' /data/ibid/ibid.env | grep -v '^$' | paste -sd, -)"

recreate() {
  svc="$1"; shift
  if sprite-env services list | grep -q "\"$svc\""; then
    sprite-env services delete "$svc"
  fi
  sprite-env services create "$svc" --cmd "$uv_bin" --dir "$app" --env "$envs" "$@"
}

recreate web --args "run,--frozen,--no-dev,uvicorn,ibid.server:app,--host,0.0.0.0,--port,8080" --http-port 8080
recreate worker --args "run,--frozen,--no-dev,python,-m,ibid.worker"
sprite-env services list
SH
