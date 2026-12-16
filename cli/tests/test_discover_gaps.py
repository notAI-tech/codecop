"""Gaps in the inventory and in the facts CodeCop derives from it."""

from pathlib import Path

from codecop import scenarios
from codecop.discover import discover

BT = "`"
CH_CLIENT = '''package clickhouse

import (
	"context"
	"fmt"
	"strings"

	"github.com/ClickHouse/clickhouse-go/v2/lib/driver"
)

type Client struct{ conn driver.Conn }

type RunFilters struct{ JobID, From, To string }

func buildRunFilterSQL(f RunFilters) string {
	var sb strings.Builder
	if f.JobID != "" {
		sb.WriteString(fmt.Sprintf(" AND job_id = '%s'", f.JobID))
	}
	if f.From != "" {
		sb.WriteString(fmt.Sprintf(" AND created_at >= '%s'", f.From))
	}
	return sb.String()
}

func buildJobOnly(f RunFilters) string {
	var sb strings.Builder
	if f.JobID != "" {
		sb.WriteString(fmt.Sprintf(" AND job_id = '%s'", f.JobID))
	}
	return sb.String()
}

func (c *Client) ListRuns(ctx context.Context, org string, filters RunFilters) error {
	where := fmt.Sprintf("WHERE account_id = '%s'", org)
	where += buildRunFilterSQL(filters)
	countSQL := fmt.Sprintf("SELECT count() FROM app.runs %s", where)
	return c.conn.Exec(ctx, countSQL)
}

func (c *Client) ListByJob(ctx context.Context, org string, filters RunFilters) error {
	q := fmt.Sprintf("SELECT count() FROM app.runs WHERE account_id = '%s'%s", org, buildJobOnly(filters))
	return c.conn.Exec(ctx, q)
}
'''
SCHEMA = ("CREATE TABLE app.runs (account_id String, job_id String, created_at DateTime) ENGINE = MergeTree "
          "PARTITION BY toYYYYMM(created_at) ORDER BY (account_id, job_id, created_at);\n")


def test_no_time_bound_fires_when_the_only_run_time_part_is_an_optional_filter_helper(tmp_path: Path):
    (tmp_path / "ch").mkdir()
    (tmp_path / "ch" / "client.go").write_text(CH_CLIENT)
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001.sql").write_text(SCHEMA)
    inv = discover(tmp_path)
    runs = {s["symbol"]: s for s in inv["call_sites"] if "runs" in " ".join(s.get("tables") or []) and s.get("statement") == "select"}
    assert "«if(buildRunFilterSQL[filters]):" in runs["(*Client).ListRuns"]["sql"] and "created_at >=" in runs["(*Client).ListRuns"]["sql"]
    doc = scenarios.detect(inv)
    hits = {c["statement"]["symbol"]: c for c in doc["candidates"] if "no_time_bound" in str(c["rules"])}
    assert set(hits) == {"(*Client).ListRuns", "(*Client).ListByJob"}, sorted(hits)
    assert "bounded only when an optional filter is set (created_at)" in str(hits["(*Client).ListRuns"])
    assert "no optional filter of the statement bounds the time column" in str(hits["(*Client).ListByJob"])




def test_plain_query_follows_python_driver(tmp_path):
    for driver, expected in (("sqlite3", "sqlite"), ("psycopg", "postgres"), ("clickhouse_connect", "clickhouse")):
        root = tmp_path / driver
        root.mkdir()
        (root / "app.py").write_text(
            f'import {driver}\ndef read(db):\n    return db.query("select id from orders")\n'
        )
        assert [s["engine"] for s in discover(root)["call_sites"]] == [expected]
