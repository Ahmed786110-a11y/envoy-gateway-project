"""Endpoints that exist only to exercise the proxies on demand."""

import asyncio

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from ..config import settings

router = APIRouter(prefix="/api", tags=["debug"])


@router.get("/slow")
async def slow(seconds: float = Query(1.0, ge=0)):
    """Sleep for N seconds: demonstrates gateway timeouts and per-try timeouts."""
    if seconds > settings.slow_max_seconds:
        raise HTTPException(status_code=400,
                            detail=f"seconds must be at most {settings.slow_max_seconds}")
    await asyncio.sleep(seconds)
    return {"slept_seconds": seconds, "instance": settings.instance}


@router.get("/fail")
async def fail(code: int = Query(500)):
    """Return the requested status code: triggers retries and circuit breakers."""
    if not 400 <= code <= 599:
        raise HTTPException(status_code=400, detail="code must be between 400 and 599")
    return JSONResponse(status_code=code,
                        content={"error": f"deliberate failure with status {code}",
                                 "instance": settings.instance})
