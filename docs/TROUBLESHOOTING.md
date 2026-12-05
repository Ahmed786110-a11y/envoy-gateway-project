# Troubleshooting

Problems met while building this project (and, for §15, its Project 2 base) on Windows 11 with Docker Desktop. §14 is one that was prevented up front. Each entry gives the **symptom**, the **cause** and the **fix**.

## Quick diagnosis

Run these checks in order. The first one that fails is where the problem is.

| # | Check (Git Bash or PowerShell) | Expected |
|---|---|---|
| A | `docker ps --format "{{.Names}}" \| grep -E "etl-postgres\|spark-master\|spark-worker"` | all three listed (Project 2 is up) |
| B | `docker network ls \| grep spark-etl-project_default` | the network exists |
| C | `docker compose exec backend-1 curl -s 127.0.0.1:8000/health` | `"status":"ok"` with postgres and spark both ok |
| D | `curl.exe -s 127.0.0.1:9902/clusters \| findstr health_flags` | `local_app::127.0.0.1:8000::health_flags::healthy` |
| E | `curl.exe -s 127.0.0.1:9901/clusters \| findstr health_flags` | both `backend_cluster` endpoints `healthy` |

## Response flags reference

| Flag | Meaning | Typical cause in this project |
|---|---|---|
| `-` | No flag: normal | |
| `UH` | No healthy upstream | Every endpoint failed health checks (`healthy_panic_threshold: 0`) |
| `UF` | Upstream connection failure | App (seen by sidecar) or sidecar (seen by gateway) not listening |
| `URX` | Upstream retry limit exceeded | 3 retries used up; the last 5xx is returned |
| `NR` | No route | Path matches no route: 404 from Envoy |
| `UO` | Upstream overflow | Circuit breaker `max_pending_requests` reached: immediate 503 |
| `RL` | Rate limited | Local token bucket empty: 429 |
| `UT` | Upstream request timeout | Route timeout (15 s) reached: 504 |
| `DC` | Downstream connection termination | Logged by a sidecar when the gateway abandons a try |

---

## 1. `docker compose up -d` → "no configuration file provided: not found"

- **Cause:** The command was run outside the project folder. Compose looks for `docker-compose.yml` in the current directory.
- **Fix:** `cd` into the project first. The path contains spaces, so quote it:
  ```
  cd "C:\Users\<you>\Documents\COLLEGE\DATA 430\envoy-gateway-project"
  ```

## 2. Image build fails: `pip ... ReadTimeoutError` while downloading PySpark

- **Cause:** `pyspark` is a ~317 MB download. On a slow connection (about 21 kB/s here), pip's default 15 s read timeout expired.
- **Fix:** Build the Data API image **from Project 2's Spark image** (`FROM spark-etl-spark:3.5.9`), which already contains PySpark 3.5.9 and Java. Only the small packages are downloaded. `service/Dockerfile` also uses `pip install --default-timeout=120 --retries 10`.

## 3. `/health` returns 503: "POSTGRES_DSN is not set" / "Request URL is missing an 'http://' protocol"

- **Cause:** `.env` was copied from `.env.example`, whose values are intentionally empty.
- **Fix:** Fill in `.env` (see README). `env_file` is read when a container is **created**, so recreate the containers:
  ```
  docker compose up -d --force-recreate
  ```

## 4. Gateway returns `no healthy upstream` (503, flag UH)

- **Cause:** The gateway has no endpoint that passes health checks. The gateway's check goes through the sidecar to the app's `/health`, which needs both PostgreSQL and Spark. Any broken link (Project 2 not running, `.env` wrong, app crashed) makes every endpoint unhealthy.
- **Fix:** Run quick-diagnosis checks A–E and fix the first failing one. `bash scripts/start-all.sh` starts Project 2's containers first and waits until 2 endpoints are healthy.

## 5. After stopping a backend, the gateway takes about a minute to notice

- **Symptom:** `/clusters` kept showing `healthy` for a stopped app for up to 60 s.
- **Cause:** When a cluster has had no traffic recently, Envoy health-checks it only every **60 s** (`no_traffic_interval` default).
- **Fix:** `no_traffic_interval: 5s` on the gateway's and the sidecars' health checks.

## 6. Config edits have no effect (for example, still only one `health_flags` line)

- **Cause:** Envoy loads a static YAML config **only at start-up**. Editing the mounted file does nothing to a running proxy.
- **Fix:**
  ```
  docker compose restart gateway             # or sidecar-1 / sidecar-2
  ```
  `start-all.sh` validates all three configs (`envoy --mode validate`) and restarts the proxies.

## 7. Load test E: 502 x 503 UH with one instance

