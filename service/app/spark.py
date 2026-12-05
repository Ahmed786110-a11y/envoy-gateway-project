"""Spark access: a health check against the Spark master, and small PySpark jobs.

Jobs run in a background thread so the HTTP request returns at once with a job
id. Each job starts its own SparkSession on the existing cluster and stops it
when done, so an idle service holds no cluster resources.
"""

import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx

from .config import settings

# One job at a time per instance: the shared Spark worker has only 2 cores.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spark-job")
_jobs = {}
_jobs_lock = threading.Lock()

JOB_TYPES = {
    "sum_range": "Sum and count of the integers 0..n-1 (spark.range)",
    "estimate_pi": "Monte Carlo estimate of pi using n random points",
}
MAX_N = 50_000_000


class SparkUnavailable(RuntimeError):
    """The Spark master cannot be reached or has no live worker."""


_master_cache = {"at": 0.0, "value": None}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
async def check_master():
    """Ask the Spark master's status API whether it is ALIVE with a live worker.

    Uses the master's JSON endpoint instead of starting a SparkSession, so the
    check is real but costs milliseconds and no cluster resources. A healthy
    answer is reused for a couple of seconds, because both proxies call /health
    every 5 s and the Spark master shares the laptop with everything else.
    """
    cached = _master_cache["value"]
    if cached and time.monotonic() - _master_cache["at"] < settings.spark_status_cache_s:
        return cached
    url = settings.spark_master_ui.rstrip("/") + "/json/"
    try:
        async with httpx.AsyncClient(timeout=settings.health_timeout_s) as client:
            response = await client.get(url)
            response.raise_for_status()
            info = response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise SparkUnavailable(f"Spark master check failed: {e!r}") from e
    status = info.get("status")
    workers = info.get("aliveworkers", 0)
    if status != "ALIVE" or workers < 1:
        raise SparkUnavailable(f"Spark master status={status}, alive workers={workers}")
    result = {"master_status": status, "alive_workers": workers,
              "cores": info.get("cores"), "url": info.get("url")}
    _master_cache.update(at=time.monotonic(), value=result)
    return result


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
def _spark_session(app_name):
    from pyspark.sql import SparkSession   # imported lazily: the JVM starts only for a job
    return (SparkSession.builder
            .appName(app_name)
            .master(settings.spark_master)
            # Executors on the Spark worker must connect back to this driver:
            # advertise this container's IP, not its random hostname.
            .config("spark.driver.host", socket.gethostbyname(socket.gethostname()))
            .config("spark.driver.bindAddress", "0.0.0.0")
            .config("spark.driver.memory", "512m")
            .config("spark.executor.memory", "512m")
            .config("spark.cores.max", "1")
            .config("spark.ui.enabled", "false")
            .getOrCreate())


def _run_job(job_id):
    with _jobs_lock:
        job = _jobs[job_id]
        job["status"] = "running"
        job["started_at"] = _now()
    start = time.monotonic()
    spark = None
    try:
        spark = _spark_session(f"data-api-{job_id}")
        n = job["params"]["n"]
        if job["type"] == "sum_range":
            row = spark.range(n).selectExpr("count(*) AS count", "sum(id) AS total").first()
            result = {"count": row["count"], "sum": row["total"]}
        else:  # estimate_pi
            row = (spark.range(n)
                   .selectExpr("rand(42) AS x", "rand(7) AS y")
                   .selectExpr("avg(CASE WHEN x * x + y * y <= 1 THEN 4.0 ELSE 0.0 END) AS pi")
                   .first())
            result = {"pi": round(float(row["pi"]), 6), "points": n}
        status, error = "succeeded", None
    except Exception as e:  # report any failure in the job record
        status, result, error = "failed", None, f"{type(e).__name__}: {e}"
    finally:
        if spark is not None:
            spark.stop()
    with _jobs_lock:
        job.update(status=status, result=result, error=error, finished_at=_now(),
                   duration_seconds=round(time.monotonic() - start, 2))


def submit_job(job_type, n):
    """Register a job, queue it, and return its record."""
    # The id starts with the instance name, so the gateway can route a status
    # lookup back to the instance that holds the job (the registry is in memory).
    job_id = f"{settings.instance}-{uuid.uuid4().hex[:12]}"
    job = {"job_id": job_id, "type": job_type, "params": {"n": n},
           "status": "queued", "instance": settings.instance,
           "submitted_at": _now(), "started_at": None, "finished_at": None,
           "duration_seconds": None, "result": None, "error": None}
    with _jobs_lock:
        _jobs[job_id] = job
        snapshot = dict(job)      # copy before the worker thread can change it
    _executor.submit(_run_job, job_id)
    return snapshot


def get_job(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None
