# Load test results - run 20261205-160225

Run at 2026-12-05T13:05:29Z on the Docker Compose stack (one laptop).
Load generator: hey, in a container on the same Docker network.

Configuration used:
- Gateway: local rate limit 100 req/s; circuit breaker max_connections 100, max_pending_requests 50, max_requests 200;
  route /api/ timeout 15 s, 3 retries, per-try timeout 5 s; round robin over sidecars :15001 and :15002
- Sidecars: route timeout 30 s; circuit breaker max_connections 50, max_pending_requests 25, max_requests 100
- Backend: FastAPI + uvicorn (1 process per instance), asyncpg pool of 5 connections to PostgreSQL 16
- Latency scenarios: 1200 requests to /api/tables, 10 clients x 8 req/s = 80 req/s (below the rate limit)
- Throughput scenarios: 15 s, 40 clients x 2 req/s to /api/slow?seconds=0.5

| Scenario | Requests/sec | Median (s) | p95 (s) | Status codes |
|---|---|---|---|---|
| A-direct-app | 76.6428 | 0.0136 | 0.0298 | [200] 1200  |
| B-sidecar-only | 78.6091 | 0.0142 | 0.0262 | [200] 1200  |
| C-gateway-2 | 76.1312 | 0.0121 | 0.0225 | [200] 1200  |
| D-gateway-1 | 77.9953 | 0.0152 | 0.0390 | [200] 1200  |
| E-slow-1 | 75.0554 | 0.5044 | 0.5127 | [200] 1160  |
| F-slow-2 | 74.5370 | 0.5048 | 0.5460 | [200] 1157  |

Median and p95 are reported because latency varies between runs; Spark and
PostgreSQL share the same laptop as the proxies.
