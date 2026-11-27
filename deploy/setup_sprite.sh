#!/usr/bin/env bash
# One-time (and safe to repeat) setup of a Sprite for Ibid.
#   deploy/setup_sprite.sh <sprite-name> [--public | --private]
# The production Sprite "ibid" gets a public URL by default (the public demo line); any other name stays
# org-only unless --public is given. Needs the `sprite` CLI logged in (sprite login / sprite auth setup).
set -euo pipefail

NAME="${1:?usage: deploy/setup_sprite.sh <sprite-name> [--public|--private]}"
VISIBILITY="${2:-}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE=/data/ibid/ibid.env

remote() { sprite exec -s "$NAME" --stdin -- sh -s; }

EXISTING="$(sprite list --json)"
if grep -q "\"$NAME\"" <<<"$EXISTING"; then
  echo "sprite $NAME exists"
else
  sprite create --skip-console "$NAME"
fi

if [ "$VISIBILITY" = "--public" ] || { [ "$VISIBILITY" != "--private" ] && [ "$NAME" = "ibid" ]; }; then
  sprite url update --auth public -s "$NAME"
fi

URL_OUT="$(sprite url -s "$NAME")"
URL="$(grep -Eo 'https://[^[:space:]]+' <<<"$URL_OUT" | head -n 1 || true)"
VERSION="$(git -C "$HERE/.." rev-parse --short HEAD)"
[ -n "$URL" ] || { echo "could not read the Sprite URL from 'sprite url -s $NAME'" >&2; exit 1; }
echo "sprite URL: $URL"

remote <<'SH'
set -eu
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
uv --version
if [ ! -d /data/ibid ]; then
  mkdir -p /data/ibid 2>/dev/null || { sudo mkdir -p /data/ibid && sudo chown "$(id -u):$(id -g)" /data/ibid; }
fi
chmod 700 /data/ibid
SH

"$HERE/deploy.sh" "$NAME" --no-services

# Environment file read by services.sh. Lines other than the two managed ones are kept.
remote <<SH
set -eu
touch $ENV_FILE
keep="\$(grep -v '^IBID_DATA=\|^IBID_SPRITE_URL=\|^IBID_VERSION=' $ENV_FILE || true)"
{ printf 'IBID_DATA=/data/ibid\nIBID_SPRITE_URL=%s\nIBID_VERSION=%s\n' '$URL' '$VERSION'; [ -z "\$keep" ] || printf '%s\n' "\$keep"; } > $ENV_FILE.tmp
mv $ENV_FILE.tmp $ENV_FILE
chmod 600 $ENV_FILE
SH
echo "wrote $ENV_FILE"

# Secrets are generated here, once, before the web app and the worker start together.
remote <<SH
set -eu
export PATH="\$HOME/.local/bin:\$PATH"
cd "\$HOME/ibid"
IBID_DATA=/data/ibid IBID_SPRITE_URL='$URL' uv run --frozen --no-dev python -m ibid.cli init
SH

"$HERE/services.sh" "$NAME"
echo "done: $URL"
