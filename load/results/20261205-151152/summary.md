# Load test results - run 20261205-151152

Run at 2026-12-05T12:14:25Z on the Docker Compose stack (one laptop).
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
| A-direct-app | 77.3157 | 0.0125 | 0.0210 | [200] 1200  |
| B-sidecar-only | 79.2016 | 0.0142 | 0.0238 | [200] 1200  |
| C-gateway-2 | 78.0038 | 0.0131 | 0.0308 | [200] 1200  |
| D-gateway-1 | 77.7808 | 0.0013 | 0.0189 | [200] 390 ,[503] 810  |
| E-slow-1 | 79.8741 | 0.0024 | 0.5118 | [200] 480 ,[503] 720  |
| F-slow-2 | 69.4295 | 0.5046 | 0.6226 | [200] 1078  |

Median and p95 are reported because latency varies between runs; Spark and
PostgreSQL share the same laptop as the proxies.