- **Symptom:** With backend-2 stopped, 40 concurrent clients calling the 0.5 s endpoint got **502 × 503** out of 1200. Every one was flagged `UH` by the gateway, and the sidecar logged none of them. In the same run, `08-load-balancing.log` showed 9 instance-1 / 1 instance-2, and scenario 12 showed `UH` instead of the expected `UF`/`URX`.
- **Diagnosis:** `UH` from the gateway means it had ejected its *only* healthy endpoint, for about 6 s (502 requests at 80 req/s). Yet `unhealthy_threshold: 3` should need about 15 s of failures. The cause is a rule in Envoy's HTTP health checker: a response outside the expected statuses ejects the host **immediately**, ignoring `unhealthy_threshold`, unless the status is listed in `retriable_statuses`. So a single slow `/health` answer that came back as 503 under load was enough. This was reproduced locally:
  - stopping the app for one check interval ejected the endpoint within 6 s;
  - after the fix, ejection took 3 failed checks (about 12 s).
- **Fix:** In all three configs:
  ```yaml
  http_health_check:
    path: "/health"
    retriable_statuses: [{ start: 500, end: 600 }]
  ```
- **Result:** Scenario E went to **1160 × 200, 0 errors**, load balancing to 5 / 5, and scenario 12 now shows sidecar `UF` and gateway `URX` with 4 attempts.

## 8. 503s with one instance and a failing load-balancing test (health-check timeouts did not nest)

- **Cause:**
  - The sidecar's health-check timeout was **1 s**.
  - The app's Spark check used a **1.5 s** timeout.
  - When the Spark master was slow, the sidecar abandoned `/health` before the app could answer and marked the app unhealthy.
- **Fix:** Make each layer finish inside the next one:
  - app checks **0.8 s** each, run in parallel, with a healthy Spark answer cached for **2 s** (both proxies call `/health` every 5 s);
  - sidecar timeout **2 s**;
  - gateway timeout **3 s**.

  An inner failure now arrives as a clean HTTP 503 rather than a timeout at the outer layer.

## 9. PowerShell: `curl` behaves strangely / JSON body is rejected

- **Cause 1:** In Windows PowerShell, `curl` is an alias for `Invoke-WebRequest`.
- **Fix 1:** Type `curl.exe`.
- **Cause 2:** PowerShell strips the inner double quotes when it passes `-d '{"sql": "..."}'` to a native program, so the API receives invalid JSON (`JSON decode error`).
- **Fix 2:** Write the body to a file and send it with `--data-binary`:
  ```
  '{"type": "sum_range", "n": 100000}' | Out-File -Encoding ascii $env:TEMP\job.json
  curl.exe -X POST http://127.0.0.1:10000/api/spark/jobs -H "content-type: application/json" --data-binary "@$env:TEMP\job.json"
  ```

## 10. Access-log lines appear about 10 s late (evidence script finds no lines)

- **Cause:** Envoy flushes access logs every 10 s by default.
- **Fix:** Start every proxy with `--file-flush-interval-msec 500`. `log_lines_for` in `scripts/lib.sh` also waits 2 s before searching.

## 11. Git Bash: `curl` returns HTTP 000 / docker volume paths are mangled

- **Cause:** Git Bash (MSYS) rewrites arguments that look like Unix paths. Setting `MSYS_NO_PATHCONV=1` for the whole script fixed `docker run -v` but broke curl's temporary-file paths, so every request reported `000`.
- **Fix:** Set `MSYS_NO_PATHCONV=1` only on the one `docker run -v "$HOST_ROOT/envoy:/cfg:ro"` command (with `HOST_ROOT=$(pwd -W)`, a Windows-style path). Scripts call `127.0.0.1` rather than `localhost`.

## 12. Sidecar counters in `stats-counters.txt` were all 0

- **Cause:** Envoy counters live in memory and reset when the process restarts. The counters were read *after* scenario 14, which stops and restarts both sidecars.
- **Fix:** `capture-evidence.sh` reads all counters **before** the sidecar-restart scenario.

## 13. `evidence/test-results.txt` shows on GitHub as "s p a c e d   o u t" text

- **Cause:** In Windows PowerShell 5, `>` writes UTF-16. PowerShell also wraps docker's progress messages on stderr as `NativeCommandError` text.
- **Fix:** Run the redirect in **Git Bash**:
  ```
  docker compose run --rm -T tests > evidence/test-results.txt 2>&1
  ```
  Or in PowerShell: `... 2>&1 | Out-File -Encoding utf8 evidence\test-results.txt`.

## 14. `$'\r': command not found` when running a `.sh` script (prevented)

- **Cause:** Git on Windows can check files out with CRLF line endings, which bash and Envoy's YAML parser do not accept.
- **Fix:** `.gitattributes` forces `eol=lf` for `*.sh`, `*.yaml`, `*.yml`, `*.py` and `Dockerfile`.

## 15. Docker Desktop freezes during Spark work

- **Cause:** By default WSL 2 may take most of the RAM, and the Spark JVMs, PostgreSQL, two app containers and three Envoys compete for it.
- **Fix:**
  - limit WSL in `%UserProfile%\.wslconfig` (`memory=4GB`, `swap=4GB`);
  - run Spark jobs with `spark.driver.memory` and `spark.executor.memory` at 512m and `spark.cores.max 1`;
  - stop the SparkSession after each job.
