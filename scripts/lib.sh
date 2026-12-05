#!/usr/bin/env bash
# Shared helpers for the scripts in scripts/ and load/. Source it, don't run it.

# Git Bash on Windows rewrites arguments that start with "/" into Windows
# paths, which breaks commands run inside containers. Turn that off.
export MSYS_NO_PATHCONV=1

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
# A path Docker Desktop understands on Windows (C:/...), plain pwd elsewhere
HOST_ROOT="$(pwd -W 2>/dev/null || pwd)"

GATEWAY="http://localhost:10000"
GATEWAY_ADMIN="http://localhost:9901"
SIDECAR1_ADMIN="http://localhost:9902"
SIDECAR2_ADMIN="http://localhost:9903"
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
