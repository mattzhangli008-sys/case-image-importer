#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$SCRIPT_DIR"

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example. Review IMPORT_HOST_ROOT before restarting."
fi

# `restart` only affects containers that already exist.  `up -d` also creates
# the service on the first run and reconciles Compose configuration changes.
docker compose up -d
docker compose ps
