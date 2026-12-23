#!/usr/bin/env bash
# Send the sources to the NAS, build the image there and (re)start the container.
# Needs config/deploy.env on the NAS; see the README.
set -euo pipefail

NAS=${NAS_HOST:-nas}
ROOT=${NAS_DIR:-/volume1/docker/sorbonne-mcp}
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# Only what the build needs is sent. Every delete stays inside $ROOT/app/.
ssh "$NAS" "mkdir -p '$ROOT/app' '$ROOT/config' '$ROOT/data' && chmod 700 '$ROOT/config' '$ROOT/data'"
rsync -az --delete --delete-excluded \
  --exclude=__pycache__/ \
  --include=/pyproject.toml --include=/uv.lock --include=/README.md --include=/.dockerignore \
  --include='/src/***' --include='/deploy/***' --exclude='*' \
  "$REPO_DIR/" "$NAS:$ROOT/app/"

# DSM gives ssh commands a short PATH; Container Manager puts docker in /usr/local/bin.
ssh "$NAS" "bash -s" <<EOF
set -euo pipefail
export PATH="/usr/local/bin:\$PATH" DATA_DIR="$ROOT/data"
set -a
. "$ROOT/config/deploy.env"
set +a
cd "$ROOT/app/deploy"
docker compose build
if [ ! -f "$ROOT/data/config.toml" ]; then
  echo "Built. No account is stored yet: run setup (see the README), then this script again."
  exit 0
fi
docker compose up -d
for _ in \$(seq 30); do
  state=\$(docker inspect -f '{{.State.Status}}' sorbonne-mcp)
  if [ "\$state" = running ] && docker exec sorbonne-mcp python -c \
    "import urllib.request as u; u.urlopen('http://127.0.0.1:8790/health', timeout=5)" 2>/dev/null
  then
    echo "The server is up."
    exit 0
  fi
  sleep 1
done
echo "The server did not start:" >&2
docker logs --tail 20 sorbonne-mcp >&2
exit 1
EOF
