#!/bin/sh
set -eu
cd "$(dirname "$0")"
docker compose up --build --wait -d
docker compose exec -T api python -m backend.access --origin "${QA_PUBLIC_ORIGIN:-http://127.0.0.1:${QA_PORT:-8080}}"

