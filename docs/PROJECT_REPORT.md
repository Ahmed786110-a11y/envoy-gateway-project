# Envoy API Gateway and Sidecar Project: Project Report

**Course:** DATA 430, Data Engineering Practicum, Franklin University
**Author:** Ahmed (GitHub `Ahmed786110-a11y`)
**Date:** 5 December 2026
**Repository:** https://github.com/Ahmed786110-a11y/envoy-gateway-project

> **Team note.** The assignment is written for a team of three. This was a **solo project**: I designed, built, tested and documented every component myself, including the Data API, both sidecars, the gateway, the Compose stack, the scripts, the tests, the load tests and the documentation.

---

## 1. Introduction

### 1.1 Purpose

Projects 1–3 built a data platform: an Airflow ETL pipeline, a Spark analytics stack that loads a PostgreSQL warehouse, and a web-scraping pipeline. Each of them was reached directly, with no layer in between to:
- control traffic;
- survive the failure of an instance;
- tell an operator what happened to a request.

Project 4 adds that layer with **Envoy**, in the two roles it usually plays in production:
- an **edge API gateway** that every client request goes through;
- a **sidecar proxy** that sits next to each instance of a service and handles all of that instance's inbound traffic.

### 1.2 Scope and objectives

1. **Build a Data API** (FastAPI) over the existing Project 2 warehouse and Spark cluster. It lists tables and schemas, runs read-only SQL, submits PySpark jobs and reports their status, and offers a real `/health` that checks both dependencies.
2. **Run two instances**, each with its own Envoy sidecar, in Docker Compose, imitating a Kubernetes pod with a shared network namespace.
3. **Put an Envoy gateway in front** with:
   - routing (including routing a job-status lookup to the instance that owns the job);
   - load balancing and active health checks;
   - retries with a different host and per-try and overall timeouts;
   - a circuit breaker, a local rate limit, a `direct_response` maintenance page, and structured JSON access logs.
4. **Prove each behaviour with evidence:**
   - access-log lines tied together by `x-request-id`;
   - `/clusters` snapshots, admin endpoints and counters for all three proxies;
   - automated tests and load tests.
5. **Answer the analysis questions** (Sections 7.3 and 9 of the assignment): why the Spark route is different, what the UF/URX/NR flags mean, what happens when `max_pending_requests` is reached, how gateway and sidecar stats relate, and what the sidecar costs.

### 1.3 Outcome

All objectives were met:
- **Tests:** 53 automated tests pass (43 unit, 10 through the real gateway).
- **Evidence:** 14 evidence scenarios produce the expected response codes and Envoy flags, each traceable through both proxies.
- **Counters:** the Section 9.2 counters reconcile exactly with the scenarios that produced them.
- **Load tests:** the final run has **0 errors in all six scenarios**.
- **Overhead:** the sidecar adds about 1 ms at the median, and the gateway and sidecar together under 2 ms.

---

## 2. Architecture

[ARCHITECTURE.md](ARCHITECTURE.md) has the full diagram and port table. In summary:

```
client ──► gateway :10000 ──round robin──► sidecar-1 :15001 ──► backend-1 127.0.0.1:8000 ─┐
          (admin 127.0.0.1:9901)       └──► sidecar-2 :15002 ──► backend-2 127.0.0.1:8001 ─┴─► etl-postgres, spark-master
                                            (admin 127.0.0.1:9902 / 9903)                     (Project 2, shared network)
```

### 2.1 Key design decisions

