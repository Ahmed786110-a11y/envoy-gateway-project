# Load test results - run 20261205-154351

Run at 2026-12-05T12:46:52Z on the Docker Compose stack (one laptop).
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
| A-direct-app | 79.2347 | 0.0137 | 0.0266 | [200] 1200  |
| B-sidecar-only | 78.5933 | 0.0147 | 0.0297 | [200] 1200  |
| C-gateway-2 | 77.9873 | 0.0136 | 0.0263 | [200] 1200  |
| D-gateway-1 | 78.6002 | 0.0147 | 0.0252 | [200] 1200  |
| E-slow-1 | 79.8923 | 0.5035 | 0.5336 | [200] 698 ,[503] 502  |
| F-slow-2 | 72.6965 | 0.5048 | 0.5765 | [200] 1124  |

Median and p95 are reported because latency varies between runs; Spark and
PostgreSQL share the same laptop as the proxies.
