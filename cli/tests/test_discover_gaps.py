"""Gaps in the inventory and in the facts CodeCop derives from it."""

from pathlib import Path

from codecop import scenarios
from codecop.access import query_filters, table_access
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

RUNS = ("CREATE TABLE app.runs (account_id String, job_id String, created_at DateTime, model String) "
        "ENGINE = MergeTree PARTITION BY toYYYYMM(created_at) ORDER BY (account_id, job_id, created_at)")


GIN_MAIN = '''package main

import (
	"github.com/gin-gonic/gin"

	"example.com/app/handlers"
)

func main() {
	r := gin.New()
	orgHandler := handlers.NewOrgHandler(nil).
		WithAudit(nil).
		WithModules(nil)
	plain := handlers.NewOrgHandler(nil)
	api := r.Group("/api")
	orgs := api.Group("/orgs")
	{
		orgs.GET("", orgHandler.List)
		orgs.GET("/:oid", plain.Get)
	}
	r.Run()
}
'''
GIN_HANDLERS = '''package handlers

import (
	"database/sql"

	"github.com/gin-gonic/gin"
	_ "github.com/lib/pq"
)

type OrgHandler struct{ db *sql.DB }

func NewOrgHandler(db *sql.DB) *OrgHandler { return &OrgHandler{db: db} }

func (h *OrgHandler) WithAudit(a any) *OrgHandler { return h }

func (h *OrgHandler) WithModules(m any) *OrgHandler { return h }

func (h *OrgHandler) List(c *gin.Context) {
	h.db.QueryContext(c, "SELECT id, name FROM accounts WHERE deleted_at IS NULL")
}

func (h *OrgHandler) Get(c *gin.Context) {
	h.db.QueryContext(c, "SELECT id, name FROM accounts WHERE id = $1", c.Param("oid"))
}
'''


def test_a_handler_built_by_a_chain_of_with_methods_is_an_entry_point(tmp_path: Path):
    """A handler built by a With-chain (`h := handlers.NewOrgHandler(...).WithModules(...)`) left routes without a
    handler (the variable's type was the chain's last call, not the constructor's)."""
    for name, body in {"cmd/app/main.go": GIN_MAIN, "handlers/org.go": GIN_HANDLERS, "go.mod": "module example.com/app\n"}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    inv = discover(tmp_path)
    routes = {e["name"]: e.get("symbol") for e in inv["entry_points"] if e["kind"] == "http"}
    assert routes.get("GET /api/orgs") == "(*OrgHandler).List" and routes.get("GET /api/orgs/:oid") == "(*OrgHandler).Get", routes
    lists = next(s for s in inv["call_sites"] if "deleted_at IS NULL" in (s.get("sql") or ""))
    assert [o["name"] for o in lists["origins"] if o["kind"] == "http"] == ["GET /api/orgs"]


def test_a_column_of_the_joined_table_is_not_a_filter_on_this_one():
    sql = ("SELECT r.model, count() FROM app.runs AS r JOIN app.calls AS t ON t.run_id = r.run_id "
           "WHERE r.account_id = {org:String} AND t.job_id = {job:String} GROUP BY r.model")
    got = query_filters(sql, "app.runs", {"account_id", "job_id", "created_at", "model"})
    assert got == {"account_id": "eq"}, got
    access = table_access(RUNS, "app.runs", sql)
    assert {f["column"]: f["key"] for f in access["filters"]} == {"account_id": "used"}
    # the same column through this table's own alias, its own name, or unqualified, is this table's
    for where in ("r.job_id = {job:String}", "runs.job_id = {job:String}", "job_id = {job:String}"):
        sql2 = sql.replace("t.job_id = {job:String}", where)
        assert query_filters(sql2, "app.runs", {"account_id", "job_id"}) == {"account_id": "eq", "job_id": "eq"}, where
    # a subquery's alias is another source
    sub = ("SELECT r.model FROM app.runs r JOIN (SELECT run_id, job_id FROM app.calls) s ON s.run_id = r.run_id "
           "WHERE s.job_id = {job:String}")
    assert query_filters(sub, "app.runs", {"job_id"}) == {}
