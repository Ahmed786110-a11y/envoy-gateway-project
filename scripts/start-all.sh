#!/usr/bin/env bash
# Start the full stack.
#   1. Spark and PostgreSQL from the Project 2 stack (the "existing infrastructure")
#   2. Validate the three Envoy configurations
#   3. Start this project: 2 pods (backend + sidecar) and the gateway
#   4. Wait until the gateway reports both backends healthy
# Usage:  bash scripts/start-all.sh
#         P2_DIR=/path/to/spark-etl-project bash scripts/start-all.sh
set -euo pipefail
source "$(dirname "$0")/lib.sh"

P2_DIR="${P2_DIR:-$ROOT/../spark-etl-project}"
[ -f .env ] || { echo "Missing .env - run: cp .env.example .env  and fill in the values"; exit 1; }

log "1/4 Starting Spark and PostgreSQL ($P2_DIR)"
(cd "$P2_DIR" && docker compose up -d etl-postgres spark-master spark-worker)

log "2/4 Validating Envoy configurations"
for f in gateway sidecar-1 sidecar-2; do
  # MSYS_NO_PATHCONV=1 stops Git Bash on Windows from rewriting /cfg/... (a path
  # inside the container) into a Windows path
  MSYS_NO_PATHCONV=1 docker run --rm -v "$HOST_ROOT/envoy:/cfg:ro" "$ENVOY_IMAGE" \
    --mode validate -c "/cfg/$f.yaml" | tail -1
done

log "3/4 Starting gateway, sidecars and backends"
docker compose up -d
# Envoy reads its YAML only at startup: restart the proxies so edited files take effect
docker compose restart gateway sidecar-1 sidecar-2 >/dev/null

log "4/4 Waiting for both backends to be healthy at the gateway"
wait_for_healthy 2 120

cat <<'TXT'

Stack is up.
  Gateway:          http://localhost:10000   (try /api/tables)
  Gateway admin:    http://localhost:9901    (/clusters, /stats, /config_dump)
  Sidecar admins:   http://localhost:9902, http://localhost:9903
  Spark master UI:  http://localhost:8090
TXT
