#!/usr/bin/env bash
# Push the current commit into a Sprite, install locked dependencies and restart the services.
#   deploy/deploy.sh <sprite-name> [--no-services]
# Uploads `git archive HEAD` (plus an untracked web/dist if one is built) over `sprite exec --stdin`.
set -euo pipefail

NAME="${1:?usage: deploy/deploy.sh <sprite-name> [--no-services]}"
FLAG="${2:-}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"

VERSION="$(git rev-parse --short HEAD)"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "note: uncommitted changes are not deployed (only HEAD $VERSION)" >&2
fi

# Replace the code, keep .venv. Old files of the previous release are removed first.
git archive --format=tar HEAD | sprite exec -s "$NAME" --stdin -- sh -c '
  set -eu
  app="$HOME/ibid"
  mkdir -p "$app"
  cd "$app"
  rm -rf src scripts deploy tests
  tar -x -f -
'

if [ -f web/dist/index.html ] && ! git ls-files --error-unmatch web/dist/index.html >/dev/null 2>&1; then
  tar -c -f - web/dist | sprite exec -s "$NAME" --stdin -- sh -c '
    set -eu
    cd "$HOME/ibid"
    rm -rf web/dist
    tar -x -f -
  '
fi

sprite exec -s "$NAME" --no-stdin -- sh -c "
  set -eu
  export PATH=\"\$HOME/.local/bin:\$PATH\"
  cd \"\$HOME/ibid\"
  uv sync --frozen --no-dev
  if [ -f /data/ibid/ibid.env ]; then
    grep -v '^IBID_VERSION=' /data/ibid/ibid.env > /data/ibid/ibid.env.tmp || true
    echo 'IBID_VERSION=$VERSION' >> /data/ibid/ibid.env.tmp
    mv /data/ibid/ibid.env.tmp /data/ibid/ibid.env
    chmod 600 /data/ibid/ibid.env
  fi
"

if [ "$FLAG" = "--no-services" ]; then
  echo "deployed $VERSION to $NAME (services untouched)"
  exit 0
fi

# Migrate the database and make sure the guestbook family exists before the services start. Safe on every
# deploy: secrets are never regenerated and a re-run prints no secret.
sprite exec -s "$NAME" --stdin -- sh -s <<'SH'
set -eu
export PATH="$HOME/.local/bin:$PATH"
cd "$HOME/ibid"
[ -f /data/ibid/ibid.env ] || { echo "no /data/ibid/ibid.env: run deploy/setup_sprite.sh first" >&2; exit 1; }
set -a
. /data/ibid/ibid.env
set +a
uv run --frozen --no-dev python -m ibid.cli init
SH

# Services read ibid.env when they are created, so re-create them to pick up the new version too.
"$HERE/services.sh" "$NAME"
echo "deployed $VERSION to $NAME"
