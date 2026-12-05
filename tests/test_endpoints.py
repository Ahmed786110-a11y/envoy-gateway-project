"""Unit tests for the Data API.

The service is called in-process (no network, no proxies). PostgreSQL and
Spark are replaced with fakes, so these tests check the service's own
behaviour: status codes, error mapping, query safety, the instance header and
the Spark job registry.

Run:  docker compose run --rm tests tests/test_endpoints.py
"""

import asyncio

import httpx
import pytest

from app import db, spark
from app.config import settings
from app.main import app


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def healthy_dependencies(monkeypatch):
    async def ping():
        return None

    async def check_master():
        return {"master_status": "ALIVE", "alive_workers": 1, "cores": 2, "url": "spark://test:7077"}

    monkeypatch.setattr(db, "ping", ping)
    monkeypatch.setattr(spark, "check_master", check_master)


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------
async def test_health_ok_when_both_dependencies_answer(client, healthy_dependencies):
    r = await client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["checks"]["postgres"]["status"] == "ok"
    assert body["checks"]["spark"]["status"] == "ok"


async def test_health_503_when_postgres_is_down(client, healthy_dependencies, monkeypatch):
    async def ping():
        raise db.DatabaseUnavailable("connection refused")
    monkeypatch.setattr(db, "ping", ping)
    r = await client.get("/health")
    assert r.status_code == 503
    assert r.json()["checks"]["postgres"]["status"] == "error"
    assert r.json()["checks"]["spark"]["status"] == "ok"


async def test_health_503_when_spark_is_down(client, healthy_dependencies, monkeypatch):
    async def check_master():
        raise spark.SparkUnavailable("no live worker")
    monkeypatch.setattr(spark, "check_master", check_master)
    r = await client.get("/health")
    assert r.status_code == 503
    assert r.json()["checks"]["spark"]["status"] == "error"


# ---------------------------------------------------------------------------
# Instance header (needed to see load balancing)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/health", "/api/fail?code=500", "/api/does-not-exist"])
async def test_every_response_carries_instance_header(client, healthy_dependencies, path):
    r = await client.get(path)
    assert r.headers["x-backend-instance"] == settings.instance


# ---------------------------------------------------------------------------
# /api/tables
# ---------------------------------------------------------------------------
async def test_list_tables(client, monkeypatch):
    async def list_tables(schema):
        return [{"name": "customers", "type": "BASE TABLE"}, {"name": "orders", "type": "BASE TABLE"}]
    monkeypatch.setattr(db, "list_tables", list_tables)
    r = await client.get("/api/tables")
    assert r.status_code == 200
    assert r.json()["count"] == 2
    assert [t["name"] for t in r.json()["tables"]] == ["customers", "orders"]


async def test_table_schema_found(client, monkeypatch):
    async def table_schema(schema, table):
        return [{"name": "customer_id", "type": "integer", "nullable": False, "default": None}]
    monkeypatch.setattr(db, "table_schema", table_schema)
    r = await client.get("/api/tables/customers/schema")
    assert r.status_code == 200
    assert r.json()["columns"][0]["name"] == "customer_id"


async def test_table_schema_unknown_table_is_404(client, monkeypatch):
    async def table_schema(schema, table):
        return None
    monkeypatch.setattr(db, "table_schema", table_schema)
    r = await client.get("/api/tables/nope/schema")
    assert r.status_code == 404


async def test_database_down_is_503_not_500(client, monkeypatch):
    async def list_tables(schema):
        raise db.DatabaseUnavailable("connection refused")
    monkeypatch.setattr(db, "list_tables", list_tables)
    r = await client.get("/api/tables")
    assert r.status_code == 503


# ---------------------------------------------------------------------------
# /api/query - SELECT only; rejected queries are 4xx, never 5xx
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "select * from customers where city = 'X'",
    "SELECT 1;",
    "-- a comment\nSELECT customer_id FROM customers",
    "  SELECT a.x FROM (SELECT 1 AS x) a  ",
])
def test_select_queries_are_accepted(sql):
    assert db.check_select_only(sql).lower().startswith("select")


@pytest.mark.parametrize("sql", [
    "DELETE FROM customers",
    "UPDATE customers SET city = 'X'",
    "DROP TABLE customers",
    "INSERT INTO customers VALUES (1)",
    "SELECT 1; DROP TABLE customers",
    "SELECT * INTO copy_of_customers FROM customers",
    "WITH x AS (DELETE FROM customers RETURNING *) SELECT * FROM x",
    "",
    "   ",
    "/* SELECT */ TRUNCATE customers",
])
def test_non_select_queries_are_rejected(sql):
    with pytest.raises(db.QueryRejected):
        db.check_select_only(sql)


async def test_rejected_query_returns_400(client):
    r = await client.post("/api/query", json={"sql": "DELETE FROM customers"})
    assert r.status_code == 400          # 4xx: the gateway must NOT retry it
    assert "rejected" in r.json()["detail"]


