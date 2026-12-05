"""Data API entry point.

Run (always bound to loopback, so only the Envoy sidecar can reach it):
    uvicorn app.main:app --host 127.0.0.1 --port 8000
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import db, spark
from .config import settings
from .routes import debug, health, query, spark_jobs, tables

log = logging.getLogger("data_api")


@asynccontextmanager
async def lifespan(app):
    try:
        await db.get_pool()          # warm up the pool if PostgreSQL is reachable
    except db.DatabaseUnavailable as e:
        log.warning("Starting without PostgreSQL: %s", e)   # /health will report 503
    yield
    await db.close_pool()


app = FastAPI(title="Data API", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def add_instance_header(request: Request, call_next):
    """Every response says which instance served it (load-balancing evidence)."""
    response = await call_next(request)
    response.headers["X-Backend-Instance"] = settings.instance
    return response


@app.exception_handler(db.DatabaseUnavailable)
async def database_unavailable(request, exc):
    return JSONResponse(status_code=503, content={"detail": str(exc)},
                        headers={"X-Backend-Instance": settings.instance})


@app.exception_handler(spark.SparkUnavailable)
async def spark_unavailable(request, exc):
    return JSONResponse(status_code=503, content={"detail": str(exc)},
                        headers={"X-Backend-Instance": settings.instance})


@app.get("/")
async def root():
    return {"service": "data-api", "instance": settings.instance,
            "endpoints": ["/health", "/api/tables", "/api/tables/{name}/schema",
                          "/api/query", "/api/spark/jobs", "/api/spark/jobs/{id}",
                          "/api/slow?seconds=N", "/api/fail?code=500"]}


app.include_router(health.router)
app.include_router(tables.router)
app.include_router(query.router)
app.include_router(spark_jobs.router)
app.include_router(debug.router)
