"""GET /health - genuinely checks both dependencies (used by Envoy health checks)."""

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db, spark
from ..config import settings

router = APIRouter()


@router.get("/health")
async def health():
    """200 when PostgreSQL answers a query AND the Spark master is alive, else 503."""
    async def check_postgres():
        await db.ping()
        return {"status": "ok"}

    async def check_spark():
        return {"status": "ok", **(await spark.check_master())}

    results = await asyncio.gather(check_postgres(), check_spark(), return_exceptions=True)
    checks = {}
    for name, result in zip(("postgres", "spark"), results):
        checks[name] = ({"status": "error", "detail": str(result)}
                        if isinstance(result, Exception) else result)
    healthy = all(c["status"] == "ok" for c in checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ok" if healthy else "unavailable",
                 "instance": settings.instance, "checks": checks})
