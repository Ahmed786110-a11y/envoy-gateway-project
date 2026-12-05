"""Settings, read only from environment variables (never hardcoded credentials)."""

import os
from dataclasses import dataclass


def _int(name, default):
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    # Identifies this instance in the X-Backend-Instance response header
    instance: str = os.environ.get("BACKEND_INSTANCE", "instance-1")
    # e.g. postgresql://user:password@etl-postgres:5432/etl_db  (from .env)
    postgres_dsn: str = os.environ.get("POSTGRES_DSN", "")
    postgres_schema: str = os.environ.get("POSTGRES_SCHEMA", "public")
    # Spark standalone master (jobs) and its web UI (health check)
    spark_master: str = os.environ.get("SPARK_MASTER", "spark://spark-master:7077")
    spark_master_ui: str = os.environ.get("SPARK_MASTER_UI", "http://spark-master:8080")
    # Limits for /api/query
    query_row_limit: int = _int("QUERY_ROW_LIMIT", 1000)
    query_timeout_ms: int = _int("QUERY_TIMEOUT_MS", 10000)
    # Upper bound for /api/slow
    slow_max_seconds: int = _int("SLOW_MAX_SECONDS", 60)
    # Time allowed for each dependency check in /health. The two checks run in
    # parallel, so /health answers within this time - well inside the sidecar's
    # health-check timeout (2 s) and the gateway's (3 s).
    health_timeout_s: float = float(os.environ.get("HEALTH_TIMEOUT_S", "0.8"))
    # How long a Spark master answer is reused (two proxies health-check every 5 s)
    spark_status_cache_s: float = float(os.environ.get("SPARK_STATUS_CACHE_S", "2"))


settings = Settings()
