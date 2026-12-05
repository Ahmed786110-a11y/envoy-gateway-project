#!/usr/bin/env bash
# Load tests with hey, run from containers on the Docker network.
#
# Latency of one request path at a steady 80 requests/second (10 clients x 8 req/s,
# below the gateway's 100 req/s rate limit, so the limiter does not distort it):
#   A  app directly       127.0.0.1:8000 inside pod-1   (no proxy)
#   B  sidecar only       127.0.0.1:15001 inside pod-1  (1 proxy)
#   C  gateway, 2 inst.   gateway:10000                  (2 proxies, load-balanced)
#   D  gateway, 1 inst.   gateway:10000 with backend-2 stopped
# Throughput, one instance versus two, at a load the backends feel:
#   E/F gateway, 1 vs 2 instances, /api/slow?seconds=0.5, 40 clients x 2 req/s
#
# Results: load/results/<timestamp>/  - full hey output per scenario + summary.md
# Usage:   bash load/run-load-test.sh            (stack running: scripts/start-all.sh)
set -uo pipefail
source "$(dirname "$0")/../scripts/lib.sh"

RUN="$(date +%Y%m%d-%H%M%S)"
OUT="$ROOT/load/results/$RUN"
mkdir -p "$OUT"
N=1200          # requests per latency scenario (15 s at 80 req/s)
PATH_UNDER_TEST="/api/tables"

wait_for_healthy 2 90 || { echo "Start the stack first: bash scripts/start-all.sh"; exit 1; }

# scenario <id> <title> <loadgen service> <hey arguments...>
scenario() {
  local id="$1" title="$2" svc="$3" start; shift 3
  log "$id  $title"
  start="$(now_utc)"
  {
    echo "# $id  $title"
    echo "# run at: $start"
    echo "# command: hey $*"
    echo
    docker compose run --rm -T "$svc" "$@" 2>&1
    echo
    echo "## Access-log lines during this scenario, by proxy / status / Envoy response flags"
    echo "## (shows WHICH proxy answered any non-200, and why)"
    sleep 2
    flag_summary "$start"
  } > "$OUT/$id.txt"
  sed -n '/Requests\/sec/p;/50% in/p;/95% in/p;/Status code distribution/,/^$/p' "$OUT/$id.txt"
  sed -n '/## Access-log lines during/,$p' "$OUT/$id.txt" | tail -n +3 | head -8
  sleep 3   # let the token bucket refill between scenarios
}

# value <file> <pattern>: pull a number out of hey's report
value() { grep -m1 "$2" "$1" | awk '{for (i=1;i<=NF;i++) if ($i ~ /^[0-9.]+$/) {print $i; exit}}'; }
codes() { sed -n '/Status code distribution/,/^$/p' "$1" | grep '\[' | sed 's/^ *//;s/responses//;s/\t/ /g' | tr -s ' ' | paste -sd ',' -; }

# ---------------------------------------------------------------------------
scenario A-direct-app   "App directly (no proxy)"        loadgen-pod1 -n $N -c 10 -q 8 "http://127.0.0.1:8000$PATH_UNDER_TEST"
scenario B-sidecar-only "Through the sidecar only"       loadgen-pod1 -n $N -c 10 -q 8 "http://127.0.0.1:15001$PATH_UNDER_TEST"
scenario C-gateway-2    "Gateway + sidecars, 2 instances" loadgen     -n $N -c 10 -q 8 "http://gateway:10000$PATH_UNDER_TEST"
scenario F-slow-2       "Gateway, 2 instances, 0.5 s endpoint" loadgen -z 15s -c 40 -q 2 -t 20 "http://gateway:10000/api/slow?seconds=0.5"

log "Stopping backend-2 for the one-instance runs"
docker compose stop backend-2 >/dev/null
wait_for_unhealthy 1 60
scenario D-gateway-1    "Gateway + sidecar, 1 instance"  loadgen     -n $N -c 10 -q 8 "http://gateway:10000$PATH_UNDER_TEST"
scenario E-slow-1       "Gateway, 1 instance, 0.5 s endpoint" loadgen -z 15s -c 40 -q 2 -t 20 "http://gateway:10000/api/slow?seconds=0.5"
docker compose start backend-2 >/dev/null
wait_for_healthy 2 90

# ---------------------------------------------------------------------------
{
  echo "# Load test results - run $RUN"
  echo
  echo "Run at $(date -u +%Y-%m-%dT%H:%M:%SZ) on the Docker Compose stack (one laptop)."
  echo "Load generator: hey, in a container on the same Docker network."
  echo
  echo "Configuration used:"
  echo "- Gateway: local rate limit 100 req/s; circuit breaker max_connections 100, max_pending_requests 50, max_requests 200;"
  echo "  route /api/ timeout 15 s, 3 retries, per-try timeout 5 s; round robin over sidecars :15001 and :15002"
  echo "- Sidecars: route timeout 30 s; circuit breaker max_connections 50, max_pending_requests 25, max_requests 100"
  echo "- Backend: FastAPI + uvicorn (1 process per instance), asyncpg pool of 5 connections to PostgreSQL 16"
  echo "- Latency scenarios: $N requests to $PATH_UNDER_TEST, 10 clients x 8 req/s = 80 req/s (below the rate limit)"
  echo "- Throughput scenarios: 15 s, 40 clients x 2 req/s to /api/slow?seconds=0.5"
  echo
  echo "| Scenario | Requests/sec | Median (s) | p95 (s) | Status codes |"
  echo "|---|---|---|---|---|"
  for f in "$OUT"/*.txt; do
    printf '| %s | %s | %s | %s | %s |\n' "$(basename "$f" .txt)" \
      "$(value "$f" 'Requests/sec')" "$(value "$f" '50% in')" "$(value "$f" '95% in')" "$(codes "$f")"
  done
  echo
  echo "Median and p95 are reported because latency varies between runs; Spark and"
  echo "PostgreSQL share the same laptop as the proxies."
} > "$OUT/summary.md"

log "Summary ($OUT/summary.md)"
cat "$OUT/summary.md"
