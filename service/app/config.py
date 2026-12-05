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
    # Time allowed for each dependency check in /health
    health_timeout_s: float = float(os.environ.get("HEALTH_TIMEOUT_S", "1.5"))


settings = Settings()
