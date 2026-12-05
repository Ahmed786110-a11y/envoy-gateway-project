"""POST /api/spark/jobs and GET /api/spark/jobs/{id}."""

from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import spark

router = APIRouter(prefix="/api/spark/jobs", tags=["spark"])


class JobRequest(BaseModel):
    type: Literal["sum_range", "estimate_pi"] = "sum_range"
    n: int = Field(1_000_000, ge=1, le=spark.MAX_N)


@router.post("")
async def submit(request: JobRequest):
    """Queue a small PySpark job; returns 202 with the job id straight away."""
    job = spark.submit_job(request.type, request.n)
    return JSONResponse(status_code=202, content=job)


@router.get("/{job_id}")
async def status(job_id: str):
    """Status (queued / running / succeeded / failed) and, when done, the result."""
    job = spark.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job '{job_id}' not found on this instance")
    return job
