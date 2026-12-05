"""GET /api/tables and GET /api/tables/{name}/schema."""

from fastapi import APIRouter, HTTPException

from .. import db
from ..config import settings

router = APIRouter(prefix="/api/tables", tags=["tables"])


@router.get("")
async def list_tables():
    """Tables in the configured PostgreSQL schema."""
    tables = await db.list_tables(settings.postgres_schema)
    return {"schema": settings.postgres_schema, "count": len(tables), "tables": tables}


@router.get("/{name}/schema")
async def table_schema(name: str):
    """Column names and types for one table (404 if it does not exist)."""
    columns = await db.table_schema(settings.postgres_schema, name)
    if columns is None:
        raise HTTPException(status_code=404,
                            detail=f"table '{name}' not found in schema '{settings.postgres_schema}'")
    return {"schema": settings.postgres_schema, "table": name,
            "column_count": len(columns), "columns": columns}