| Decision | Reason |
|---|---|
| **Reuse Project 2's PostgreSQL and Spark** through its Docker network (`spark-etl-project_default`, declared `external`) | The API serves the real warehouse (20 tables, 100,000 customers) without copying data or running a second database |
| **Pods via `network_mode: "service:pod-N"`** with a busybox container owning the namespace | Same model as a Kubernetes pod: app and sidecar share `127.0.0.1`; either can restart without the other losing its network |
| **App binds 127.0.0.1** | Forces all traffic through the sidecar. The sidecar becomes a real enforcement point, not just a hop someone could skip |
| **Static Envoy YAML**, validated at start (`envoy --mode validate`) | Easy to read and review for a two-instance system; no control plane needed |
| **Health checks go through the sidecar** (gateway → `pod-N:1500N/health` → app → PostgreSQL + Spark) | One check proves the whole path. A dead app, a dead sidecar and a dead database all make the endpoint unhealthy |
| **`healthy_panic_threshold: 0`** | Envoy never sends traffic to known-bad hosts; with none healthy it fails fast with 503 UH |
| **Job ids prefixed with the instance name**, plus regex routes to single-endpoint clusters | The job registry is in memory per instance; a status lookup must reach the instance that ran the job |
| **Admin ports published on 127.0.0.1 only** | The Envoy admin API has no authentication |
| **Credentials only in `.env`** (git-ignored); `.env.example` has empty values | No secret is ever committed |

### 2.2 Responsibilities by layer

| Concern | Gateway | Sidecar | App |
|---|---|---|---|
| Request id | generates `x-request-id`, returns it to the client | preserves it | – |
| Routing | path → cluster; job id → owning instance | everything → local app | – |
| Rate limiting | 100 req/s token bucket (429, RL) | – | – |
| Retries | 3 on 5xx/reset/connect-failure, another host, not for Spark | none (one local host) | – |
| Timeouts | 15 s per request, 5 s per try; Spark 120 s | 30 s | SQL `statement_timeout` 10 s |
| Circuit breaker | 100 conn / 50 pending / 200 requests | 50 / 25 / 100 | asyncpg pool of 5 |
| Health checking | active, every 5 s, timeout 3 s | active, every 5 s, timeout 2 s | `/health` checks PostgreSQL and Spark, 0.8 s each |
| Access log | JSON, with attempts and chosen sidecar | JSON, with app latency | – |
| Input safety | – | – | SELECT-only check, read-only transaction, row cap 1000 |

---

## 3. Implementation

### 3.1 Data API (`service/`)

FastAPI with uvicorn, one process per instance.

**`db.py`**
- A lazily created **asyncpg** pool (1–5 connections).
- `check_select_only` strips comments and rejects anything that is not a single `SELECT`: an empty query, a `;` followed by more SQL, or keywords such as `INSERT`, `DELETE`, `DROP`, `INTO`, `COPY`.
- `run_select` wraps the user's query as `SELECT * FROM (<query>) AS user_query LIMIT n+1` inside a **read-only transaction** with `SET LOCAL statement_timeout`. The database itself would refuse a write even if a check were bypassed.
- Connection errors become **503**, so the gateway can retry them. Rejected queries become **400**, which the gateway does not retry.

**`spark.py`**
- PySpark 3.5.9 in **client mode** against `spark://spark-master:7077`.
- `spark.driver.host` is set to the container's IP so that executors can call back. Driver and executor memory are 512 MB, with one core.
- Jobs (`sum_range`, `estimate_pi`, `n` ≤ 50,000,000) run on a single background thread, so `POST /api/spark/jobs` returns **202** at once with an id like `instance-1-3f9c0a2b7d1e`.
- The Spark health check calls the master's JSON status page (`/json/`): it requires `ALIVE` and at least one worker, and caches a healthy answer for 2 s. It does not start a SparkSession.

**`routes/`**
- `health`: runs both dependency checks in parallel and returns 200 or 503.
- `tables`, `query`, `spark_jobs`.
- `debug`: `/api/slow?seconds=N` and `/api/fail?code=N`, used only to make the proxies' behaviour observable on demand.

**`main.py`**
- Middleware adds `x-backend-instance` to every response.
- Exception handlers turn "dependency unavailable" into 503.

