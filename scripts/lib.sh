#!/usr/bin/env bash
# shellcheck disable=SC2034  # variables here are used by the scripts that source this file
# Shared helpers for the scripts in scripts/ and load/. Source it, don't run it.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
# A path Docker Desktop understands on Windows (C:/...), plain pwd elsewhere
HOST_ROOT="$(pwd -W 2>/dev/null || pwd)"

# 127.0.0.1 rather than "localhost", so no tool tries IPv6 first
GATEWAY="http://127.0.0.1:10000"
GATEWAY_ADMIN="http://127.0.0.1:9901"
export GATEWAY GATEWAY_ADMIN
ENVOY_IMAGE="envoyproxy/envoy:v1.31-latest"

log() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

# Number of healthy endpoints in the gateway's backend_cluster
healthy_endpoints() {
  curl -s --max-time 3 "$GATEWAY_ADMIN/clusters" 2>/dev/null \
    | grep -c "^backend_cluster::.*::health_flags::healthy" || true
}

# wait_for_healthy N [timeout_seconds]: wait until N backend endpoints are healthy
wait_for_healthy() {
  local want="$1" timeout="${2:-90}" waited=0
  while [ "$(healthy_endpoints)" -lt "$want" ]; do
    if [ "$waited" -ge "$timeout" ]; then
      echo "Timed out after ${timeout}s waiting for $want healthy endpoint(s); have $(healthy_endpoints)."
      return 1
    fi
    sleep 3; waited=$((waited + 3))
  done
  echo "$want endpoint(s) healthy after ~${waited}s"
}

# wait_for_unhealthy N [timeout]: wait until at most N endpoints are healthy
wait_for_unhealthy() {
  local most="$1" timeout="${2:-60}" waited=0
  while [ "$(healthy_endpoints)" -gt "$most" ]; do
    if [ "$waited" -ge "$timeout" ]; then echo "Timed out waiting"; return 1; fi
    sleep 2; waited=$((waited + 2))
  done
  echo "endpoint(s) marked unhealthy after ~${waited}s"
}

# Access-log lines (gateway + both sidecars) that carry a given request id
log_lines_for() {
  sleep 2   # Envoy flushes access logs about once a second
  docker compose logs --no-log-prefix gateway sidecar-1 sidecar-2 2>/dev/null | grep -F "$1" || true
}

# flag_summary <since>: count access-log lines by proxy, status code and Envoy
# response flags (health-check requests left out), for all three proxies
flag_summary() {
  docker compose logs --since "$1" --no-log-prefix gateway sidecar-1 sidecar-2 2>/dev/null \
    | grep '"response_code"' | grep -v '"path":"/health"' \
    | awk '{
        proxy = "?"; code = "?"; flags = "?"
        if (match($0, /"sidecar":"[^"]*"/))        proxy = "sidecar " substr($0, RSTART+11, RLENGTH-12)
        else if (match($0, /"proxy":"[^"]*"/))     proxy = substr($0, RSTART+9, RLENGTH-10)
        if (match($0, /"response_code":[0-9]+/))   code = substr($0, RSTART+16, RLENGTH-16)
        if (match($0, /"response_flags":"[^"]*"/)) flags = substr($0, RSTART+18, RLENGTH-19)
        printf "%-20s HTTP %-4s flags %s\n", proxy, code, flags
      }' \
    | sort | uniq -c | sort -rn
}

now_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }
