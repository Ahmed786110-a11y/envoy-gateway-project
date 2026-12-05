"""POST /api/query - run a read-only SELECT and return the rows as JSON."""

import asyncpg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import db
from ..config import settings

router = APIRouter(tags=["query"])


class QueryRequest(BaseModel):
    sql: str = Field(..., examples=["SELECT customer_type, COUNT(*) FROM customers GROUP BY 1"])
    limit: int = Field(100, ge=1, description="Maximum rows to return")


@router.post("/api/query")
async def run_query(request: QueryRequest):
    """A rejected or invalid query is a CLIENT error, so it returns 400, never 5xx.

    This matters at the gateway: Envoy retries 5xx responses, and retrying a
    query that can never succeed would only multiply the load.
    """
    limit = min(request.limit, settings.query_row_limit)
    try:
        columns, rows, truncated = await db.run_select(request.sql, limit)
    except db.QueryRejected as e:
        raise HTTPException(status_code=400, detail=f"query rejected: {e}")
    except asyncpg.exceptions.QueryCanceledError:
        raise HTTPException(status_code=400, detail="query took too long and was cancelled")
    except asyncpg.PostgresError as e:
        # Syntax errors, unknown tables, read-only violations ... all caused by the query
        raise HTTPException(status_code=400, detail=f"query failed: {e}")
    return {"columns": columns, "row_count": len(rows), "truncated": truncated, "rows": rows}
