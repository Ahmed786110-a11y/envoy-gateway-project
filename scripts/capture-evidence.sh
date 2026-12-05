#!/usr/bin/env bash
# Demonstrate every scenario the brief asks for and save the evidence:
#   evidence/access-logs/      one file per scenario: the curl result plus the
#                              matching access-log line from each proxy
#   evidence/clusters-output/  gateway /clusters: healthy, unhealthy, recovered
#   evidence/admin/            /server_info, /listeners, /clusters, /stats,
#                              /config_dump and /stats/prometheus for all 3 proxies
#   evidence/stats-counters.txt  the counters from Section 9.2 of the brief
#
# Takes about 4 minutes. The stack must be running (scripts/start-all.sh).
# Usage:  bash scripts/capture-evidence.sh
set -uo pipefail
source "$(dirname "$0")/lib.sh"

EVIDENCE="$ROOT/evidence"
mkdir -p "$EVIDENCE/access-logs" "$EVIDENCE/clusters-output" "$EVIDENCE/admin"

wait_for_healthy 2 60 || { echo "Start the stack first: bash scripts/start-all.sh"; exit 1; }

# evidence_request <file> <description> <curl arguments...>
evidence_request() {
  local file="$EVIDENCE/access-logs/$1" desc="$2"; shift 2
  local headers body errors code time rid
  headers="$(mktemp)"; body="$(mktemp)"; errors="$(mktemp)"
  read -r code time < <(curl -sS -o "$body" -D "$headers" -w '%{http_code} %{time_total}' "$@" 2>"$errors")
  rid="$(grep -i '^x-request-id:' "$headers" | tail -1 | awk '{print $2}' | tr -d '\r')"
  {
    echo "# $desc"
    echo "# command:  curl $*"
    echo "# run at:   $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "# client:   HTTP $code after ${time}s"
    if [ -s "$errors" ]; then echo "# curl:     $(cat "$errors")"; fi
    echo
    echo "## Response headers"
    tr -d '\r' < "$headers"
    echo "## Response body (first 600 bytes)"
    head -c 600 "$body"; echo
    echo
    echo "## Access-log lines carrying x-request-id: ${rid:-none}"
    echo "## (\"proxy\":\"gateway\" = the edge gateway; \"proxy\":\"sidecar\" = a sidecar, named by \"sidecar\")"
    [ -n "$rid" ] && log_lines_for "$rid"
  } > "$file"
  rm -f "$headers" "$body" "$errors"
  printf '  %-34s HTTP %s  %ss\n' "$(basename "$file")" "$code" "$time"
}

clusters_snapshot() {   # clusters_snapshot <file> <description>
  { echo "# $2"; echo "# run at: $(date -u +%Y-%m-%dT%H:%M:%SZ)"; echo
    curl -s "$GATEWAY_ADMIN/clusters" | grep -E "health_flags|rq_success|rq_error|rq_active|rq_total|cx_active"
  } > "$EVIDENCE/clusters-output/$1"
  echo "  saved clusters-output/$1"
}

# ---------------------------------------------------------------------------
log "Admin interface of each proxy"
for proxy in gateway:9901 sidecar-1:9902 sidecar-2:9903; do
  name="${proxy%%:*}"; port="${proxy##*:}"; dir="$EVIDENCE/admin/$name"; mkdir -p "$dir"
  curl -s "http://127.0.0.1:$port/server_info"              > "$dir/server_info.json"
  curl -s "http://127.0.0.1:$port/listeners"                > "$dir/listeners.txt"
  curl -s "http://127.0.0.1:$port/clusters"                 > "$dir/clusters.txt"
  curl -s "http://127.0.0.1:$port/stats?filter=upstream_rq" > "$dir/stats_upstream_rq.txt"
  curl -s "http://127.0.0.1:$port/config_dump"              > "$dir/config_dump.json"
  curl -s "http://127.0.0.1:$port/stats/prometheus"         > "$dir/stats_prometheus.txt"
  echo "  saved admin/$name/"
