# Sidecar and Observability

Configurations: [`envoy/sidecar-1.yaml`](../envoy/sidecar-1.yaml), [`envoy/sidecar-2.yaml`](../envoy/sidecar-2.yaml). The two files differ only in the 10 lines marked `# <-- instance`: admin port, node id, listener port, log name and app port.

## 1. What the sidecar does

```
inbound_listener 0.0.0.0:1500N
└── http_connection_manager (stat_prefix inbound_http)
    ├── preserve_external_request_id: true   keep the gateway's x-request-id (do not make a new one)
    ├── access_log → stdout, JSON             proxy "sidecar", sidecar "instance-N"
    └── route "/" → cluster local_app, timeout 30 s
cluster local_app: STATIC 127.0.0.1:800N, connect_timeout 1 s
    ├── circuit breaker: max_connections 50, max_pending_requests 25, max_requests 100
    └── health check GET /health: timeout 2 s, interval 5 s (no_traffic_interval 5 s),
        3 unhealthy / 2 healthy, retriable_statuses 500–599
```

The app binds **127.0.0.1** inside its pod, so the sidecar is the only way in. Every request to an instance, from the gateway, a test or a load generator, passes through it and is logged, health-gated and limited the same way.

## 2. Four proofs that the sidecar is in the path

1. **The app is not reachable from outside its pod.** Port 8000/8001 is not published, and the app listens on 127.0.0.1. Load scenario A had to run `hey` *inside* pod-1 (`loadgen-pod1`, `network_mode: service:pod-1`) to reach it at all.
2. **Every gateway request has a matching sidecar log line with the same `x-request-id`.** See section 4. `preserve_external_request_id` keeps the gateway's id.
3. **The sidecar sees the app's address as its upstream.** The sidecar logs `"upstream_host":"127.0.0.1:8001"`, while the gateway logs the sidecar's address, `"upstream_host":"172.18.0.7:15002"`.
4. **The sidecar fails on its own when the app is gone.** With the apps stopped and the sidecars running, the **sidecars** answered 503 with flag **UF**, because their connects to 127.0.0.1 were refused ([`12-dead-backend-before-detection.log`](../evidence/access-logs/12-dead-backend-before-detection.log)). With the sidecars stopped instead, the **gateway** logged `URX,UF`, because its connects to :15001/:15002 were refused ([`14-sidecar-down-connect-failure.log`](../evidence/access-logs/14-sidecar-down-connect-failure.log)).

## 3. Admin endpoints (all three proxies)

The admin interface is published **only on the host's loopback**: `127.0.0.1:9901` (gateway), `127.0.0.1:9902` (sidecar-1) and `127.0.0.1:9903` (sidecar-2). `scripts/capture-evidence.sh` saved every endpoint for every proxy under [`evidence/admin/`](../evidence/admin/):

| Endpoint | File | What it shows here |
|---|---|---|
| `/server_info` | `server_info.json` | `"version": ".../1.31.10/Clean/RELEASE/BoringSSL"`, `"state": "LIVE"`, uptime, `config_path` (`/etc/envoy/gateway.yaml` or `/etc/envoy/sidecar.yaml`) |
| `/listeners` | `listeners.txt` | `edge_listener::0.0.0.0:10000`; `inbound_listener::0.0.0.0:15001`; `inbound_listener::0.0.0.0:15002` |
| `/clusters` | `clusters.txt` | Per endpoint: `health_flags`, `cx_active`, `rq_total`, `rq_success`, `rq_error`; per cluster: circuit-breaker limits (`max_connections::100` etc.) |
| `/stats?filter=upstream_rq` | `stats_upstream_rq.txt` | `upstream_rq_total`, `_2xx`, `_5xx`, `_retry`, `_timeout`, `_pending_overflow`, latency percentiles |
| `/config_dump` | `config_dump.json` | The full effective configuration (about 92 KB for the gateway, 80 KB per sidecar) |
| `/stats/prometheus` | `stats_prometheus.txt` | All stats in Prometheus format (health-check and membership gauges) |

Example from sidecar-1 (`/clusters` and `/stats?filter=upstream_rq`):

```
local_app::default_priority::max_connections::50
local_app::default_priority::max_pending_requests::25
local_app::127.0.0.1:8000::rq_total::22
local_app::127.0.0.1:8000::health_flags::healthy
cluster.local_app.upstream_rq_2xx: 20
cluster.local_app.upstream_rq_5xx: 2
cluster.local_app.upstream_rq_time: P50(145,3.02) P95(149.5,150) P99(149.9,188) ...
```

The `/clusters` output is how failover was observed. [`evidence/clusters-output/`](../evidence/clusters-output/) holds the gateway's `backend_cluster` health flags at each step:

| Snapshot (UTC) | 15001 (instance-1) | 15002 (instance-2) |
|---|---|---|
| 12:58:28 both up | `healthy` | `healthy` |
| 13:00:21 backend-2 stopped | `healthy` | `/failed_active_hc` |
| 13:00:35 backend-2 started | `healthy` | `healthy` |
| 13:00:52 both apps stopped | `/failed_active_hc` | `/failed_active_hc` |
| 13:01:12 both started | `healthy` | `healthy` |

