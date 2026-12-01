"""The transaction kind's PostgreSQL scenarios in the sandbox container (marker `sandbox`: needs podman or docker)."""

import pytest

from codecop.kinds.transaction import measure as M, plan, scenarios as S
from codecop.kinds.transaction.sandbox import PgSandbox

pytestmark = pytest.mark.sandbox

CATALOG = {"connections": {"pg": {"engine": "postgres", "tables": [
    {"name": "runs", "create_sql": "CREATE TABLE runs (id text PRIMARY KEY, schedule_id uuid NOT NULL, status text NOT NULL, "
                                   "queued_at timestamptz NOT NULL DEFAULT now(), output jsonb)"},
    {"name": "schedules", "create_sql": "CREATE TABLE schedules (id uuid PRIMARY KEY, webhook_id uuid, status text NOT NULL)"},
    {"name": "deliveries", "create_sql": "CREATE TABLE deliveries (run_id text PRIMARY KEY REFERENCES runs (id), webhook_id uuid NOT NULL, "
                                         "delivered_at timestamptz NOT NULL DEFAULT now())"},
]}}}
POLL = ("SELECT r.id, r.status FROM runs r JOIN schedules s ON s.id = r.schedule_id LEFT JOIN deliveries d ON d.run_id = r.id "
        "WHERE s.webhook_id = $1 AND s.status <> 'deleted' AND d.run_id IS NULL AND r.status IN ('succeeded', 'failed') "
        "AND r.queued_at > now() - interval '2 days' ORDER BY r.queued_at LIMIT $2")
MARK = ("INSERT INTO deliveries (run_id, webhook_id) SELECT r.id, $1 FROM runs r JOIN schedules s ON s.id = r.schedule_id "
        "WHERE r.id = $2 AND s.webhook_id = $1 ON CONFLICT (run_id) DO NOTHING")
FAST = {"runs": 2, "workers": [1], "timeout_s": 90}


@pytest.fixture(scope="module")
def pg():
    with PgSandbox({"memory": "400m"}) as sb:
        yield sb


def mk(pg):
    db = pg.database()
    return lambda _st: db


def test_poll_then_mark_extracted_statements(pg):
    facts = plan.facts_for({"scenario": "poll_then_mark", "engine": "postgres", "select_sql": POLL, "mark_sql": MARK},
                           {}, CATALOG, {"items": 40, "batch": 10, "think_ms": 5})
    assert facts["statements"] == "extracted", facts.get("fallback")
    scn = S.build("poll_then_mark", facts)
    m = M.measure(scn, mk(pg), FAST)
    v = M.judge(scn, m)
    assert (v["state"], v["held"]) == ("fixed", True)
    assert m["runs"]["before"][0]["duplicates"] > 0 and m["runs"]["after"][0]["duplicates"] == 0


@pytest.mark.parametrize("code,facts", [
    ("queue_claim", {"items": 120, "sessions": 6, "think_ms": 5}),
    ("lock_order", {"sessions": 6, "operations": 25}),
    ("fk_without_index", {"parents": 2000, "children": 40000, "sessions": 6, "operations": 15}),
    ("read_modify_write", {"sessions": 6, "operations": 40}),
    ("call_in_transaction", {"sessions": 8, "operations": 5, "think_ms": 30}),
])
def test_postgres_scenarios(pg, code, facts):
    scn = S.build(code, {"engine": "postgres", **facts})
    m = M.measure(scn, mk(pg), FAST)
    v = M.judge(scn, m)
    assert v["state"] == "fixed", (code, v, m["runs"])
    assert v["held"] is not False
