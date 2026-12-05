"""Integration tests through the Envoy gateway on port 10000.

These need the whole stack running (scripts/start-all.sh): every request goes
client -> gateway -> sidecar -> Data API -> PostgreSQL / Spark.

Run:  docker compose run --rm tests tests/test_through_gateway.py
(GATEWAY_URL and GATEWAY_ADMIN_URL point at the gateway container.)
"""

import os
import time

import httpx
import pytest

GATEWAY = os.environ.get("GATEWAY_URL", "http://localhost:10000")
ADMIN = os.environ.get("GATEWAY_ADMIN_URL", "http://localhost:9901")

pytestmark = pytest.mark.integration


def _gateway_up():
    try:
        return httpx.get(f"{ADMIN}/ready", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


if not _gateway_up():
    pytest.skip(f"gateway admin {ADMIN} not reachable - start the stack first",
                allow_module_level=True)


@pytest.fixture(scope="module")
def gw():
    with httpx.Client(base_url=GATEWAY, timeout=30) as client:
        yield client


def counter(name):
    """Read one counter from the gateway's /stats."""
    text = httpx.get(f"{ADMIN}/stats", params={"filter": f"^{name}$"}, timeout=5).text
    for line in text.splitlines():
        key, _, value = line.partition(": ")
        if key == name:
            return int(value)
    return 0


def test_health_through_both_proxies(gw):
    r = gw.get("/health")
    assert r.status_code == 200
    assert r.json()["checks"]["postgres"]["status"] == "ok"
    assert r.json()["checks"]["spark"]["status"] == "ok"
    assert r.headers["server"] == "envoy"
    assert r.headers["x-backend-instance"].startswith("instance-")


def test_tables_and_schema(gw):
    tables = gw.get("/api/tables").json()["tables"]
    names = [t["name"] for t in tables]
    assert "customers" in names
    schema = gw.get("/api/tables/customers/schema").json()
    assert "customer_id" in [c["name"] for c in schema["columns"]]


def test_select_query(gw):
    r = gw.post("/api/query", json={"sql": "SELECT COUNT(*) AS n FROM customers"})
    assert r.status_code == 200
    assert r.json()["rows"][0]["n"] > 0


def test_rejected_query_is_400_and_not_retried(gw):
    before = counter("cluster.backend_cluster.upstream_rq_retry")
    r = gw.post("/api/query", json={"sql": "DROP TABLE customers"})
    assert r.status_code == 400
    assert counter("cluster.backend_cluster.upstream_rq_retry") == before


def test_503_is_retried_three_times(gw):
    before = counter("cluster.backend_cluster.upstream_rq_retry")
    r = gw.get("/api/fail", params={"code": 503})
    assert r.status_code == 503
    assert counter("cluster.backend_cluster.upstream_rq_retry") - before == 3


def test_unknown_path_has_no_route(gw):
    r = gw.get("/definitely/not/routed")
    assert r.status_code == 404
    assert "x-backend-instance" not in r.headers      # answered by Envoy, not the app


def test_maintenance_is_answered_by_envoy(gw):
    r = gw.get("/maintenance")
    assert r.status_code == 503
    assert r.json()["status"] == "maintenance"
    assert "x-backend-instance" not in r.headers


def test_request_id_is_returned(gw):
    assert gw.get("/api/tables").headers.get("x-request-id")


def healthy_endpoints():
    text = httpx.get(f"{ADMIN}/clusters", timeout=5).text
    return sum(1 for line in text.splitlines()
               if line.startswith("backend_cluster::") and line.endswith("::health_flags::healthy"))


def test_load_balancing_uses_both_instances(gw):
    # Both endpoints must be in rotation first (e.g. after a failover test)
    deadline = time.time() + 60
    while healthy_endpoints() < 2 and time.time() < deadline:
        time.sleep(2)
    assert healthy_endpoints() == 2, "both backends should be healthy at the gateway"
    seen = {gw.get("/api/tables").headers["x-backend-instance"] for _ in range(10)}
    assert seen == {"instance-1", "instance-2"}


@pytest.mark.slow
def test_spark_job_runs_and_status_returns_to_same_instance(gw):
    job = gw.post("/api/spark/jobs", json={"type": "sum_range", "n": 100000})
    assert job.status_code == 202
    job_id = job.json()["job_id"]
    owner = job.headers["x-backend-instance"]
    deadline = time.time() + 180
    while time.time() < deadline:
        r = gw.get(f"/api/spark/jobs/{job_id}")
        assert r.status_code == 200
        assert r.headers["x-backend-instance"] == owner     # routed by job id
        if r.json()["status"] in ("succeeded", "failed"):
            break
        time.sleep(3)
    assert r.json()["status"] == "succeeded", r.json()
    assert r.json()["result"] == {"count": 100000, "sum": 4999950000}