> ⚠️ **The admin interface has no authentication and must never be exposed publicly.** Anyone who can reach it can:
> - read the entire configuration (`/config_dump`, which would include any inline secrets);
> - change log levels;
> - mark the server as failing health checks (`POST /healthcheck/fail`), drain listeners (`/drain_listeners`), or stop Envoy (`POST /quitquitquit`).
>
> Here it is published only on 127.0.0.1 on the host. Inside Docker it listens on 0.0.0.0, so any container on the shared network can still reach `gateway:9901`. The integration tests rely on that to read counters. A production setup would bind admin to 127.0.0.1 or a Unix socket inside the container and firewall it.

## 4. One request through both proxies

Request `20ad9926-2124-4963-b05b-884eeacecd00` from [`01-success.log`](../evidence/access-logs/01-success.log): `curl http://127.0.0.1:10000/api/tables`, HTTP 200 after 0.497 s.

Gateway line:
```json
{"proxy":"gateway","start_time":"2026-12-05T12:58:28.770Z","method":"GET","path":"/api/tables","protocol":"HTTP/1.1",
 "response_code":200,"response_flags":"-","duration_ms":422,"upstream_service_time_ms":"407",
 "upstream_host":"172.18.0.7:15002","upstream_cluster":"backend_cluster","attempts":1,
 "request_id":"20ad9926-2124-4963-b05b-884eeacecd00","backend_instance":"instance-2"}
```

Sidecar line:
```json
{"proxy":"sidecar","sidecar":"instance-2","start_time":"2026-12-05T12:58:28.785Z","method":"GET","path":"/api/tables",
 "response_code":200,"response_flags":"-","duration_ms":404,"upstream_service_time_ms":"402",
 "upstream_host":"127.0.0.1:8001","request_id":"20ad9926-2124-4963-b05b-884eeacecd00"}
```

Response headers seen by the client:
```
server: envoy
x-backend-instance: instance-2
x-envoy-upstream-service-time: 407
x-request-id: 20ad9926-2124-4963-b05b-884eeacecd00
```

Step by step:

| Time (UTC) | Where | What happened |
|---|---|---|
| 12:58:28.770 | gateway | Request received on :10000. `x-request-id` generated, rate-limit token taken, route `/api/` matched, round robin chose `172.18.0.7:15002` (pod-2), **attempt 1** |
| 12:58:28.785 | sidecar-2 | Request arrives 15 ms later with the same `x-request-id`. This was the first request after start-up, so the gap most likely includes opening the gateway→sidecar connection. Forwarded to `127.0.0.1:8001` |
| +402 ms | backend-2 | App lists 20 tables from PostgreSQL. As the first request after start-up it was slow; under load the same call has a 12–15 ms median (section 6). Adds `x-backend-instance: instance-2` |
| 12:58:29.189 | sidecar-2 | Response 200. Sidecar `duration_ms` 404 = app 402 + 2 ms in the sidecar |
| 12:58:29.192 | gateway | Response 200. Gateway `upstream_service_time` 407 (sidecar + app); `duration_ms` 422 in total. Returned with `x-request-id` |

`upstream_service_time` is the time from when a proxy sent the request upstream until the first byte of the response. Nesting the numbers: the app took 402 ms, the sidecar added 2 ms (404), and the gateway saw 407 ms upstream and 422 ms in total.

## 5. Section 9.2 counters

Captured at 13:01:12 UTC, after evidence scenarios 01–13 ([`evidence/stats-counters.txt`](../evidence/stats-counters.txt)):

| Counter | Value | Accounted for by |
|---|---|---|
| `http.edge_http.downstream_rq_total` (gateway) | 1718 | 500 (09) + 1189 (10) + 29 single requests (01–07: 7, 08: 10, 11: 10, 12–13: 2) = **1718** |
| `edge_rate_limiter.http_local_rate_limit.rate_limited` | 660 | 272 × 429 in 09 + 388 × 429 in 10 = **660** |
| `cluster.backend_cluster.upstream_rq_pending_overflow` | 562 | the 562 × 503 UO in 10 |
| `cluster.backend_cluster.upstream_rq_timeout` | 6 | 1 in 03 + 5 × 504 UT in 10 |
| `cluster.backend_cluster.upstream_rq_retry` | 13 | 3 in 02 + 2 in 03 + 3 in 12; the remaining 5 during 10 (per-try timeouts are retried) |
| `cluster.backend_cluster.upstream_rq_total` | 505 | Attempts actually sent to a sidecar, retries included; rate-limited, UO and NR requests are not sent |
| `cluster.backend_cluster.health_check.failure` | 22 | Checks failed while backend-2 (11) and then both apps (12–13) were stopped |
| sidecar-1 `http.inbound_http.downstream_rq_total` / `local_app.upstream_rq_total` | 309 / 303 | |
| sidecar-2 `http.inbound_http.downstream_rq_total` / `local_app.upstream_rq_total` | 306 / 294 | |
| sidecar-1 / sidecar-2 `local_app.health_check.failure` | 10 / 13 | Sidecar checks that failed while its app was stopped |