done
clusters_snapshot 01-both-healthy.txt "Both backends healthy"

# ---------------------------------------------------------------------------
log "Requests through the gateway"
evidence_request 01-success.log "Successful request through gateway and sidecar" \
  "$GATEWAY/api/tables"
evidence_request 02-retried-503.log "Retried request: backend answers 503, gateway retries 3 times (flag URX)" \
  "$GATEWAY/api/fail?code=503"
evidence_request 03-timeout.log "Gateway timeout: 5 s per try, 15 s total (flag UT, HTTP 504)" \
  "$GATEWAY/api/slow?seconds=20"
evidence_request 04-rejected-query-not-retried.log "Rejected query: 400 from the backend, NOT retried" \
  -X POST "$GATEWAY/api/query" -H "content-type: application/json" \
  --data-binary '{"sql":"DELETE FROM customers"}'
evidence_request 05-query.log "Read-only query through both proxies" \
  -X POST "$GATEWAY/api/query" -H "content-type: application/json" \
  --data-binary '{"sql":"SELECT customer_type, COUNT(*) AS customers FROM customers GROUP BY 1 ORDER BY 1"}'
evidence_request 06-no-route.log "Path with no route: 404 from the gateway itself (flag NR)" \
  "$GATEWAY/not-an-api-path"
evidence_request 07-maintenance-direct-response.log "Bonus: maintenance page served by Envoy (direct_response), no backend" \
  "$GATEWAY/maintenance"

# ---------------------------------------------------------------------------
log "Load balancing (X-Backend-Instance on 10 requests)"
instance_headers() {   # instance_headers N: X-Backend-Instance of N requests, then a count
  local lines
  lines="$(for _ in $(seq 1 "$1"); do
    curl -s -o /dev/null -D - "$GATEWAY/api/tables" | grep -i '^x-backend-instance' | tr -d '\r'
  done)"
  echo "$lines"
  echo "## count per instance"
  echo "$lines" | sort | uniq -c
}
{
  echo "# 10 requests to /api/tables through the gateway, run at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  instance_headers 10
} > "$EVIDENCE/access-logs/08-load-balancing.log"
tail -3 "$EVIDENCE/access-logs/08-load-balancing.log"

# ---------------------------------------------------------------------------
log "Rate limiting: a burst of 500 requests, 50 at a time"
{
  echo "# hey -n 500 -c 50 $GATEWAY/api/tables   (token bucket: 100 requests per second)"
  docker compose run --rm -T loadgen -n 500 -c 50 http://gateway:10000/api/tables 2>&1 \
    | sed -n '/Summary/,/Requests\/sec/p;/Status code distribution/,/^$/p'
  echo "## One rate-limited request in the gateway access log (flag RL)"
  sleep 2
  docker compose logs --no-log-prefix gateway | grep '"RL"' | tail -1
} > "$EVIDENCE/access-logs/09-rate-limited.log"
grep -A3 "Status code" "$EVIDENCE/access-logs/09-rate-limited.log"
sleep 2   # let the token bucket refill

# ---------------------------------------------------------------------------
log "Circuit breaker: 250 clients, each 1 request/s, to a 4-second endpoint"
cb_start="$(now_utc)"
{
  echo "# hey -z 8s -c 250 -q 1 $GATEWAY/api/slow?seconds=4"
  echo "# Circuit breakers: gateway max_connections 100 + max_pending_requests 50;"
  echo "# each sidecar max_connections 50 + max_pending_requests 25. Requests beyond"
  echo "# the limits are refused at once with HTTP 503 and response flag UO."
  docker compose run --rm -T loadgen -z 8s -c 250 -q 1 -t 30 "http://gateway:10000/api/slow?seconds=4" 2>&1 \
    | sed -n '/Status code distribution/,/^$/p'
  sleep 2
  echo "## Access-log lines during the test, by proxy / status / response flags"
  flag_summary "$cb_start"
  echo "## One overflowed request (flag UO), from whichever proxy refused it"
  docker compose logs --no-log-prefix gateway sidecar-1 sidecar-2 | grep '"UO"' | tail -1
  echo "## Circuit-breaker counters"
  echo "# gateway:"
  curl -s "$GATEWAY_ADMIN/stats" | grep -E "backend_cluster\.(upstream_rq_pending_overflow|upstream_cx_overflow):"
  for p in 9902 9903; do
    echo "# sidecar admin :$p"
    curl -s "http://127.0.0.1:$p/stats" | grep -E "local_app\.(upstream_rq_pending_overflow|upstream_cx_overflow):"
  done
} > "$EVIDENCE/access-logs/10-circuit-breaker.log"
grep -A4 "Status code" "$EVIDENCE/access-logs/10-circuit-breaker.log"
sleep 5