**`Dockerfile`**
- Built `FROM spark-etl-spark:3.5.9` (Project 2's image, which already has Java and PySpark).
- Runs as a non-root user and binds `127.0.0.1:${PORT}`.

### 3.2 Sidecars (`envoy/sidecar-1.yaml`, `sidecar-2.yaml`)

- One listener on `:1500N`, with `preserve_external_request_id`, a JSON access log and a 30 s route timeout.
- One `STATIC` cluster, `local_app` → `127.0.0.1:800N`, with:
  - a circuit breaker (50/25/100);
  - an active `/health` check (2 s timeout, 5 s interval, `no_traffic_interval` 5 s, `retriable_statuses` 5xx).
- The two files differ in exactly 10 marked lines.

### 3.3 Gateway (`envoy/gateway.yaml`)

[ENVOY_GATEWAY.md](ENVOY_GATEWAY.md) has the full configuration. In short:
- **Filter chain:** local rate limit, then router.
- **Six routes**, in order: maintenance `direct_response`, two job-id regex routes, the Spark prefix (120 s, no retries), `/api/` (15 s, 3 retries, 5 s per try, `previous_hosts`), and `/health`.
- **Clusters:** `backend_cluster` (STRICT_DNS over `pod-1:15001` and `pod-2:15002`, round robin, active health check, circuit breaker, panic threshold 0) and two single-endpoint clusters for job lookups.

### 3.4 Orchestration and scripts

**`docker-compose.yml`**
- 7 long-running services: 2 pods, 2 backends, 2 sidecars and the gateway.
- Profile-gated `loadgen`, `loadgen-pod1` and `tests`.
- YAML anchors keep the repeated blocks identical.

**Scripts** (Git Bash)
- `start-all.sh` starts Project 2's dependencies, validates all three Envoy configs, starts the stack, restarts the proxies and waits for 2 healthy endpoints.
- `stop-all.sh` stops this project; `stop-all.sh --all` also stops Project 2.
- `capture-evidence.sh` runs the 14 scenarios and saves, for each: response headers and body, every access-log line carrying that request's `x-request-id`, `/clusters` snapshots, and all admin endpoints of all three proxies.
- `load/run-load-test.sh` runs six `hey` scenarios. It writes the full output, plus a count of access-log lines **by proxy, status and response flag**, then a `summary.md`.

### 3.5 Incremental history

The repository was built in reviewable steps:

| # | Commit |
|---|---|
| 1 | Initial project structure |
| 2 | Add FastAPI data service over Spark and PostgreSQL |
| 3 | Add Envoy sidecar and edge gateway with health checks, retries and rate limiting |
| 4 | Add second backend instance with sidecar, load balancing and Spark job routing |
| 5 | Add start/stop scripts, evidence capture and load tests with results |
| 6 | Add unit tests and gateway integration tests |
| 7 | Fix health-check timing, evidence capture on Git Bash, and counter order |
| 8 | Record response flags per proxy in load tests and circuit-breaker evidence |
| 9 | Count 5xx health-check answers toward the unhealthy threshold instead of ejecting at once |
| 10 | Documentation (this report and the technical documents) |

---

## 4. Results and Validation

All evidence comes from the final run on 5 December 2026: evidence at 12:58–13:01 UTC, load tests at 13:02–13:05 UTC.

### 4.1 Gateway behaviour

| Scenario | Client result | Gateway flag | Shows |
|---|---|---|---|
| 01 success | 200 from instance-2 | `-` | Request passes gateway and sidecar; same id in both logs |
| 02 `/api/fail?code=503` | 503 after **4 attempts** | `URX` | Retries, with the first retry sent to the other host |
| 03 `/api/slow?seconds=20` | **504 after 15.01 s**, 3 attempts | `UT` | 5 s per-try timeout, 15 s overall timeout |
| 04 `DELETE` query | **400, 1 attempt** | `-` | Client errors are not retried |
| 05 `SELECT` query | 200: Premium 19,892 / Regular 70,210 / VIP 9,898 | `-` | Real warehouse query through both proxies |
| 06 unknown path | **404 in 0 ms** | `NR` | No route |
| 07 `/maintenance` | 503 JSON from Envoy | `-` | `direct_response`, no upstream |
| 08 10 requests | **5 instance-1 / 5 instance-2** | `-` | Round robin |
| 09 500 requests at ~340 req/s | 228 × 200, **272 × 429** | `RL` | Local rate limit |
| 10 250 clients × 4 s endpoint | 234 × 200, 388 × 429, **562 × 503**, 5 × 504 | `UO`, `RL`, `UT` | Circuit breaker |
| 11 backend-2 stopped | **10 / 10 instance-1** | `-` | Failover via health checks |
| 12 both apps just stopped | 503 | sidecars `UF` → gateway `URX` | Failure before detection |
| 13 both ejected | 503 in 1 ms, 0 attempts | `UH` | Fail fast with no healthy host |
| 14 both sidecars stopped | 503 after 4 attempts | `URX,UF` | Connect failure at the gateway |

### 4.2 Answers to the Section 7.3 questions

[ENVOY_GATEWAY.md §5](ENVOY_GATEWAY.md#5-section-73-questions) gives the full answers with log lines. In brief:

- **Spark route: different timeout, no retries.**
  - Submitting a job is **not idempotent**. A retry after a slow or lost response would run the job again on a one-worker cluster.
  - Spark work (JVM, session and executor start-up) is far slower and more variable than the millisecond SQL calls the 15 s / 5 s-per-try budget of `/api/` is sized for. The route therefore gets a 120 s ceiling and leaves resubmission to the client, which holds the job id.
  - Status lookups are not retried either, because only one instance can answer them.
- **UF / URX / NR.**
  - **UF** (upstream connection failure): produced by stopping the apps, so the sidecars' connects to 127.0.0.1 were refused, and by stopping the sidecars, so the gateway's connects to :1500N were refused.
  - **URX** (retry limit exceeded): produced by `/api/fail?code=503` (4 attempts), and by scenarios 12 and 14, where every retry failed.
  - **NR** (no route): produced by `GET /not-an-api-path`. Envoy answers 404 itself.
- **`max_pending_requests` reached.**
  - Envoy immediately answers **503 with flag UO**, increments `upstream_rq_pending_overflow` and never contacts the backend.
  - Scenario 10 produced 562 such responses, and the counter reads exactly **562**. All of them were refused by the gateway.
  - The sidecars only touched their connection limit (`cx_overflow` 3 and 10) and never refused a request (`pending_overflow` 0). The outer breaker shields the inner one.

### 4.3 Failover and recovery

`/clusters` snapshots of the gateway's `backend_cluster` ([SIDECAR_AND_OBSERVABILITY.md §3](SIDECAR_AND_OBSERVABILITY.md#3-admin-endpoints-all-three-proxies)):
- the stopped instance went to `/failed_active_hc` and came back `healthy` after restart;
- with both stopped, both were ejected, then both recovered.

During the single-instance window, **all** traffic went to the survivor (scenario 11, and load scenario D: 1200/1200 OK).

### 4.4 Counters reconcile with the evidence

| Counter | Value | Reconciliation |
|---|---|---|
| `downstream_rq_total` | 1718 | 500 + 1189 + 29 single requests |
| `rate_limited` | 660 | 272 + 388 |
| `upstream_rq_pending_overflow` | 562 | 562 UO in scenario 10 |
| `upstream_rq_timeout` | 6 | 1 (03) + 5 (10) |
| `upstream_rq_retry` | 13 | 3 (02) + 2 (03) + 3 (12) + 5 (10) |

**Gateway versus the sum of the sidecars.**
- The gateway sent **505** requests to the sidecars, and the sidecars received **615** (309 + 306).
- The difference of 110 is the gateway's own health checks: one every 5 s per sidecar over about 272 s of uptime, or about 109.
- The sidecars forwarded 597 of the 615. The remaining 18 they answered themselves while their app was stopped.

### 4.5 Load tests and latency

Final run, `load/results/20261205-160225/summary.md`:

| Scenario | Path | req/s | Median (ms) | p95 (ms) | Status codes |
|---|---|---|---|---|---|
| A | app directly | 76.6 | 13.6 | 29.8 | 200 × 1200 |
| B | sidecar → app | 78.6 | 14.2 | 26.2 | 200 × 1200 |
| C | gateway → 2 instances | 76.1 | 12.1 | 22.5 | 200 × 1200 |
| D | gateway → 1 instance | 78.0 | 15.2 | 39.0 | 200 × 1200 |
| E | 0.5 s endpoint, 1 instance | 75.1 | 504.4 | 512.7 | 200 × 1160 |
| F | 0.5 s endpoint, 2 instances | 74.5 | 504.8 | 546.0 | 200 × 1157 |

- **Sidecar overhead:** B − A = **+0.6 ms** at the median, and +1.0 ms in the previous complete run.
- **Gateway and sidecar together:** D − A = **+1.6 ms** (+1.0 ms in the previous run).
- **Two instances (C) beat one app called directly,** because each app carries half the load.
- **p95 differs by several milliseconds between runs in both directions.** That is the noise of running PostgreSQL, Spark, two app containers, three Envoy proxies and the load generator on one laptop. The median is the meaningful comparison.
- **E and F:** the proxies add under 5 ms to a 500 ms call. One instance sustained 40 concurrent requests with **no errors** after the health-check fix (section 6.1).

---

## 5. Testing

### 5.1 Unit tests: `tests/test_endpoints.py` (43 tests)

These run against the FastAPI app in memory (`httpx.ASGITransport`). PostgreSQL and Spark are replaced with fakes (`_FakeSession`, `_FakeFrame`, an inline executor) via monkeypatching, so they need no running services.

| Area | Tests |
|---|---|
| Health | 200 when both dependencies answer; 503 when PostgreSQL is down; 503 when Spark is down |
| Instance header | `x-backend-instance` on success, on deliberate errors, on 404 (3 cases) |
| Tables | list; schema found; unknown table → 404; database down → 503 (not 500) |
| SQL safety | 5 valid SELECT forms accepted (comment, trailing `;`, subquery…); **10 attacks rejected**: `DELETE`, `UPDATE`, `DROP`, `INSERT`, stacked `SELECT 1; DROP …`, `SELECT … INTO`, data-modifying CTE, empty, whitespace, `/* SELECT */ TRUNCATE` |
| Query | rejected → 400; rows returned; limit capped; database down → 503 |
| Debug routes | `slow` sleeps; too long → 400; `fail` returns 500/503/429/404; non-error codes refused |
| Spark jobs | submit and status; failure reported; unknown job → 404; 3 invalid bodies → 422 |
| Concurrency | concurrent requests all served |

### 5.2 Integration tests: `tests/test_through_gateway.py` (10 tests)

These run in a container on the shared network against the **real gateway**. They are skipped automatically if the gateway's admin `/ready` is unreachable.

| Test | What it checks |
|---|---|
| `test_health_through_both_proxies` | `/health` through gateway and sidecar |
| `test_tables_and_schema` | table list and one schema via the gateway |
| `test_select_query` | a real SELECT returns rows |
| `test_rejected_query_is_400_and_not_retried` | 400, and the gateway's `upstream_rq_retry` counter **does not change** |
| `test_503_is_retried_three_times` | `upstream_rq_retry` increases by **exactly 3** |
| `test_unknown_path_has_no_route` | 404 from Envoy |
| `test_maintenance_is_answered_by_envoy` | `direct_response` body and status |
| `test_request_id_is_returned` | `x-request-id` present |
| `test_load_balancing_uses_both_instances` | waits for 2 healthy endpoints, then both instances answer |
| `test_spark_job_runs_and_status_returns_to_same_instance` | real PySpark job on the Spark cluster; every status call answered by the owning instance; result `{"count": 100000, "sum": 4999950000}` |

### 5.3 Result

```
======================== 53 passed, 1 warning in 35.73s ========================
```

The full output is in [`evidence/test-results.txt`](../evidence/test-results.txt). The warning is an OpenTelemetry deprecation notice from a library, not from this project.

### 5.4 Evidence scripts and load tests as tests

`capture-evidence.sh` and `run-load-test.sh` are also checks: every scenario states its expected flag, and the per-proxy flag counts show any deviation. Scenario E's 502 errors in an earlier run were caught this way.

---

## 6. Challenges and Resolutions

[TROUBLESHOOTING.md](TROUBLESHOOTING.md) lists all 15 problems. The most instructive:

### 6.1 One 503 on `/health` ejected an instance immediately

- **Symptom:** With one instance, a load test of 40 concurrent 0.5 s requests returned **502 × 503 UH** out of 1200, even though `unhealthy_threshold` is 3. Load balancing showed 9:1 in the same run.
- **Investigation:**
  - The per-proxy flag counts showed that the **gateway** answered all 502 with UH, and the sidecar never saw them.
  - So the gateway had ejected its only endpoint, but for only about 6 s, which is too short for three failed 5 s checks.
- **Cause:** Envoy's HTTP health checker treats any status outside the expected set as an **immediate** failure that skips the threshold, unless the status is listed in `retriable_statuses`.
- **Verification:** I reproduced it locally: a single failed check ejected the endpoint, and after the change it took three failed checks (about 12 s).
- **Resolution:** `retriable_statuses: 500–599` on all three proxies.
- **Result:** Scenario E went from 502 errors to **0**, and load balancing to 5:5.

### 6.2 Health-check timeouts must nest

- **Symptom:** Early runs had intermittent 503s and a failing load-balancing test.
- **Cause:** The sidecar gave up on `/health` after 1 s, while the app allowed its Spark check 1.5 s.
- **Fix:** Make each layer finish inside the next one:
  - app checks 0.8 s each, in parallel, with a 2 s cache of a healthy Spark answer;
  - sidecar 2 s;
  - gateway 3 s.

### 6.3 Idle clusters are checked only every 60 s

- **Symptom:** A stopped backend stayed `healthy` for up to a minute.
- **Cause:** `no_traffic_interval` defaults to 60 s.
- **Fix:** Setting it to 5 s made failover visible within about 15 s.

### 6.4 The circuit breaker and where it trips

- **Symptom:** In the first run the counters showed overflow, but the evidence did not say which proxy refused requests.
- **Fix:** I added per-proxy flag counts.
- **Result:** All 562 refusals came from the gateway, and the sidecars only queued.
- **Design lesson:** Each sidecar's limit (50 connections) equals its share of the gateway's limit (100 split two ways). A tighter inner limit would have made the sidecar the one rejecting traffic.

### 6.5 Windows tooling

- **Slow download:** PySpark timed out at 21 kB/s. Fixed by building from Project 2's Spark image.
- **PowerShell:**
  - `curl` is an alias, so use `curl.exe`;
  - it strips JSON quotes, so send the body from a file with `--data-binary @file`;
  - `>` writes UTF-16.
- **Git Bash:** path conversion broke Docker volume mounts. A global `MSYS_NO_PATHCONV` then broke curl's temporary files (`HTTP 000`), so it is now set only on the one `docker run`.
- **Envoy config and logs:**
  - Envoy reads static config only at start: restart after edits.
  - Access logs flush every 10 s by default, so the proxies start with `--file-flush-interval-msec 500`.
- **Counter order:** counters reset when a proxy restarts, so they are read before the sidecar-restart scenario.

---

## 7. Lessons Learned

1. **The response flag is the most valuable field in an Envoy log.** A 503 can mean six different things here (`UH`, `UF`, `URX`, `UO`, an app 503, `direct_response`). Only the flag, together with *which proxy* logged it, tells them apart. Counting lines by proxy, status and flag turned every unexplained result into an explanation.
2. **A request id shared by every hop is what makes a multi-proxy system debuggable.** `always_set_request_id_in_response` on the gateway plus `preserve_external_request_id` on the sidecars let me show the same request in both logs, including every retry attempt and which instance it hit.
3. **Read defaults, not just the settings you write.** Three of the biggest problems were defaults:
   - the 60 s `no_traffic_interval`;
   - immediate ejection on a non-200 health response;
   - the 10 s access-log flush.

   Each behaved "correctly" according to the documentation, and each surprised me.
4. **Timeouts and limits must be designed as a set.** Inner timeouts must be shorter than outer ones, and inner limits at least as large as their share of outer ones. Otherwise the wrong layer fails, and its error is misleading.
5. **Retries are a policy decision, not a free improvement.** Retrying 5xx, resets and connect failures on another host hid an instance failure from clients. Retrying a 400 or a job submission would have been wrong: one multiplies useless load, the other duplicates work.
6. **Counters are evidence only if they reconcile.** Matching `rate_limited` = 272 + 388, `pending_overflow` = 562 UO lines, and gateway = sidecars − health checks proved that the evidence was complete and consistent, not just plausible.
7. **The sidecar's cost is small; its value grows with scale.** About 1 ms per hop on this laptop. With two services, a gateway alone would suffice. With many services in many languages, uniform telemetry and policy per instance is what service meshes sell.
8. **Working alone meant owning every layer.** Python, SQL safety, Spark networking, Envoy, Docker networking, Windows shells and test design all failed at least once. Writing a script that captures evidence automatically paid for itself many times, because every fix could be re-verified in minutes.

---

## 8. References and Appendices

### 8.1 References

- Envoy Proxy documentation, v1.31:
  - Access log formats and response flags: https://www.envoyproxy.io/docs/envoy/v1.31.0/configuration/observability/access_log/usage
  - Circuit breaking: https://www.envoyproxy.io/docs/envoy/v1.31.0/intro/arch_overview/upstream/circuit_breaking
  - Health checking: https://www.envoyproxy.io/docs/envoy/v1.31.0/intro/arch_overview/upstream/health_checking
  - Health check API (`retriable_statuses`, `no_traffic_interval`): https://www.envoyproxy.io/docs/envoy/v1.31.0/api-v3/config/core/v3/health_check.proto
  - Retry semantics and `x-envoy` headers: https://www.envoyproxy.io/docs/envoy/v1.31.0/configuration/http/http_filters/router_filter
  - Local rate limit filter: https://www.envoyproxy.io/docs/envoy/v1.31.0/configuration/http/http_filters/local_rate_limit_filter
  - Administration interface: https://www.envoyproxy.io/docs/envoy/v1.31.0/operations/admin
- FastAPI: https://fastapi.tiangolo.com/
- asyncpg: https://magicstack.github.io/asyncpg/
- Apache Spark standalone mode: https://spark.apache.org/docs/latest/spark-standalone.html
- Docker Compose `network_mode`: https://docs.docker.com/reference/compose-file/services/#network_mode
- hey HTTP load generator: https://github.com/rakyll/hey
- Project 2 of this course (Spark analytics stack), which provides the PostgreSQL warehouse and Spark cluster.

### Appendix A: Evidence index

| Path | Contents |
|---|---|
| `evidence/access-logs/01…14-*.log` | One scenario each: command, client result, headers, body, all access-log lines for that request id |
| `evidence/clusters-output/01…05-*.txt` | Gateway `/clusters` at each failover step |
| `evidence/admin/{gateway,sidecar-1,sidecar-2}/` | `server_info.json`, `listeners.txt`, `clusters.txt`, `stats_upstream_rq.txt`, `config_dump.json`, `stats_prometheus.txt` |
| `evidence/stats-counters.txt` | Section 9.2 counters for all three proxies |
| `evidence/test-results.txt` | pytest output, 53 passed |
| `load/results/20261205-160225/` | `summary.md` and the full `hey` output plus per-proxy flag counts for scenarios A–F |

### Appendix B: Command reference (Git Bash)

```
bash scripts/start-all.sh
docker compose run --rm -T tests > evidence/test-results.txt 2>&1
bash scripts/capture-evidence.sh
bash load/run-load-test.sh
curl -s 127.0.0.1:9901/clusters | grep health_flags
curl -s "127.0.0.1:9901/stats?filter=upstream_rq"
docker compose logs --no-log-prefix gateway sidecar-1 sidecar-2 | grep <x-request-id>
docker compose restart gateway
bash scripts/stop-all.sh --all
```

### Appendix C: Configuration values at a glance

| Setting | Gateway | Sidecar |
|---|---|---|
| Listener | :10000 | :15001 / :15002 |
| Admin | 127.0.0.1:9901 | 127.0.0.1:9902 / 9903 |
| Route timeout | 15 s (`/api/`), 120 s (Spark), 5 s (job status, `/health`) | 30 s |
| Retries | 3, per try 5 s, on `5xx,reset,connect-failure`, `previous_hosts` | none |
| Circuit breaker | 100 / 50 / 200, max_retries 3 | 50 / 25 / 100 |
| Health check | 3 s / 5 s, 3 / 2, no-traffic 5 s, retriable 5xx | 2 s / 5 s, 3 / 2, no-traffic 5 s, retriable 5xx |
| Rate limit | 100 tokens, +100 per 1 s | – |
| Load balancing | round robin, panic threshold 0 | single static host |