### Gateway stats compared with the sum of sidecar stats

```
gateway  backend_cluster.upstream_rq_total      505
sidecars inbound_http.downstream_rq_total       309 + 306 = 615        difference = 110
sidecars local_app.upstream_rq_total            303 + 294 = 597        difference vs. received = 18
```

- **The sidecars received 110 more requests than the gateway sent as traffic.** These are the gateway's **health checks**. They are HTTP `GET /health` requests to the sidecar listeners, but Envoy counts them under `health_check.*`, not `upstream_rq_total`. The gateway had been up about 272 s (108 s at the 12:58:2x admin snapshot), and one check every 5 s per sidecar gives about 54 × 2 ≈ 109. That is effectively the whole difference.
- **The sidecars forwarded 18 fewer requests than they received.** These are requests a sidecar answered itself without contacting the app, mainly the gateway's health checks arriving while that sidecar had already ejected its stopped app (sidecar answers 503 UH).
- **Conclusion:** gateway traffic = sum of sidecar traffic − health checks. Every request is accounted for at both layers.

## 6. Latency with and without the sidecar

`hey`, 1200 requests to `/api/tables`, 10 clients × 8 req/s (80 req/s, below the rate limit). Two complete runs are in the repository: the current one, `load/results/20261205-160225`, and `20261205-154351` in commit `df660ed`.

| Scenario | Path | Median 15:43 / 16:02 (ms) | p95 15:43 / 16:02 (ms) |
|---|---|---|---|
| A | app directly (inside pod-1) | 13.7 / 13.6 | 26.6 / 29.8 |
| B | sidecar → app | 14.7 / 14.2 | 29.7 / 26.2 |
| C | gateway → 2 sidecars → 2 apps | 13.6 / 12.1 | 26.3 / 22.5 |
| D | gateway → 1 sidecar → 1 app | 14.7 / 15.2 | 25.2 / 39.0 |

- **The sidecar adds about 0.6–1.0 ms at the median** (B − A). That is the cost of one extra local proxy hop over loopback.
- **The gateway and sidecar together add about 1.0–1.6 ms** (D − A) with all traffic on one instance.
- **With two instances (C), the median is equal to or lower than calling one app directly.** Each app handles half the load (40 req/s), and that saving outweighs the two proxy hops.
- **p95 moves by several milliseconds between runs in both directions.** PostgreSQL, Spark and all proxies share one laptop, so tail latency is dominated by that noise rather than by Envoy. The median is the reliable comparison.

Throughput with a 0.5 s endpoint (40 clients × 2 req/s for 15 s):
- E (1 instance): **1160 × 200, 0 errors**, median 504.4 ms;
- F (2 instances): **1157 × 200**, median 504.8 ms.

The proxies add under 5 ms to a 500 ms request.

## 7. The sidecar tradeoff

| Benefit | Cost |
|---|---|
| Per-instance access logs with the same request id: you can see *which instance* was slow (sidecar `duration_ms`) versus the network between the gateway and the pod | An extra hop: about 1 ms per request here |
| The app binds localhost only; network policy lives in the proxy, not in Python | Two more containers (plus a pod container per instance), each an Envoy process with its own memory and 12 worker threads (`concurrency: 12` in `/server_info`) |
| Health checks, timeouts and circuit breakers are applied identically to every instance and are language-independent | Three Envoy configs to keep consistent. Timeouts and health-check timings must nest correctly (app 0.8 s < sidecar 2 s < gateway 3 s); getting that wrong caused real failures during this project ([TROUBLESHOOTING.md](TROUBLESHOOTING.md)) |
| A local circuit breaker protects each app, even from callers that bypass the gateway | Two breakers in series: the inner one must not be tighter than its share of the outer one, or it would reject requests first |
| Sidecar and app can restart independently, because the pod container keeps the network namespace | More moving parts to start in order and to debug; logs are doubled |

For two instances on one laptop, a gateway alone would be enough. The sidecar pays off when there are many services, written in different languages, owned by different teams: the same traffic policy and telemetry come for free with every one of them. A service mesh automates exactly that.

## 8. What is missing for production

- **TLS.** The gateway listens on plain HTTP. Production needs TLS at the edge (`DownstreamTlsContext`) and **mTLS between gateway and sidecars**, so a sidecar accepts only the gateway.
- **Authentication and authorization.** Anyone who reaches :10000 can run queries and submit Spark jobs. The gateway should verify a token (`jwt_authn` or `ext_authz`) and limit per client. The current rate limit is one bucket shared by everyone.
- **Admin interface firewalling.** Bind admin to 127.0.0.1 or a Unix socket *inside* the container, not 0.0.0.0, and never publish it (see section 3).
- **Close the bypass.** Ports 15001/15002 are published only for the latency comparison. In production the sidecars should accept connections only from the gateway (mTLS, or not published at all).
- **Remove debug endpoints.** `/api/slow` and `/api/fail` exist to exercise the proxies and must not ship.
- **Secrets.** Credentials live in a plain `.env` file (git-ignored). Production would use a secret manager.
