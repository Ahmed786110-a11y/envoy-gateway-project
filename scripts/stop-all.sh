#!/usr/bin/env bash
# Stop this project's containers. With --all, also stop Spark and PostgreSQL.
# Usage:  bash scripts/stop-all.sh [--all]
set -euo pipefail
source "$(dirname "$0")/lib.sh"

log "Stopping gateway, sidecars and backends"
docker compose down

if [ "${1:-}" = "--all" ]; then
  P2_DIR="${P2_DIR:-$ROOT/../spark-etl-project}"
  log "Stopping Spark and PostgreSQL ($P2_DIR)"
  (cd "$P2_DIR" && docker compose stop etl-postgres spark-master spark-worker)
fi
echo "Stopped."
