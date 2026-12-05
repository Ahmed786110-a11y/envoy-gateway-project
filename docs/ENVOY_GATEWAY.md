# Envoy Edge Gateway

Configuration: [`envoy/gateway.yaml`](../envoy/gateway.yaml), static YAML, Envoy 1.31.10. All log lines below are copied from [`evidence/access-logs/`](../evidence/access-logs/) (run of 2026-12-05, 12:58–13:01 UTC). Long JSON lines are reordered and shortened for reading.

## 1. Listener and filter chain

```
edge_listener 0.0.0.0:10000
└── http_connection_manager  (stat_prefix edge_http)
    ├── use_remote_address: true              client IP becomes x-forwarded-for
    ├── always_set_request_id_in_response     x-request-id returned to the client
    ├── access_log → stdout, JSON             one line per request (fields below)
    ├── http_filters (in order)
    │   ├── envoy.filters.http.local_ratelimit   token bucket 100 / refill 100 per 1 s → 429, flag RL
    │   └── envoy.filters.http.router
    └── route_config edge_routes              see section 2
```

The access log records, for every request:
- `proxy`, `start_time`, `method`, `path`, `protocol`
- `response_code`, `response_flags`, `duration_ms`, `upstream_service_time_ms`
- `upstream_host` (which sidecar), `upstream_cluster`, `attempts`
- `request_id`, `backend_instance` (the app's `x-backend-instance` header)

## 2. Routes

| # | Match | Action | Timeout | Retry policy |
|---|---|---|---|---|
| 1 | prefix `/maintenance` | `direct_response` 503 + JSON body | – | – |
| 2 | regex `^/api/spark/jobs/instance-1-[0-9a-f]+$` | cluster `backend_instance_1` | 5 s | none |
| 3 | regex `^/api/spark/jobs/instance-2-[0-9a-f]+$` | cluster `backend_instance_2` | 5 s | none |
| 4 | prefix `/api/spark/jobs` | cluster `backend_cluster` | **120 s** | **none** |
| 5 | prefix `/api/` | cluster `backend_cluster` | 15 s | `5xx,reset,connect-failure`, 3 retries, `per_try_timeout` 5 s, `previous_hosts` predicate |
| 6 | path `/health` | cluster `backend_cluster` | 5 s | none |

Routes are checked top to bottom and the first match wins. The Spark routes come before `/api/` so that they do not inherit its retry policy.

## 3. Clusters

| Cluster | Endpoints | LB | Health check | Circuit breaker (default priority) |
|---|---|---|---|---|
| `backend_cluster` | `pod-1:15001`, `pod-2:15002` (STRICT_DNS) | ROUND_ROBIN, `healthy_panic_threshold: 0` | `/health` every 5 s, timeout 3 s, 3 unhealthy / 2 healthy, `no_traffic_interval` 5 s, `retriable_statuses` 500–599 | max_connections 100, max_pending_requests 50, max_requests 200, max_retries 3 |
| `backend_instance_1` | `pod-1:15001` | – | none (a status lookup must go to this instance or nowhere) | defaults |
| `backend_instance_2` | `pod-2:15002` | – | none | defaults |

**`healthy_panic_threshold: 0`.** By default, when fewer than 50% of endpoints are healthy, Envoy enters "panic mode" and sends traffic to *all* endpoints, including the unhealthy ones. With the threshold at 0, the gateway never does that. With one instance down, all traffic goes to the healthy one ([`11-failover-one-instance-down.log`](../evidence/access-logs/11-failover-one-instance-down.log): `10 x-backend-instance: instance-1`). With both down, the gateway answers 503 **UH** at once instead of trying dead hosts ([`13-...log`](../evidence/access-logs/13-dead-backend-no-healthy-upstream.log)).

The admin endpoint `/clusters` confirms the circuit-breaker limits ([`evidence/admin/gateway/clusters.txt`](../evidence/admin/gateway/clusters.txt)):

```
backend_cluster::default_priority::max_connections::100
backend_cluster::default_priority::max_pending_requests::50
backend_cluster::default_priority::max_requests::200
backend_cluster::default_priority::max_retries::3
```

## 4. Behaviour demonstrated

| # | Evidence file | Request | Result | Gateway flags |
|---|---|---|---|---|
| 01 | `01-success.log` | `GET /api/tables` | 200, served by instance-2 | `-` |
| 02 | `02-retried-503.log` | `GET /api/fail?code=503` | 503 after 4 attempts | `URX` |
| 03 | `03-timeout.log` | `GET /api/slow?seconds=20` | 504 after 15.01 s, 3 attempts | `UT` |
| 04 | `04-rejected-query-not-retried.log` | `POST /api/query` `DELETE …` | 400, 1 attempt | `-` |
| 05 | `05-query.log` | `POST /api/query` `SELECT …` | 200, 3 rows | `-` |
| 06 | `06-no-route.log` | `GET /not-an-api-path` | 404 in 0 ms | `NR` |
| 07 | `07-maintenance-direct-response.log` | `GET /maintenance` | 503 JSON from Envoy, no upstream | `-` |
| 08 | `08-load-balancing.log` | 10 × `GET /api/tables` | 5 instance-1 / 5 instance-2 | `-` |
| 09 | `09-rate-limited.log` | `hey -n 500 -c 50` | 228 × 200, 272 × 429 | `RL` |
| 10 | `10-circuit-breaker.log` | `hey -z 8s -c 250 -q 1 /api/slow?seconds=4` | 234 × 200, 388 × 429, 562 × 503, 5 × 504 | `UO`, `RL`, `UT` |
| 11 | `11-failover-one-instance-down.log` | backend-2 stopped, 10 requests | 10 × instance-1 | `-` |
| 12 | `12-dead-backend-before-detection.log` | both apps just stopped | 503: each sidecar `UF`, gateway gives up | `URX` |
| 13 | `13-dead-backend-no-healthy-upstream.log` | both endpoints ejected | 503 in 1 ms, 0 attempts | `UH` |
| 14 | `14-sidecar-down-connect-failure.log` | both sidecars stopped | 503 after 4 attempts | `URX,UF` |

### Retries (02)

The app was asked to fail with 503 on purpose. The gateway made **4 attempts** (1 + 3 retries) and then returned the last 503 with flag `URX`:

```json
{"proxy":"gateway","path":"/api/fail?code=503","response_code":503,"response_flags":"URX",
 "attempts":4,"duration_ms":198,"upstream_host":"172.18.0.7:15002","request_id":"c3f40a64-6f7d-480d-b2e8-e121b43daf2c"}
```

The sidecar logs for the same `request_id` show where each attempt went:

| start_time | sidecar | upstream | code |
|---|---|---|---|
| 12:58:34.543 | instance-1 | 127.0.0.1:8000 | 503 |
| 12:58:34.632 | instance-2 | 127.0.0.1:8001 | 503 |
| 12:58:34.713 | instance-2 | 127.0.0.1:8001 | 503 |
| 12:58:34.734 | instance-2 | 127.0.0.1:8001 | 503 |

- **The first retry went to the other instance.** That is the `previous_hosts` retry predicate at work.
- **After that, it kept going to instance-2.** With only two hosts, both had already been tried. Once `host_selection_retry_max_attempts: 3` re-picks are used up, Envoy accepts the host it picked.
- **The retries were spaced 20–90 ms apart.** That is Envoy's default exponential back-off (25 ms base, with jitter).

### Not retrying client errors (04)

A `DELETE` sent to `/api/query` was rejected by the app with **400**. The retry policy retries only `5xx`, resets and connect failures, so the gateway made one attempt (`"attempts":1`). Retrying a 400 can never succeed, and it would multiply load during an incident.

### Timeouts (03)

`/api/slow?seconds=20` sleeps longer than the 5 s per-try timeout:

```json
{"proxy":"gateway","response_code":504,"response_flags":"UT","attempts":3,"duration_ms":15002}
{"proxy":"sidecar","sidecar":"instance-2","response_code":0,"response_flags":"DC","duration_ms":5003}
{"proxy":"sidecar","sidecar":"instance-1","response_code":0,"response_flags":"DC","duration_ms":4997}
{"proxy":"sidecar","sidecar":"instance-1","response_code":0,"response_flags":"DC","duration_ms":4947}
```

1. Each try was cut at 5 s. When the gateway abandons a try, it resets the stream, and the sidecar logs **DC** (downstream connection termination) with code 0.
2. A per-try timeout counts as a retriable 5xx, so the gateway retried.
3. The **route timeout of 15 s** covers all tries together. It expired during the third try (3 × 5 s = 15 s), so a fourth try never started.
4. The client got **504 `upstream request timeout`** after 15.01 s. The counter `upstream_rq_timeout` rose by one.

### Rate limiting (09)

`hey` sent 500 requests from 50 workers in 1.46 s, about 340 req/s. The bucket holds 100 tokens and refills 100 per second, so **228** passed and **272** got **429** with flag `RL`, `duration_ms: 0`, and `attempts: 0`. The rate-limit filter runs before the router, so a limited request never reaches a cluster.

### Load balancing and failover (08, 11, clusters-output)

- **Both up:** `08-load-balancing.log` counts 5 responses from instance-1 and 5 from instance-2.
- **backend-2 stopped:** the gateway's health checks marked `172.18.0.7:15002` `/failed_active_hc` ([`02-instance-2-unhealthy.txt`](../evidence/clusters-output/02-instance-2-unhealthy.txt)), and every request went to instance-1. After restart, the endpoint was `healthy` again in the next snapshot, 14 s later ([`03-instance-2-recovered.txt`](../evidence/clusters-output/03-instance-2-recovered.txt)).

## 5. Section 7.3 questions

### Why does the Spark route have a different timeout and no retries?

**No retries: submitting a job is not idempotent.**
- `POST /api/spark/jobs` creates a new job every time it is called. If the gateway retried a submission because the response was slow or lost, the cluster would run the same job twice or more.
- The Spark cluster has **one worker** (`spark.cores.max 1` per job), so a duplicate competes with every other job.
- With a 5 s per-try timeout, a slow submission would be abandoned and resubmitted while the first copy was still running.
- The client is the right place to decide whether to resubmit. It holds the job id and can check the job's status first.

**Status lookups (routes 2 and 3) are not retried either.**
- A job exists only in the memory of the instance that accepted it. A retry can only go back to the same single endpoint.
- If that instance is down, the honest answer is an immediate error, not a delay.

**A longer timeout (120 s): Spark work is slow and variable.**
- The JVM, the SparkSession and executor start-up on this laptop take seconds to tens of seconds.
- The general `/api/` budget (15 s, 5 s per try) is sized for PostgreSQL queries that finish in milliseconds.
- The API is asynchronous: `POST` returns **202** with a job id as soon as the job is queued, and the client polls `GET /api/spark/jobs/{id}`. So 120 s is a ceiling for a slow Spark call, not an expected duration.
- The integration test submitted `sum_range` with `n=100000` and polled for the result `{"count": 100000, "sum": 4999950000}`. Each status request was answered by the instance named in the job id.

### What do the UF, URX and NR response flags mean, and how was each produced?

| Flag | Meaning | How it was produced here | Evidence |
|---|---|---|---|
| **UF** | *Upstream connection failure*: the proxy could not open a TCP connection to the upstream. | (a) Both apps stopped while their sidecars kept running. Each sidecar's connect to `127.0.0.1:800N` was refused, so the sidecar returned 503 `UF`. (b) Both sidecars stopped. The gateway's connect to `pod-N:1500N` was refused, so the gateway logged `URX,UF`. | `12-dead-backend-before-detection.log` (4 sidecar lines with `"response_flags":"UF"`); `14-sidecar-down-connect-failure.log` |
| **URX** | *Upstream retry limit exceeded*: the request was retried the maximum number of times (3) and the last attempt also failed. Envoy returns the last upstream response. | (a) `/api/fail?code=503`: 4 attempts, all 503. (b) In 12, the gateway retried each sidecar's 503/UF until retries ran out. (c) In 14, the gateway retried `connect-failure` 3 times. | `02-retried-503.log`, `12-…`, `14-…` (`"attempts":4`) |
| **NR** | *No route configured*: no route in the route table matched the request. Envoy itself answers 404. No cluster is chosen, so `upstream_cluster` and `upstream_host` are null. | `GET /not-an-api-path`: it matches none of `/maintenance`, `/api/…` or `/health`. | `06-no-route.log`: `"response_code":404,"response_flags":"NR","duration_ms":0,"attempts":0` |

The scenario 12 lines for one request show the chain: each sidecar fails with UF, and the gateway retries until it reports URX:

```json
{"proxy":"sidecar","sidecar":"instance-1","upstream_host":"127.0.0.1:8000","response_code":503,"response_flags":"UF","duration_ms":2}
{"proxy":"sidecar","sidecar":"instance-2","upstream_host":"127.0.0.1:8001","response_code":503,"response_flags":"UF","duration_ms":2}
{"proxy":"sidecar","sidecar":"instance-2","upstream_host":"127.0.0.1:8001","response_code":503,"response_flags":"UF","duration_ms":1}
{"proxy":"sidecar","sidecar":"instance-2","upstream_host":"127.0.0.1:8001","response_code":503,"response_flags":"UF","duration_ms":2}
{"proxy":"gateway","response_code":503,"response_flags":"URX","attempts":4,"duration_ms":95}
```

About 13 seconds later the health checks had ejected both endpoints ([`04-both-unhealthy.txt`](../evidence/clusters-output/04-both-unhealthy.txt)). The gateway then stopped trying and answered at once with **UH** (no healthy upstream, `"attempts":0`, 1 ms).

Other flags seen in this project:

| Flag | Meaning | Where |
|---|---|---|
| UH | No healthy upstream host | 13 |
| UO | Upstream overflow (circuit breaker) | 10 |
| RL | Rate limited by the local rate-limit filter | 09, 10 |
| UT | Upstream request timeout | 03, 10 |
| DC | Downstream connection termination (logged by a sidecar when the gateway abandons a try) | 03, 10 |

### What happens when `max_pending_requests` is reached?

In HTTP/1.1 each in-flight request needs its own connection. When all `max_connections` (100) to `backend_cluster` are busy, new requests wait in a **pending queue**. `max_pending_requests` (50) caps that queue. When the queue is full:

1. Envoy **does not queue or forward** the next request. It answers **immediately** with **HTTP 503**, flag **UO** (upstream overflow), and no upstream host.
2. The counter `cluster.backend_cluster.upstream_rq_pending_overflow` increases by one.
3. The backend never sees the request, so an overloaded service is protected instead of being buried in a growing queue (load shedding).

Scenario 10 forced this with 250 concurrent clients requesting a 4-second endpoint:

```
Status code distribution:
  [200]  234 responses
  [429]  388 responses
  [503]  562 responses
  [504]    5 responses

    562 gateway              HTTP 503  flags UO
    388 gateway              HTTP 429  flags RL
    234 gateway              HTTP 200  flags -
    121 sidecar instance-1   HTTP 200  flags -
    113 sidecar instance-2   HTTP 200  flags -
      9 sidecar instance-2   HTTP 0    flags DC
      5 gateway              HTTP 504  flags UT
```

One refused request from the gateway log; note `duration_ms` 0 and `upstream_host` null:

```json
{"proxy":"gateway","path":"/api/slow?seconds=4","response_code":503,"response_flags":"UO",
 "upstream_cluster":"backend_cluster","upstream_host":null,"duration_ms":0,"attempts":1}
```

The counters match the log exactly:

```
gateway   cluster.backend_cluster.upstream_cx_overflow:          158
gateway   cluster.backend_cluster.upstream_rq_pending_overflow:  562   ← = 562 UO responses
sidecar-1 cluster.local_app.upstream_cx_overflow:                  3
sidecar-1 cluster.local_app.upstream_rq_pending_overflow:          0
sidecar-2 cluster.local_app.upstream_cx_overflow:                 10
sidecar-2 cluster.local_app.upstream_rq_pending_overflow:          0
```

**The 503s came from the gateway, not the sidecars.**
- The gateway's breaker admits at most 100 connections, split across the two sidecars by round robin. That is about 50 per sidecar, exactly the sidecar's own `max_connections`.
- So the sidecars briefly hit their connection limit (`cx_overflow` 3 and 10). Those requests waited in the sidecar's pending queue, which never filled (`pending_overflow` 0).
- No sidecar ever refused a request. The outer breaker shields the inner one.

**The other codes in this test:**
- **388 × 429**: 250 clients at 1 req/s each is 250 req/s, above the rate limit.
- **5 × 504 UT**: most likely requests that waited in the pending queue long enough that, with the 4 s sleep, they ran past their timeout.
- **9 × DC**: logged by sidecar-2 when the gateway abandoned those tries.

## 6. Health checks and `retriable_statuses`

Envoy's HTTP health checker has one rule that matters here. Any response outside the expected statuses ejects the host **immediately**, ignoring `unhealthy_threshold`, *unless* that status is listed in `retriable_statuses`. In an earlier run, one slow `/health` answer under load (a 503) removed the only healthy instance for about 6 s, and 502 of 1200 load-test requests failed with `UH`. Adding

```yaml
http_health_check:
  path: "/health"
  retriable_statuses: [{ start: 500, end: 600 }]
```

to the gateway and to both sidecars makes a 5xx count as one failure toward the threshold of 3. The same scenario then returned **1160 × 200, 0 errors**. [TROUBLESHOOTING.md §7](TROUBLESHOOTING.md#7-load-test-e-502-x-503-uh-with-one-instance) has the full diagnosis.