# ---------------------------------------------------------------------------
log "Failover: instance 2's application stopped"
docker compose stop backend-2 >/dev/null
wait_for_unhealthy 1 60
clusters_snapshot 02-instance-2-unhealthy.txt "backend-2 stopped: its endpoint (15002) fails health checks"
{
  echo "# backend-2 stopped; 10 requests through the gateway, run at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  instance_headers 10
} > "$EVIDENCE/access-logs/11-failover-one-instance-down.log"
tail -2 "$EVIDENCE/access-logs/11-failover-one-instance-down.log"
docker compose start backend-2 >/dev/null
wait_for_healthy 2 90
clusters_snapshot 03-instance-2-recovered.txt "backend-2 started again: endpoint healthy, back in rotation"

# ---------------------------------------------------------------------------
log "Dead backends: both applications stopped, sidecars still running"
docker compose stop backend-1 backend-2 >/dev/null
evidence_request 12-dead-backend-before-detection.log \
  "Both apps just stopped, health checks have not noticed yet: each sidecar fails to connect (UF), the gateway retries and gives up (URX)" \
  "$GATEWAY/api/tables"
wait_for_unhealthy 0 60
clusters_snapshot 04-both-unhealthy.txt "Both apps stopped: no healthy endpoint"
evidence_request 13-dead-backend-no-healthy-upstream.log \
  "Both endpoints ejected: the gateway answers 503 at once without trying (flag UH)" \
  "$GATEWAY/api/tables"
docker compose start backend-1 backend-2 >/dev/null
wait_for_healthy 2 90
clusters_snapshot 05-both-recovered.txt "Both apps started again: endpoints healthy"

# ---------------------------------------------------------------------------
log "Counters from Section 9.2"
{
  echo "# Gateway counters at $(date -u +%Y-%m-%dT%H:%M:%SZ) (since the gateway last started; taken before the sidecar-restart scenario)"
  curl -s "$GATEWAY_ADMIN/stats" | grep -E "^(cluster\.backend_cluster\.(upstream_rq_total|upstream_rq_retry|upstream_rq_pending_overflow|upstream_rq_timeout|health_check\.failure)|http\.edge_http\.downstream_rq_total|edge_rate_limiter\.http_local_rate_limit\.rate_limited):"
  echo
  echo "# Sidecar counters (requests each sidecar received and sent to its app)"
  for p in 9902 9903; do
    echo "## sidecar admin :$p"
    curl -s "http://127.0.0.1:$p/stats" | grep -E "^(http\.inbound_http\.downstream_rq_total|cluster\.local_app\.(upstream_rq_total|health_check\.failure)):"
  done
} > "$EVIDENCE/stats-counters.txt"
cat "$EVIDENCE/stats-counters.txt"

# ---------------------------------------------------------------------------
log "Sidecars stopped: the gateway cannot even connect (flag UF)"
docker compose stop sidecar-1 sidecar-2 >/dev/null
evidence_request 14-sidecar-down-connect-failure.log \
  "Both sidecars stopped: TCP connect to 15001/15002 fails (UF); retries on connect-failure run out (URX)" \
  "$GATEWAY/api/tables"
docker compose start sidecar-1 sidecar-2 >/dev/null
wait_for_healthy 2 90

log "Done. Evidence saved under evidence/"
