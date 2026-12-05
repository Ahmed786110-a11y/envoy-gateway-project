# Architecture

## Overview

```mermaid
flowchart LR
    C[Client<br/>curl / hey / pytest] -->|:10000| G

    subgraph GW[gateway container]
      G[Envoy edge gateway<br/>admin :9901]
    end

    subgraph P1[pod-1 network namespace]
      S1[Envoy sidecar-1<br/>:15001, admin :9902] -->|127.0.0.1:8000| B1[backend-1<br/>FastAPI instance-1]
    end

    subgraph P2[pod-2 network namespace]
      S2[Envoy sidecar-2<br/>:15002, admin :9903] -->|127.0.0.1:8001| B2[backend-2<br/>FastAPI instance-2]
    end

    G -->|backend_cluster<br/>round robin| S1
    G -->|backend_cluster<br/>round robin| S2
    G -.->|backend_instance_1<br/>job ids instance-1-*| S1
    G -.->|backend_instance_2<br/>job ids instance-2-*| S2

    B1 --> PG[(etl-postgres<br/>PostgreSQL 16)]
    B2 --> PG
    B1 --> SM[spark-master :7077<br/>+ spark-worker]
    B2 --> SM
```

Everything runs on one laptop in Docker Desktop. All containers join the existing Docker network `spark-etl-project_default`, created by Project 2, so the apps reach `etl-postgres` and `spark-master` by name without copying any data.

## Components

| Component | Image | Role |
|---|---|---|
| `gateway` | `envoyproxy/envoy:v1.31-latest` (1.31.10) | Edge proxy: routing, rate limit, retries, timeouts, circuit breaker, active health checks, load balancing, access logs |
| `pod-1`, `pod-2` | `busybox:1.36` | Own a network namespace (the "pod") and publish its ports; they only sleep |
| `backend-1`, `backend-2` | `data-api:1.0` (built from `service/`, based on `spark-etl-spark:3.5.9`) | FastAPI + uvicorn, asyncpg pool (5 connections), PySpark client |
| `sidecar-1`, `sidecar-2` | `envoyproxy/envoy:v1.31-latest` | Inbound proxy in front of its own app: access log, health check, circuit breaker, timeout |
| `etl-postgres`, `spark-master`, `spark-worker` | Project 2 | Data warehouse and Spark standalone cluster (1 worker) |
| `loadgen`, `loadgen-pod1` | `loadgen-hey:1.0` (profile `load`) | `hey` load generator, on the shared network or inside pod-1 |
| `tests` | `data-api:1.0` (profile `test`) | pytest, run against the gateway |

## The sidecar pattern in Docker Compose

Kubernetes puts an app and its sidecar in one pod so that they share a network namespace. Compose does the same with `network_mode: "service:pod-N"`:

```yaml
pod-1:      { image: busybox, ports: ["15001:15001", "127.0.0.1:9902:9902"] }
backend-1:  { network_mode: "service:pod-1", environment: { PORT: "8000" } }
sidecar-1:  { network_mode: "service:pod-1" }
```

- The app listens on **127.0.0.1:8000**, so only processes inside pod-1 can reach it. The only way in from outside is the sidecar's listener on :15001.
- The sidecar reaches the app at `127.0.0.1:8000` (cluster `local_app`, type `STATIC`).
- The busybox pod container holds the namespace. The app and the sidecar can each be restarted without the other losing its network.
- Instance 2 is identical: :15002 → 127.0.0.1:8001. The two sidecar configs differ in exactly the 10 lines marked `# <-- instance`.

## Ports

| Port | Where | Published on host |
|---|---|---|
| 10000 | gateway `edge_listener` | 0.0.0.0:10000 |
| 9901 | gateway admin | 127.0.0.1 only |
| 15001 / 15002 | sidecar `inbound_listener` | 0.0.0.0 (used by load scenario B) |
| 9902 / 9903 | sidecar admin | 127.0.0.1 only |
| 8000 / 8001 | apps, inside their pod | not published |
| 5432, 7077, 8080 | PostgreSQL, Spark master, Spark UI | via Project 2 |

## Request path

1. The client sends `GET /api/tables` to `gateway:10000`.
2. The gateway's HTTP connection manager (`edge_http`) generates `x-request-id` and applies the **local rate limit** (100 tokens, refilled at 100/s).
3. The gateway matches the route `/api/` (15 s timeout, 3 retries, 5 s per try).
4. It picks a **healthy** endpoint of `backend_cluster` by round robin, subject to the **circuit breaker** (100 connections / 50 pending / 200 requests).
5. The gateway connects to `pod-N:1500N`, where the sidecar's `inbound_http` keeps the incoming `x-request-id` (`preserve_external_request_id`).
6. The sidecar forwards to `127.0.0.1:800N` (circuit breaker 50 / 25 / 100, route timeout 30 s).
7. The app queries PostgreSQL and adds `x-backend-instance`.
8. Each proxy writes one JSON access-log line on the way back. Both lines carry the same `request_id`.

[SIDECAR_AND_OBSERVABILITY.md](SIDECAR_AND_OBSERVABILITY.md#4-one-request-through-both-proxies) traces one real request through these steps.

## Routing table (gateway)

| Order | Match | Destination | Timeout | Retries |
|---|---|---|---|---|
| 1 | prefix `/maintenance` | `direct_response` 503 JSON | – | – |
| 2 | regex `^/api/spark/jobs/instance-1-[0-9a-f]+$` | `backend_instance_1` | 5 s | none |
| 3 | regex `^/api/spark/jobs/instance-2-[0-9a-f]+$` | `backend_instance_2` | 5 s | none |
| 4 | prefix `/api/spark/jobs` | `backend_cluster` | 120 s | none |
| 5 | prefix `/api/` | `backend_cluster` | 15 s | 3 on `5xx,reset,connect-failure`, 5 s per try, a different host each time |
| 6 | path `/health` | `backend_cluster` | 5 s | none |
| – | anything else | no route: **404 with flag NR** | | |

## Why job status is routed by id

Each instance keeps its Spark job registry **in memory**. A job submitted through instance-1 exists only there. The job id therefore starts with the instance name (`instance-1-3f9c…`), and routes 2 and 3 send the status lookup back to the owning instance through single-endpoint clusters. The integration test `test_spark_job_runs_and_status_returns_to_same_instance` checks this:
- the status request is answered by the instance that accepted the job;
- the result is `{"count": 100000, "sum": 4999950000}`.

## Health checking chain

| Checker | Target | Timeout / interval | Thresholds |
|---|---|---|---|
| App `/health` | PostgreSQL `SELECT 1` and Spark master `/json/` (in parallel) | 0.8 s each; a healthy Spark answer is cached 2 s | – |
| Sidecar → `local_app` | `127.0.0.1:800N/health` | 2 s / 5 s | 3 unhealthy, 2 healthy |
| Gateway → `backend_cluster` | `pod-N:1500N/health`, via the sidecar | 3 s / 5 s | 3 unhealthy, 2 healthy |

Each outer timeout is longer than the inner one, so an inner failure is reported as an HTTP 503 rather than turning into an outer timeout. Both Envoy checks set:
- `no_traffic_interval: 5s`, because the default is 60 s when a cluster is idle;
- `retriable_statuses: 500–599`, so that one 503 counts toward the threshold instead of ejecting the endpoint immediately (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#7-load-test-e-502-x-503-uh-with-one-instance)).
