#!/usr/bin/env bash
# Run Sidestash on your Mac without Docker.  Needs uv:  brew install uv
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env. Set PUBLIC_URL and ADMIN_PASSWORD in it, then run ./run-local.sh again."
  exit 1
fi
# Show a generic error if a malformed setting would make Bash print part of a secret.
exec 3>&2
trap 'echo "Could not load .env. Check its syntax and quote values that contain spaces or shell characters." >&3; exit 1' EXIT
set -a
source .env >/dev/null 2>&1
set +a
trap - EXIT
exec 3>&-
export DATA_DIR="$PWD/data" TMPDIR="$PWD/data/tmp"
mkdir -p "$TMPDIR"
echo "Dashboard: http://localhost:8686/admin    Source: http://localhost:8686/source.json"
exec uv run --python 3.12 --with-requirements requirements.txt \
  uvicorn app.main:app --host 0.0.0.0 --port 8686