async def test_query_returns_rows(client, monkeypatch):
    async def run_select(sql, limit):
        return ["customer_type", "n"], [{"customer_type": "VIP", "n": 3}], False
    monkeypatch.setattr(db, "run_select", run_select)
    r = await client.post("/api/query", json={"sql": "SELECT customer_type, COUNT(*) AS n FROM customers GROUP BY 1"})
    assert r.status_code == 200
    assert r.json()["rows"] == [{"customer_type": "VIP", "n": 3}]
    assert r.json()["row_count"] == 1


async def test_query_limit_is_capped(client, monkeypatch):
    seen = {}

    async def run_select(sql, limit):
        seen["limit"] = limit
        return [], [], False
    monkeypatch.setattr(db, "run_select", run_select)
    await client.post("/api/query", json={"sql": "SELECT 1", "limit": 10_000_000})
    assert seen["limit"] == settings.query_row_limit


async def test_query_with_database_down_is_503(client, monkeypatch):
    async def run_select(sql, limit):
        raise db.DatabaseUnavailable("connection refused")
    monkeypatch.setattr(db, "run_select", run_select)
    r = await client.post("/api/query", json={"sql": "SELECT 1"})
    assert r.status_code == 503


# ---------------------------------------------------------------------------
# /api/slow and /api/fail
# ---------------------------------------------------------------------------
async def test_slow_sleeps(client):
    r = await client.get("/api/slow", params={"seconds": 0.2})
    assert r.status_code == 200
    assert r.json()["slept_seconds"] == 0.2


async def test_slow_rejects_too_long(client):
    r = await client.get("/api/slow", params={"seconds": settings.slow_max_seconds + 1})
    assert r.status_code == 400


@pytest.mark.parametrize("code", [500, 503, 429, 404])
async def test_fail_returns_requested_status(client, code):
    r = await client.get("/api/fail", params={"code": code})
    assert r.status_code == code


async def test_fail_rejects_non_error_codes(client):
    r = await client.get("/api/fail", params={"code": 200})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# /api/spark/jobs - in-memory registry, Spark replaced by a fake session
# ---------------------------------------------------------------------------
class _FakeFrame:
    def __init__(self, n, fail=False):
        self.n, self.fail = n, fail

    def selectExpr(self, *exprs):
        return self

    def first(self):
        if self.fail:
            raise RuntimeError("executor lost")
        return {"count": self.n, "total": self.n * (self.n - 1) // 2, "pi": 3.14159}


class _FakeSession:
    def __init__(self, fail=False):
        self.fail, self.stopped = fail, False

    def range(self, n):
        return _FakeFrame(n, self.fail)

    def stop(self):
        self.stopped = True


class _InlineExecutor:
    """Runs submitted work immediately, so the test needs no waiting."""
    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture
def fake_spark(monkeypatch):
    session = _FakeSession()
    monkeypatch.setattr(spark, "_spark_session", lambda name: session)
    monkeypatch.setattr(spark, "_executor", _InlineExecutor())
    return session


async def test_spark_job_submit_and_status(client, fake_spark):
    r = await client.post("/api/spark/jobs", json={"type": "sum_range", "n": 1000})
    assert r.status_code == 202
    job = r.json()
    # The id starts with the instance name: the gateway routes status lookups on it
    assert job["job_id"].startswith(settings.instance + "-")

    r = await client.get(f"/api/spark/jobs/{job['job_id']}")
    assert r.status_code == 200
    assert r.json()["status"] == "succeeded"
    assert r.json()["result"] == {"count": 1000, "sum": 499500}
    assert fake_spark.stopped           # the SparkSession is always stopped


async def test_spark_job_failure_is_reported(client, monkeypatch):
    monkeypatch.setattr(spark, "_spark_session", lambda name: _FakeSession(fail=True))
    monkeypatch.setattr(spark, "_executor", _InlineExecutor())
    job = (await client.post("/api/spark/jobs", json={"type": "estimate_pi", "n": 10})).json()
    status = (await client.get(f"/api/spark/jobs/{job['job_id']}")).json()
    assert status["status"] == "failed"
    assert "executor lost" in status["error"]


async def test_unknown_job_is_404(client):
    r = await client.get("/api/spark/jobs/instance-1-000000000000")
    assert r.status_code == 404


@pytest.mark.parametrize("body", [{"type": "rm -rf", "n": 10}, {"type": "sum_range", "n": 0},
                                  {"type": "sum_range", "n": spark.MAX_N + 1}])
async def test_invalid_job_requests_are_422(client, body):
    r = await client.post("/api/spark/jobs", json=body)
    assert r.status_code == 422


async def test_concurrent_requests_are_served(client, healthy_dependencies):
    responses = await asyncio.gather(*[client.get("/api/slow", params={"seconds": 0.3}) for _ in range(10)])
    assert all(r.status_code == 200 for r in responses)
