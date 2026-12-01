"""Discovery cases, each on a minimal program written for the test."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from codecop import rank
from codecop.cli import app
from codecop.discover import discover
from codecop.discover.base import BARE_DDL, is_test_path, looks_like_sql, path_engine, receiver_engine  # noqa: F401
from codecop.discover.schema import Table, find_renames, find_tables, merge_tables
from codecop.sqlinfo import analyze, guess_engine, resolve_template_tokens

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

def big_go_file(queries: int) -> str:
    body = "".join(
        f'\nfunc (s *Store) Get{n}(ctx context.Context) error {{\n\t_, err := s.pool.Exec(ctx, "SELECT id, name FROM things_{n} WHERE id = $1")\n\treturn err\n}}\n'
        for n in range(queries))
    return PGX + body


def test_a_large_generated_file_is_read_by_default(tmp_path):
    text = big_go_file(40) + "// " + "x" * 1_600_000 + "\n"      # larger than the old silent cutoff of 1,500,000 bytes
    inv = run(tmp_path, {"db/queries.sql.go": text})
    assert len(sites(inv, file="db/queries.sql.go")) == 40
    assert inv["skipped_files"] == [] and inv["summary"]["files_skipped_too_large"] == 0


def test_a_file_over_the_limit_is_listed_with_its_size(tmp_path):
    text = big_go_file(3)
    inv = run(tmp_path, {"db/queries.sql.go": text, "db/small.go": PGX}, max_file_bytes=200)
    assert sites(inv, file="db/queries.sql.go") == []
    assert {"file": "db/queries.sql.go", "bytes": len(text.encode())} in inv["skipped_files"]
    assert inv["summary"]["files_skipped_too_large"] == len(inv["skipped_files"]) >= 1
    assert inv["summary"]["max_file_bytes"] == 200


def test_the_limit_is_read_from_codecop_toml_and_the_summary_names_the_file(tmp_path):
    run(tmp_path, {"db/queries.sql.go": big_go_file(3), "codecop.toml": "[discover]\nmax_file_bytes = 300\n"}, max_file_bytes=300)
    result = CliRunner().invoke(app, ["discover", str(tmp_path), "--out", str(tmp_path / "out")])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "Not read, over 300 bytes" in flat and "db/queries.sql.go" in flat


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
HANDLER_TEST = '''package store

import "testing"

func TestList(t *testing.T) {
	cases := []Case{
		{Query: "SELECT a FROM test_one WHERE id = 1"},
		{Query: "SELECT b FROM test_two WHERE id = 2"},
		{Query: "SELECT c FROM test_three WHERE id = 3"},
	}
	_ = cases
}
'''


def test_a_field_argument_is_not_resolved_from_test_literals(tmp_path):
    inv = run(tmp_path, {"app/handler.go": HANDLER, "app/handler_test.go": HANDLER_TEST})
    at_call = [s for s in sites(inv, file="app/handler.go") if "GetList" in s["sink"]]
    assert len(at_call) <= 1                                   # one call, never one site per literal
    assert all(s["sql"] is None for s in at_call)              # and never SQL that only tests contain
    assert not any("test_one" in (s["sql"] or "") for s in sites(inv, is_test=False))


def test_a_field_name_shared_by_unrelated_structs_explains_nothing(tmp_path):
    other = '''package store

var reports = []Report{{Query: "SELECT r FROM report_rows WHERE day = $1"}}
var alerts = []Alert{{Query: "SELECT a FROM alert_rows WHERE day = $1"}}
'''
    inv = run(tmp_path, {"app/handler.go": HANDLER, "app/other.go": other})
    at_call = [s for s in sites(inv, file="app/handler.go") if "GetList" in s["sink"]]
    assert all(s["sql"] is None for s in at_call) and len(at_call) <= 1


def test_a_field_of_one_struct_type_still_resolves(tmp_path):
    body = PGX + '''
type stmt struct{ insert string }

var users = stmt{insert: "INSERT INTO users (id) VALUES ($1)"}
var teams = stmt{insert: "INSERT INTO teams (id) VALUES ($1)"}

func (s *Store) Save(ctx context.Context, st stmt) error {
	_, err := s.pool.Exec(ctx, st.insert)
	return err
}
'''
    inv = run(tmp_path, {"app/save.go": body})
    got = sorted(s["tables"][0] for s in sites(inv, file="app/save.go", statement="insert"))
    assert got == ["teams", "users"]


# ---- if / else alternatives are variants, never one concatenated statement ------------------------------

def test_appends_in_if_and_else_give_one_statement_each(tmp_path):
    body = PGX + '''
func (s *Store) Categories(ctx context.Context, order string) error {
	query := ~SELECT c.id, c.title FROM categories c WHERE c.user_id = $1~
	if order == "alphabetical" {
		query += ~ ORDER BY c.title ASC~
	} else {
		query += ~ ORDER BY c.unread DESC, c.title ASC~
	}
	_, err := s.pool.Query(ctx, query)
	return err
}
'''
    inv = run(tmp_path, {"app/category.go": body})
    got = sites(inv, file="app/category.go")
    assert len(got) == 2
    assert all(s["parse_ok"] and s["statement"] == "select" and s["tables"] == ["categories"] for s in got)
    assert all(s["sql"].count("ORDER BY") == 1 for s in got)
    assert {s["sql"].split("ORDER BY")[1].strip() for s in got} == {"c.title ASC", "c.unread DESC, c.title ASC"}
    assert len({s["id"] for s in got}) == 2 and all(s["resolution"] == "template" for s in got)


def test_switch_cases_are_alternatives_and_an_optional_filter_is_still_one_statement(tmp_path):
    body = PGX + '''
func (s *Store) Feeds(ctx context.Context, mode int, onlyUnread bool) error {
	query := "SELECT id FROM feeds WHERE user_id = $1"
	if onlyUnread {
		query += " AND unread > 0"
	}
	switch mode {
	case 1:
		query += " ORDER BY title"
	case 2:
		query += " ORDER BY checked_at DESC"
	default:
		query += " ORDER BY id"
	}
	_, err := s.pool.Query(ctx, query)
	return err
}
'''
    inv = run(tmp_path, {"app/feeds.go": body})
    got = sites(inv, file="app/feeds.go")
    assert len(got) == 3 and all(s["parse_ok"] and s["sql"].count("ORDER BY") == 1 for s in got)
    assert all("AND unread > 0" in s["sql"] for s in got)     # a lone optional clause stays in, as before


def test_too_many_alternatives_become_one_run_time_part(tmp_path):
    arms = "".join(f'\tcase {n}:\n\t\tquery += " ORDER BY c{n}"\n' for n in range(5))
    body = PGX + '''
func (s *Store) Many(ctx context.Context, a int, b int) error {
	query := "SELECT id FROM feeds WHERE user_id = $1"
	switch a {
''' + arms + '''	}
	_, err := s.pool.Query(ctx, query)
	return err
}
'''
    inv = run(tmp_path, {"app/many.go": body}, settings={"max_variants": 3})
    got = sites(inv, file="app/many.go")
    assert len(got) == 1 and got[0]["sql"].count("ORDER BY") == 0 and "«" in got[0]["sql"]
    assert got[0]["parse_ok"] and got[0]["tables"] == ["feeds"]


# ---- engine labels -------------------------------------------------------------------------------------

def test_dollar_parameters_do_not_turn_a_clickhouse_call_into_postgres():
    sql = "SELECT tenant, data FROM usage AS u1 GLOBAL INNER JOIN (SELECT tenant FROM usage) AS t1 ON u1.tenant = t1.tenant WHERE ts > $1"
    assert guess_engine(sql, "clickhouse")[0] == "clickhouse"                 # the driver hint breaks the tie
    assert guess_engine(sql, "clickhouse", by_receiver=True) == ("clickhouse", "sql")
    # `$1` alone: the receiver of the call excuses it, the file's imports do not (another client may be Postgres)
    assert guess_engine("SELECT a FROM usage WHERE ts > $1", "clickhouse", by_receiver=True) == ("clickhouse", "hint")
    assert guess_engine("SELECT a FROM usage WHERE ts > $1", "clickhouse") == ("postgres", "sql")
    assert guess_engine("SELECT a FROM usage WHERE ts > $1", "") == ("postgres", "sql")          # no other evidence: as before
    assert guess_engine("SELECT a FROM usage WHERE ts > $1 RETURNING a", "sqlite") == ("sqlite", "hint")
    assert guess_engine("SELECT a FROM jobs WHERE id = ? FOR UPDATE", "mysql") == ("mysql", "hint")
    assert guess_engine("SELECT pg_advisory_lock($1)", "clickhouse", by_receiver=True) == ("postgres", "sql")   # real Postgres syntax still wins
    assert guess_engine("SELECT FROM_UNIXTIME(ts), DATE_SUB(now(), INTERVAL 1 DAY) FROM t", "") == ("", "")     # MySQL and ClickHouse both have these


def test_mysql_syntax_is_recognised():
    assert guess_engine("SELECT id FROM docs WHERE MATCH (title, body) AGAINST (? IN BOOLEAN MODE)", "")[0] == "mysql"
    assert guess_engine("INSERT INTO t (a) VALUES (?) ON DUPLICATE KEY UPDATE a = VALUES(a)", "")[0] == "mysql"
    assert guess_engine("CREATE TABLE t (id INT AUTO_INCREMENT) ENGINE=InnoDB", "")[0] == "mysql"
    assert analyze("SELECT id FROM docs WHERE MATCH (title) AGAINST (? IN BOOLEAN MODE)").parse_ok


def test_receiver_and_path_name_the_engine():
    assert receiver_engine("s.chConn.Select") == "clickhouse"
    assert receiver_engine("self.pg_pool.fetch") == "postgres"
    assert receiver_engine("r.chConn.Query") == "clickhouse"
    assert receiver_engine("ch.Send") == ""                    # a Go channel, not ClickHouse
    assert receiver_engine("db.Query") == "" and receiver_engine("Query") == ""
    assert path_engine("common/persistence/sql/sqlplugin/sqlite/admin.go") == "sqlite"
    assert path_engine("common/persistence/sql/sqlplugin/postgresql/admin.go") == "postgres"
    assert path_engine("jdbc-mysql/src/main/java/app/MysqlRepository.java") == "mysql"
    assert path_engine("migrations/clickhouse/0001_init.sql") == "clickhouse"
    assert path_engine("pkg/store/users.go") == ""


def test_receiver_evidence_reaches_the_inventory(tmp_path):
    body = '''package usage

import (
	"context"
	"database/sql"
)

type Manager struct {
	chConn Conn
	db             *sql.DB
}

func (m *Manager) Collect(ctx context.Context) error {
	return m.chConn.Select(ctx, nil, "SELECT tenant, data FROM usage_rows WHERE ts > $1")
}

func (m *Manager) Orgs(ctx context.Context) error {
	_, err := m.db.QueryContext(ctx, "SELECT id FROM orgs WHERE id = ?")
	return err
}
'''
    inv = run(tmp_path, {"usage/manager.go": body, "go.mod": "module example.com/x\n"})
    by_table = {s["tables"][0]: s for s in sites(inv, file="usage/manager.go")}
    assert (by_table["usage_rows"]["engine"], by_table["usage_rows"]["engine_basis"]) == ("clickhouse", "receiver")
    assert by_table["orgs"]["engine"] == ""


PLUGIN = '''package {pkg}

import "database/sql"

type db struct{{ conn *sql.DB }}

// Exec executes a statement
func (d *db) Exec(stmt string, args ...any) error {{
	_, err := d.conn.Exec(stmt, args...)
	return err
}}

func (d *db) CreateVersionTable() error {{
	return d.Exec("CREATE TABLE schema_version (db_name VARCHAR(255), version VARCHAR(64))")
}}

func (d *db) ReadVersion(name string) error {{
	return d.Exec("SELECT version FROM schema_version WHERE db_name = ?", name)
}}
'''


def test_same_named_wrappers_in_sibling_packages_keep_their_own_engine(tmp_path):
    files = {f"sqlplugin/{d}/admin.go": PLUGIN.format(pkg=d) for d in ("mysql", "postgresql", "sqlite")}
    inv = run(tmp_path, {**files, "go.mod": "module example.com/x\n"})
    for d, engine in (("mysql", "mysql"), ("postgresql", "postgres"), ("sqlite", "sqlite")):
        got = [s for s in sites(inv, file=f"sqlplugin/{d}/admin.go") if s["sql"]]
        assert got and {s["engine"] for s in got} == {engine}, (d, [(s["engine"], s["engine_basis"]) for s in got])


def test_mysql_full_text_search_in_java_is_not_cypher(tmp_path):
    java = '''package app;

import java.sql.Connection;
import java.sql.PreparedStatement;

public class DocRepository {
    private Connection conn;

    public PreparedStatement search(String q) throws Exception {
        return conn.prepareStatement("SELECT id, title FROM docs WHERE MATCH (title, body) AGAINST (? IN BOOLEAN MODE)");
    }

    public PreparedStatement fragment(String q) throws Exception {
        return conn.prepareStatement("MATCH (title, body) AGAINST (? IN BOOLEAN MODE)");
    }
}
'''
    inv = run(tmp_path, {"src/main/java/app/DocRepository.java": java})
    got = sites(inv, language="java")
    assert not any(s["engine"] == "cypher" for s in got)
    full = [s for s in got if s["statement"] == "select"]
    assert len(full) == 1 and full[0]["engine"] == "mysql" and full[0]["tables"] == ["docs"]


# ---- tables and sites from the wrong place --------------------------------------------------------------

def test_test_paths_include_test_utility_packages():
    assert is_test_path("src/app/testutils/factories.py")
    assert is_test_path("pkg/testing/fake_db.go") and is_test_path("lib/test_utils/db.py")
    assert not is_test_path("src/app/contest/models.py") and not is_test_path("src/app/attestation.py")


def test_a_table_defined_only_in_tests_is_marked_and_never_preferred(tmp_path):
    inv = run(tmp_path, {
        "tests/fixtures/schema.py": 'DDL = """CREATE TABLE logs (ts DateTime, body String, extra String, more String) ENGINE = MergeTree ORDER BY ts"""\n'
                                    'EVIL = """CREATE TABLE evil (x Int32) ENGINE = Memory"""\n',
        "app/schema.py": 'DDL = """CREATE TABLE logs (ts DateTime, body String) ENGINE = MergeTree ORDER BY ts"""\n',
    })
    tables = {t["name"]: t for t in inv["tables"]}
    assert tables["evil"]["test_only"] is True
    assert tables["logs"]["test_only"] is False and tables["logs"]["defined_at"][0].startswith("app/schema.py")
    assert len(tables["logs"]["columns"]) == 2                 # the application's definition, though the fixture has more columns
    assert inv["summary"]["tables_defined_in_tests_only"] == 1


def test_ddl_keywords_alone_are_not_a_statement(tmp_path):
    assert BARE_DDL.match("ALTER TABLE ") and BARE_DDL.match("CREATE VIEW") and BARE_DDL.match("DROP TABLE IF EXISTS ")
    assert not BARE_DDL.match("ALTER TABLE users ADD COLUMN age INT")
    assert looks_like_sql("ALTER TABLE users ADD COLUMN age INT") and looks_like_sql("CREATE VIEW v AS SELECT 1")
    go = '''package sqlschema

func (c *Column) ToDropSQL(f Formatter, table string) []byte {
	sql := []byte{}
	sql = append(sql, "ALTER TABLE "...)
	sql = f.AppendIdent(sql, table)
	sql = append(sql, " DROP COLUMN "...)
	return sql
}

var kinds = []string{"CREATE VIEW", "CREATE TABLE", "ALTER TABLE"}
'''
    rust = 'pub fn check(line: &str) -> bool {\n    line.starts_with("CREATE VIEW") || line.starts_with("ALTER TABLE ")\n}\n'
    # a statement that starts with those words and goes on to name its table is still found
    java = '''package app;

import java.sql.Statement;

public class Fix {
    public void run(Statement statement, String schema) throws Exception {
        statement.execute("ALTER TABLE " + schema + ".ORG_INVITATION DROP FOREIGN KEY FK_ORG");
    }
}
'''
    inv = run(tmp_path, {"pkg/sqlschema/column.go": go, "src/diff_check.rs": rust, "src/main/java/app/Fix.java": java})
    ddl = [s for s in inv["call_sites"] if s["statement"] == "ddl"]
    assert [s["file"] for s in ddl] == ["src/main/java/app/Fix.java"] and "ORG_INVITATION" in ddl[0]["sql"]


# ---- templated table names -----------------------------------------------------------------------------

def test_template_tokens_resolve_to_defined_tables_or_stay_run_time_parts():
    known = {"otel_logs", "events"}
    lookup = lambda cands: next((c for c in cands if c in known), None)
    sql, resolved = resolve_template_tokens("SELECT Body FROM @@table_otel_logs@@ WHERE ts > @from", lookup)
    assert sql == "SELECT Body FROM otel_logs WHERE ts > @from" and resolved == {"@@table_otel_logs@@": "otel_logs"}
    # a token that is not where a table is named never becomes a table, whatever it is called
    sql, resolved = resolve_template_tokens("SELECT a FROM src @@EVENTS@@ WHERE b = {{ .Events }}", lookup)
    assert sql == "SELECT a FROM src «@@EVENTS@@» WHERE b = «{{ .Events }}»" and resolved == {}
    sql, resolved = resolve_template_tokens("SELECT a FROM {{ .EventsTable }} JOIN ${other} o ON 1 = 1", lookup)
    assert sql == "SELECT a FROM events JOIN «${other}» o ON 1 = 1" and resolved == {"{{ .EventsTable }}": "events"}
    sql, resolved = resolve_template_tokens('''SELECT a FROM {events_table} WHERE j = '{"k": 1}' ''', lookup)
    assert sql.startswith("SELECT a FROM events WHERE") and '{"k": 1}' in sql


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


def test_ddl_in_a_template_file_is_read(tmp_path):
    inv = run(tmp_path, {
        "deploy/schema.sql.tmpl": "CREATE TABLE IF NOT EXISTS {{ .Database }}.spans {{ .OnCluster }} (\n  trace_id String,\n  ts DateTime\n) ENGINE = MergeTree ORDER BY ts;\n",
        "app/q.py": 'def f(client):\n    return client.query("SELECT trace_id FROM spans WHERE ts > now() - 60")\n',
    })
    table = next(t for t in inv["tables"] if t["name"] == "spans")
    assert table["engine"] == "MergeTree" and table["defined_at"] == ["deploy/schema.sql.tmpl:1"]


# ---- renames --------------------------------------------------------------------------------------------

def test_table_and_column_renames_are_followed_in_migration_order(tmp_path):
    inv = run(tmp_path, {
        "migrations/0001_first.up.sql": "CREATE TABLE queue (id UUID PRIMARY KEY, script_path TEXT, tag TEXT);\n"
                                        "CREATE TABLE job (id UUID PRIMARY KEY, kind TEXT);\n",
        "migrations/0002_rename.up.sql": "ALTER TABLE queue RENAME TO v2_job_queue;\nALTER TABLE IF EXISTS job RENAME TO v2_job;\n"
                                         "ALTER TABLE v2_job_queue RENAME COLUMN script_path TO runnable_path;\n",
        "migrations/0010_compat.up.sql": "CREATE TABLE queue (id UUID, note TEXT);\n",
        "src/read.py": 'def f(db):\n    return db.execute("SELECT id, runnable_path FROM v2_job_queue WHERE tag = %s")\n',
    })
    tables = {t["name"]: t for t in inv["tables"]}
    assert tables["v2_job_queue"]["renamed_from"] == ["queue"] and tables["v2_job"]["renamed_from"] == ["job"]
    assert [c["name"] for c in tables["v2_job_queue"]["columns"]] == ["id", "runnable_path", "tag"]
    assert tables["v2_job_queue"]["defined_at"][0] == "migrations/0001_first.up.sql:1"
    assert "job" not in tables
    # the name created again after the rename is a new table
    assert [c["name"] for c in tables["queue"]["columns"]] == ["id", "note"] and tables["queue"]["renamed_from"] == []


def test_rename_details():
    assert find_renames("m.sql", "RENAME TABLE logs TO logs_old;\nalter table public.a rename to b;") == [
        {"kind": "table", "table": "logs", "to": "logs_old", "at": "m.sql:1"},
        {"kind": "table", "table": "public.a", "to": "b", "at": "m.sql:2"}]
    assert find_renames("m.sql", "ALTER INDEX idx_a RENAME TO idx_b; ALTER TABLE t RENAME CONSTRAINT c1 TO c2;") == []
    made = find_tables("m/0001.sql", "CREATE TABLE public.a (id INT, x TEXT);")
    out = merge_tables(made, set(), find_renames("m/0002.sql", "ALTER TABLE public.a RENAME TO b;"))
    assert [t.name for t in out] == ["public.b"] and out[0].renamed_from == ["public.a"]
    # a rename that comes before the definition does not apply to it
    made = find_tables("m/0005.sql", "CREATE TABLE a (id INT, x TEXT);")
    out = merge_tables(made, set(), find_renames("m/0002.sql", "ALTER TABLE a RENAME TO b;"))
    assert [t.name for t in out] == ["a"]
    assert isinstance(out[0], Table)


# ---- file counts ----------------------------------------------------------------------------------------

def test_source_files_and_tracked_files_are_counted_apart(tmp_path):
    inv = run(tmp_path, {
        "app/a.py": 'def f(client):\n    return client.query("SELECT a FROM events WHERE id = 1")\n',
        "app/b.py": "x = 1\n", "README.md": "# hi\n", "logo.png": "not really", "web/index.ts": "export {}\n",
    })
    s = inv["summary"]
    # two Python files and one TypeScript file are source; the README and the image are not
    assert (s["source_files"], s["files_scanned"], s["files_tracked"]) == (3, 3, 5)
    assert s["text_files_read"] == 4


# ---- project engine ------------------------------------------------------------------------------------

PLAIN = 'def find(db, uid):\n    return db.execute("SELECT id, name FROM users WHERE id = ?", (uid,))\n'


def plain_site(inv):
    return sites(inv, file="app/users.py")[0]


def test_no_evidence_means_no_engine_and_the_summary_says_why(tmp_path):
    inv = run(tmp_path, {"app/users.py": PLAIN})
    assert plain_site(inv)["engine"] == "" and plain_site(inv)["engine_basis"] == ""
    assert inv["summary"]["engine_default"]["engine"] == "" and "no database driver" in inv["summary"]["engine_default"]["reason"]
    assert not rank.eligible(plain_site(inv), "postgres")


def test_the_only_driver_is_the_inferred_project_engine(tmp_path):
    inv = run(tmp_path, {"app/users.py": PLAIN, "requirements.txt": "flask\npsycopg2-binary==2.9\n",
                         "tests/test_db.py": "import sqlite3\n"})
    s = plain_site(inv)
    assert (s["engine"], s["engine_basis"], s["engine_scope"]) == ("postgres", "inferred", "project")
    d = inv["summary"]["engine_default"]
    assert (d["engine"], d["basis"], d["sites"]) == ("postgres", "inferred", 1) and "requirements.txt" in d["reason"]
    assert inv["engine_evidence"]["postgres"]["driver"]["examples"] == ["requirements.txt"]
    assert inv["summary"]["by_engine_basis"] == {"inferred": 1}
    assert rank.eligible(s, "postgres")


def test_an_embedded_engine_next_to_a_server_engine_is_not_ambiguous(tmp_path):
    inv = run(tmp_path, {"app/users.py": PLAIN, "app/db.py": "import sqlite3\nimport psycopg2\n"})
    assert plain_site(inv)["engine"] == "postgres"
    assert "sqlite is embedded" in inv["summary"]["engine_default"]["reason"]


def test_an_embedded_engine_the_application_leans_on_is_a_store_of_its_own(tmp_path):
    lite = "".join(f'''
def put{n}(db):
    db.execute("INSERT OR REPLACE INTO cache_{n} (k, v) VALUES (?, ?)")
''' for n in range(4))
    inv = run(tmp_path, {"app/users.py": PLAIN, "app/cache.py": "import sqlite3\n" + lite, "app/cache2.py": "import sqlite3\n",
                         "app/db.py": 'import psycopg2\n\ndef f(db):\n    return db.execute("SELECT id FROM t WHERE data::jsonb IS NOT NULL")\n'})
    # no single project engine; the statement is read as the server engine, and says it was a choice
    s = plain_site(inv)
    assert (s["engine"], s["engine_basis"], s["engine_alternatives"]) == ("postgres", "project_choice", ["sqlite"])
    assert "several database drivers: postgres, sqlite" in inv["summary"]["engine_default"]["reason"]
    assert inv["summary"]["engine_default"]["engine"] == ""


GO_TWO = "module x\n\nrequire (\n\tgithub.com/lib/pq v1.10.9\n\tgithub.com/go-sql-driver/mysql v1.8.1\n)\n"


def test_several_server_drivers_are_a_marked_choice_never_a_silent_guess(tmp_path):
    inv = run(tmp_path, {"app/users.py": PLAIN, "go.mod": GO_TWO})
    s = plain_site(inv)
    assert (s["engine"], s["engine_basis"], s["engine_scope"], s["engine_alternatives"]) == ("postgres", "project_choice", "project", ["mysql"])
    d = inv["summary"]["engine_default"]
    assert d["engine"] == "" and "several database drivers: mysql, postgres" in d["reason"] and d["sites"] == 0
    c = d["choice"]
    assert (c["engine"], c["alternatives"], c["rule"], c["basis"], c["sites"], c["raw_sites"]) == ("postgres", ["mysql"], "tie", "project_choice", 1, 1)
    assert "--default-engine" in c["how_to_choose"] and "no setting" in c["reason"]
    assert inv["summary"]["by_engine_basis"] == {"project_choice": 1}


def test_a_sql_file_is_never_given_the_projects_choice(tmp_path):
    inv = run(tmp_path, {"app/users.py": PLAIN, "go.mod": GO_TWO, "scripts/upgrade.mysql.up.sql": "SELECT id FROM users WHERE id = 1;\n"})
    (script,) = sites(inv, kind="sql_file")
    assert script["engine"] == "" and "engine_alternatives" not in script       # written for one engine; which is not ours to pick
    assert plain_site(inv)["engine_basis"] == "project_choice"


def test_the_engine_the_projects_own_settings_favour_is_chosen(tmp_path):
    files = {"app/users.py": PLAIN, "go.mod": GO_TWO,
             "docker-compose.yml": "services:\n  db:\n    image: mysql:8\n",
             ".github/workflows/ci.yml": "jobs:\n  t:\n    services:\n      db:\n        image: mariadb:11\n",
             "db/open.go": 'package db\n\nfunc Open() { xorm.NewEngine("mysql", dsn) }\n'}
    inv = run(tmp_path, files)
    c = inv["summary"]["engine_default"]["choice"]
    assert (c["engine"], c["rule"], c["alternatives"]) == ("mysql", "evidence", ["postgres"])
    assert c["scores"]["mysql"] == {"orm": 1, "compose": 1, "ci": 1} and c["scores"]["postgres"] == {}
    assert plain_site(inv)["engine"] == "mysql"
    # a configured engine wins over the choice, and nothing is marked a choice
    inv = run(tmp_path, files, default_engine="postgres")
    assert (plain_site(inv)["engine"], plain_site(inv)["engine_basis"]) == ("postgres", "default")
    assert inv["summary"]["engine_default"]["choice"] == {}


def test_with_clickhouse_as_a_second_store_only_orm_statements_are_placed(tmp_path):
    inv = run(tmp_path, {
        "app/users.py": PLAIN.replace("users", "visits"), "requirements.txt": "psycopg2\nclickhouse-connect\nsqlalchemy\n",
        "app/models.py": "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\nclass Base(DeclarativeBase):\n    pass\n\n"
                         "class User(Base):\n    __tablename__ = 'users'\n    id: Mapped[int] = mapped_column(primary_key=True)\n",
        "app/repo.py": "from sqlalchemy import select\nfrom .models import User\n\ndef get(session, uid):\n"
                       "    return session.execute(select(User).where(User.id == uid)).scalar()\n"})
    assert plain_site(inv)["engine"] == ""        # a raw string may be for either store
    orm = [s for s in inv["call_sites"] if s.get("orm")]
    assert orm and all((s["engine"], s["engine_basis"]) == ("postgres", "inferred") and s["engine_scope"] in ("orm", "tables") for s in orm)
    assert inv["summary"]["engine_default"]["choice"]["rule"] == "only"


def test_an_indirect_go_dependency_is_not_a_driver(tmp_path):
    inv = run(tmp_path, {"app/users.py": PLAIN, "go.mod": "module x\n\nrequire (\n\tgithub.com/lib/pq v1.10.9\n\tgithub.com/go-sql-driver/mysql v1.8.1 // indirect\n)\n"})
    assert plain_site(inv)["engine"] == "postgres"


def test_the_schema_dialect_settles_several_drivers(tmp_path):
    ddl = "".join(f"CREATE TABLE t{n} (id BIGSERIAL PRIMARY KEY, data JSONB, at TIMESTAMPTZ DEFAULT now());\n" for n in range(6))
    inv = run(tmp_path, {"app/users.py": PLAIN, "migrations/0001_init.sql": ddl,
                         "Cargo.toml": '[dependencies]\nsqlx = { version = "0.8", features = ["postgres"] }\nmysql_async = "0.34"\n'})
    assert plain_site(inv)["engine"] == "postgres"
    assert "schema statements are written for postgres (6 of 6" in inv["summary"]["engine_default"]["reason"]


def test_a_configured_default_wins_and_is_labelled_default(tmp_path):
    inv = run(tmp_path, {"app/users.py": PLAIN, "requirements.txt": "psycopg2\n"}, default_engine="mysql")
    s = plain_site(inv)
    assert (s["engine"], s["engine_basis"]) == ("mysql", "default")
    assert inv["summary"]["engine_default"]["basis"] == "default" and inv["summary"]["engine_default"]["sites"] == 1
    with pytest.raises(ValueError):
        run(tmp_path, {}, default_engine="postgre")


def test_default_engine_from_codecop_toml_and_flag_and_summary_line(tmp_path):
    run(tmp_path, {"app/users.py": PLAIN, "codecop.toml": '[discover]\ndefault_engine = "postgres"\n'})
    out = tmp_path / "out"
    result = CliRunner().invoke(app, ["discover", str(tmp_path), "--out", str(out)])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "Project engine: postgres (default: set in codecop.toml or --default-engine). 1 sites with no engine of their own were given it" in flat
    result = CliRunner().invoke(app, ["discover", str(tmp_path), "--out", str(out), "--default-engine", "clickhouse", "--format", "json"])
    assert result.exit_code == 0 and '"engine_basis": "default"' in result.output and '"engine": "clickhouse"' in result.output
    assert CliRunner().invoke(app, ["discover", str(tmp_path), "--out", str(out), "--default-engine", "nosuch"]).exit_code == 2


def test_a_statement_with_its_own_evidence_keeps_it(tmp_path):
    inv = run(tmp_path, {"app/users.py": 'def f(db):\n    return db.execute("SELECT id FROM users WHERE id = $1 AND data::jsonb IS NOT NULL")\n'},
              default_engine="clickhouse")
    s = plain_site(inv)
    assert (s["engine"], s["engine_basis"]) == ("postgres", "sql") and "engine_scope" not in s


def test_a_file_whose_other_statements_agree_decides_before_the_project(tmp_path):
    body = '''def a(db):
    return db.execute("SELECT toStartOfHour(ts) AS h, count() FROM hits GROUP BY h")

def b(db):
    return db.execute("SELECT uniqExact(user_id) FROM hits PREWHERE day = today()")

def c(db):
    return db.execute("SELECT id, name FROM plain_rows WHERE id = 1")
'''
    inv = run(tmp_path, {"app/analytics.py": body, "app/users.py": PLAIN,
                         "requirements.txt": "psycopg2\nclickhouse-connect\n"})
    c = next(s for s in sites(inv, file="app/analytics.py") if s["tables"] == ["plain_rows"])
    assert (c["engine"], c["engine_basis"], c["engine_scope"]) == ("clickhouse", "inferred", "file")
    assert plain_site(inv)["engine"] == ""                    # two server engines: nothing project-wide
    d = inv["summary"]["engine_default"]
    assert d["engine"] == "" and d["sites_from_file"] == 1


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
