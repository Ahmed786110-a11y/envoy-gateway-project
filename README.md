# Envoy API Gateway and Sidecar Project

DATA 430, Project 4. Author: Ahmed (GitHub: [Ahmed786110-a11y](https://github.com/Ahmed786110-a11y)). Solo project.

A FastAPI **Data API** runs over the PostgreSQL warehouse and Spark cluster from Project 2. Two instances of it run, and each one has its own **Envoy sidecar**. An **Envoy edge gateway** sits in front of both and handles routing, retries, timeouts, rate limiting, circuit breaking, health checks and load balancing.

```
client ──► gateway :10000 ──► sidecar-1 :15001 ──► backend-1 127.0.0.1:8000 ─┐
          (admin :9901)   └─► sidecar-2 :15002 ──► backend-2 127.0.0.1:8001 ─┴─► PostgreSQL + Spark (Project 2)
                              (admin :9902/:9903)
```

| Document | Contents |
|---|---|
| [docs/PROJECT_REPORT.md](docs/PROJECT_REPORT.md) | The full report: design, implementation, results, testing, challenges, lessons |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, network layout, ports, request path |
| [docs/ENVOY_GATEWAY.md](docs/ENVOY_GATEWAY.md) | Gateway configuration, the Section 7.3 questions, response flags |
| [docs/SIDECAR_AND_OBSERVABILITY.md](docs/SIDECAR_AND_OBSERVABILITY.md) | Sidecar pattern, admin endpoints, counters, a single request traced, latency |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Every problem met while building this, with the fix |

## Prerequisites

- Windows 10/11 with **Docker Desktop** (WSL 2 backend). Give WSL enough memory in `%UserProfile%\.wslconfig`:
  ```
  [wsl2]
  memory=4GB
  swap=4GB
  ```
- **Git for Windows** (provides Git Bash, which runs the `.sh` scripts).
- The **Project 2 stack** (`spark-etl-project`) in the folder next to this one. It provides:
  - containers `etl-postgres`, `spark-master`, `spark-worker`
  - the Docker network `spark-etl-project_default`
  - the image `spark-etl-spark:3.5.9`, which the Data API image is built from

  ```
  DATA 430\
  ├── spark-etl-project\        (Project 2)
  └── envoy-gateway-project\    (this repository)
  ```

## Setup

```
git clone https://github.com/Ahmed786110-a11y/envoy-gateway-project.git
cd envoy-gateway-project
copy .env.example .env
```

Fill in `.env` with the values for your Project 2 database. **`.env` is git-ignored and must never be committed.**

```
POSTGRES_DSN=postgresql://<user>:<password>@etl-postgres:5432/<database>
POSTGRES_SCHEMA=public
SPARK_MASTER=spark://spark-master:7077
SPARK_MASTER_UI=http://spark-master:8080
```

Build the images once:

```
docker compose build
docker compose --profile load build
```

## Run

In **Git Bash**, from the project folder:

```
bash scripts/start-all.sh     # starts Project 2's PostgreSQL + Spark, validates the 3 Envoy configs, starts everything, waits for 2 healthy backends
bash scripts/stop-all.sh      # stops this project
bash scripts/stop-all.sh --all  # also stops Project 2's containers
```

## Verify

In PowerShell, use `curl.exe`, not `curl`, because `curl` is an alias for `Invoke-WebRequest`:

```
curl.exe -i http://127.0.0.1:10000/health
curl.exe -i http://127.0.0.1:10000/api/tables
curl.exe -s http://127.0.0.1:9901/clusters | findstr health_flags
```

Each response carries `x-request-id` (set by the gateway) and `x-backend-instance` (set by the app), so you can see which instance answered.

| Endpoint | Method | Purpose |
|---|---|---|
| `/health` | GET | 200 only if PostgreSQL answers `SELECT 1` **and** the Spark master is ALIVE with a worker |
| `/api/tables` | GET | Tables in the warehouse schema |
| `/api/tables/{name}/schema` | GET | Columns of one table (404 if unknown) |
| `/api/query` | POST `{"sql": "...", "limit": 100}` | Read-only `SELECT` (anything else is rejected with 400) |
| `/api/spark/jobs` | POST `{"type": "sum_range", "n": 100000}` | Queue a PySpark job (202 + job id) |
| `/api/spark/jobs/{id}` | GET | Job status and result, routed to the instance that owns the job |
| `/api/slow?seconds=N` | GET | Sleeps N s (timeout demos) |
| `/api/fail?code=N` | GET | Returns status N (retry demos) |
| `/maintenance` | GET | Answered by the gateway itself (`direct_response` 503) |

On PowerShell, send a JSON body from a file, because its quoting breaks inline JSON:

```
'{"sql": "SELECT customer_type, COUNT(*) FROM customers GROUP BY 1"}' | Out-File -Encoding ascii $env:TEMP\q.json
curl.exe -X POST http://127.0.0.1:10000/api/query -H "content-type: application/json" --data-binary "@$env:TEMP\q.json"
```

## Tests, evidence and load tests

In **Git Bash**, with the stack running:

```
docker compose run --rm -T tests > evidence/test-results.txt 2>&1   # 43 unit + 10 through-the-gateway tests
bash scripts/capture-evidence.sh                                     # evidence/access-logs, clusters-output, admin, stats-counters.txt
bash load/run-load-test.sh                                           # load/results/<timestamp>/ with summary.md
```

Latest results: **53 passed**. The load-test summary is in [load/results/20261205-160225/summary.md](load/results/20261205-160225/summary.md).

## Ports

| Port | Bound to | What |
|---|---|---|
| 10000 | all interfaces | Gateway listener, the only intended entry point |
| 15001, 15002 | all interfaces | Sidecar listeners, published only for the with/without-sidecar latency tests |
| 9901, 9902, 9903 | **127.0.0.1 only** | Envoy admin (gateway, sidecar-1, sidecar-2) |
| 8000, 8001 | 127.0.0.1 inside each pod | The apps, reachable only through their sidecar |

> **Security:** The Envoy admin interface has **no authentication**. Through it, anyone can read the full configuration, drain listeners or shut Envoy down, so it must never be exposed publicly. Here it is published only on 127.0.0.1. This is a local demo: it also has no TLS and no client authentication. See [docs/SIDECAR_AND_OBSERVABILITY.md](docs/SIDECAR_AND_OBSERVABILITY.md#8-what-is-missing-for-production).

## Repository layout

```
service/          FastAPI app (app/main.py, db.py, spark.py, routes/), Dockerfile, requirements.txt
envoy/            gateway.yaml, sidecar-1.yaml, sidecar-2.yaml
scripts/          start-all.sh, stop-all.sh, capture-evidence.sh, lib.sh
tests/            test_endpoints.py (unit), test_through_gateway.py (integration)
load/             run-load-test.sh, Dockerfile (hey), results/
evidence/         access-logs/, clusters-output/, admin/, stats-counters.txt, test-results.txt
docs/             report and technical documents
docker-compose.yml, .env.example, .gitignore, .gitattributes
```
