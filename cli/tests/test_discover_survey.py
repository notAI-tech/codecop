"""Discovery cases, each on a minimal program written for the test."""

from pathlib import Path


from codecop import rank
from codecop.discover import discover
from codecop.discover.base import BARE_DDL, is_test_path, looks_like_sql, path_engine, receiver_engine  # noqa: F401

BT = "`"


def run(tmp_path: Path, files: dict[str, str], **kw) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT) if name.endswith(".go") else body)
    return discover(tmp_path, **kw)


def sites(inv: dict, **where) -> list[dict]:
    return [c for c in inv["call_sites"] if all(c[k] == v for k, v in where.items())]


PGX = 'package store\n\nimport (\n\t"context"\n\t"github.com/jackc/pgx/v5/pgxpool"\n)\n\ntype Store struct{ pool *pgxpool.Pool }\n'


# ---- the file-size limit is a setting, and a file over it is reported ----------------------------------


# ---- a call is never explained by literals from test files, nor by unrelated literals -------------------

HANDLER = PGX + '''
type Reader interface{ GetList(ctx context.Context, q string) error }
type Handler struct{ reader Reader }

func (h *Handler) List(ctx context.Context, queries map[string]*Request) error {
	for _, chq := range queries {
		if err := h.reader.GetList(ctx, chq.Query); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) GetList(ctx context.Context, query string) error {
	_, err := s.pool.Query(ctx, query)
	return err
}
'''


def test_a_field_name_shared_by_unrelated_structs_explains_nothing(tmp_path):
    other = '''package store

var reports = []Report{{Query: "SELECT r FROM report_rows WHERE day = $1"}}
var alerts = []Alert{{Query: "SELECT a FROM alert_rows WHERE day = $1"}}
'''
    inv = run(tmp_path, {"app/handler.go": HANDLER, "app/other.go": other})
    at_call = [s for s in sites(inv, file="app/handler.go") if "GetList" in s["sink"]]
    assert all(s["sql"] is None for s in at_call) and len(at_call) <= 1


# ---- if / else alternatives are variants, never one concatenated statement ------------------------------


# ---- engine labels -------------------------------------------------------------------------------------


# ---- tables and sites from the wrong place --------------------------------------------------------------


# ---- templated table names -----------------------------------------------------------------------------


def test_placeholder_table_names_and_templated_ddl(tmp_path):
    client = '''package ch

import "strings"

var tables = []string{
	~
CREATE TABLE IF NOT EXISTS otel_logs @on_cluster (
     Timestamp DateTime64(9),
     ServiceName LowCardinality(String),
     Body String
) ENGINE @merge_tree
PARTITION BY toDate(Timestamp)
ORDER BY (ServiceName, Timestamp)
~,
}

func ReplaceTables(query string, distributed bool) string {
	for _, t := range []string{"otel_logs"} {
		query = strings.ReplaceAll(query, "@@table_"+t+"@@", t)
	}
	return query
}
'''
    logs = '''package store

import (
	"context"
	"github.com/ClickHouse/clickhouse-go/v2"
)

type Client struct{ conn clickhouse.Conn }

func (c *Client) GetLogs(ctx context.Context) error {
	_, err := c.conn.Query(ctx, "SELECT Timestamp, Body FROM @@table_otel_logs@@ WHERE ServiceName = @service LIMIT 100")
	return err
}

func (c *Client) GetOther(ctx context.Context) error {
	_, err := c.conn.Query(ctx, "SELECT a FROM @@table_not_defined_anywhere@@ WHERE a = 1")
	return err
}
'''
    inv = run(tmp_path, {"ch/client.go": client, "store/logs.go": logs, "go.mod": "module example.com/x\n"})
    table = next(t for t in inv["tables"] if t["name"] == "otel_logs")
    assert table["engine"] == "@merge_tree" and [c["name"] for c in table["columns"]] == ["Timestamp", "ServiceName", "Body"]
    assert table["order_by"] == "(ServiceName, Timestamp)"
    by_symbol = {s["symbol"]: s for s in sites(inv, file="store/logs.go")}
    logs_site = by_symbol["(*Client).GetLogs"]
    assert logs_site["tables"] == ["otel_logs"] and logs_site["parse_ok"] and logs_site["engine"] == "clickhouse"
    assert logs_site["template_tables"] == {"@@table_otel_logs@@": "otel_logs"}
    assert "FROM otel_logs WHERE" in logs_site["sql"]
    other = by_symbol["(*Client).GetOther"]
    assert other["tables"] == ["«@@table_not_defined_anywhere@@»"] and other["parse_ok"]
    assert rank.eligible(logs_site, "clickhouse")


# ---- renames --------------------------------------------------------------------------------------------


# ---- file counts ----------------------------------------------------------------------------------------


# ---- project engine ------------------------------------------------------------------------------------


# ---- the same alternatives in Python, and through a Go helper --------------------------------

def test_python_appends_in_if_and_else_give_one_statement_each(tmp_path):
    body = '''import psycopg2

def categories(conn, order, only_unread):
    q = "SELECT id, title FROM categories WHERE user_id = %s"
    if only_unread:
        q += " AND unread > 0"
    if order == "alphabetical":
        q += " ORDER BY title ASC"
    elif order == "recent":
        q += " ORDER BY checked_at DESC"
    else:
        q += " ORDER BY unread DESC, title ASC"
    return conn.execute(q)
'''
    inv = run(tmp_path, {"app/category.py": body})
    got = sites(inv, file="app/category.py")
    assert len(got) == 3 and all(s["parse_ok"] and s["sql"].count("ORDER BY") == 1 for s in got)
    assert all("AND unread > 0" in s["sql"] and s["tables"] == ["categories"] for s in got)
    assert len({s["id"] for s in got}) == 3


def test_alternatives_survive_a_helper_and_a_concatenation(tmp_path):
    body = PGX + '''
func source(withActivity bool) string {
	sql := "WITH rows AS (SELECT id FROM apps)"
	if withActivity {
		sql += ", activity AS (SELECT app_id, count(*) AS n FROM events GROUP BY app_id)"
	} else {
		sql += ", activity AS (SELECT id AS app_id, 0 AS n FROM apps)"
	}
	return sql
}

func (s *Store) List(ctx context.Context) error {
	_, err := s.pool.Query(ctx, source(true)+" SELECT r.id, a.n FROM rows r JOIN activity a ON a.app_id = r.id")
	return err
}
'''
    inv = run(tmp_path, {"app/list.go": body})
    got = [s for s in sites(inv, file="app/list.go") if s["symbol"] == "(*Store).List"]
    assert len(got) == 2 and all(s["parse_ok"] and s["sql"].count("activity AS") == 1 for s in got)
    assert sorted(tuple(sorted(s["tables"])) for s in got) == [("apps",), ("apps", "events")]
