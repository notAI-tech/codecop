"""Close-out of the discovery survey work: origins that depend on a guess say so, limits reach the origin
walk from codecop.toml, an alternative is never dropped silently, and a site keeps one id across label fixes.

Fixtures are written for the tests."""

from pathlib import Path

from codecop import rank
from codecop.discover import discover

BT = "`"
GO_MOD = "module example.com/svc\n\ngo 1.22\n"


def run(tmp_path: Path, files: dict[str, str], **kw) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body.replace("~", BT) if name.endswith(".go") else body)
    return discover(tmp_path, **kw)


def site(inv: dict, text: str) -> dict:
    return next(s for s in inv["call_sites"] if text in (s["sql"] or ""))


API = '''package api

import (
	"net/http"
	"example.com/svc/store"
)

type API struct{ db store.Store }

func Routes(mux *http.ServeMux, a *API) {
	mux.HandleFunc("GET /users", a.listUsers)
}

func (a *API) listUsers(w http.ResponseWriter, r *http.Request) {
	a.db.ListUsers(r.Context())
}
'''
STORE = '''package store

import "context"

type Store interface {
	ListUsers(ctx context.Context) error
}
'''
SQL_IMPL = '''package pg

import (
	"context"
	"database/sql"
)

type Querier struct{ db *sql.DB }

func (q *Querier) ListUsers(ctx context.Context) error {
	_, err := q.db.QueryContext(ctx, "SELECT id FROM users_plain WHERE active = $1")
	return err
}
'''
AUTHZ_IMPL = '''package authz

import (
	"context"
	"database/sql"
	"example.com/svc/store"
)

type Checked struct {
	inner store.Store
	db    *sql.DB
}

func (c *Checked) ListUsers(ctx context.Context) error {
	_, err := c.db.QueryContext(ctx, "SELECT id FROM users_checked WHERE allowed = $1")
	return err
}
'''


def test_one_implementation_is_an_ordinary_edge(tmp_path):
    inv = run(tmp_path, {"go.mod": GO_MOD, "api/api.go": API, "store/store.go": STORE, "pg/pg.go": SQL_IMPL})
    s = site(inv, "users_plain")
    assert [o["name"] for o in s["origins"]] == ["GET /users"]
    assert "verified" not in s["origins"][0] and "via" not in s["origins"][0]
    assert s["origin_count_certain"] == 1
    assert inv["summary"]["origins"]["sites_with_guessed_origin_only"] == 0


def test_several_implementations_are_followed_and_marked_as_a_guess(tmp_path):
    inv = run(tmp_path, {"go.mod": GO_MOD, "api/api.go": API, "store/store.go": STORE, "pg/pg.go": SQL_IMPL,
                         "authz/authz.go": AUTHZ_IMPL})
    for table in ("users_plain", "users_checked"):
        s = site(inv, table)
        origin = s["origins"][0]
        assert origin["name"] == "GET /users" and origin["verified"] is False
        assert origin["via"]["kind"] == "interface" and origin["via"]["implementations"] == 2
        assert origin["via"]["method"].endswith(".ListUsers") and origin["via"]["hop"] == 1
        assert s["origin_count"] == 1 and s["origin_count_certain"] == 0
        assert rank.on_request_path(s)                       # ranking still uses it
    assert inv["summary"]["origins"]["sites_with_guessed_origin_only"] == 2


def test_a_certain_path_is_preferred_to_a_guessed_one(tmp_path):
    direct = API + '''
func Direct(mux *http.ServeMux, q *pg.Querier) {
	mux.HandleFunc("GET /direct", func(w http.ResponseWriter, r *http.Request) { q.ListUsers(r.Context()) })
}
'''
    direct = direct.replace('"example.com/svc/store"', '"example.com/svc/store"\n\t"example.com/svc/pg"')
    inv = run(tmp_path, {"go.mod": GO_MOD, "api/api.go": direct, "store/store.go": STORE, "pg/pg.go": SQL_IMPL,
                         "authz/authz.go": AUTHZ_IMPL})
    s = site(inv, "users_plain")
    by_name = {o["name"]: o for o in s["origins"]}
    assert "verified" not in by_name["GET /direct"] and by_name["GET /users"]["verified"] is False
    assert s["origins"][0]["name"] == "GET /direct"          # the certain origin is listed first
    assert s["origin_count"] == 2 and s["origin_count_certain"] == 1


def test_a_method_with_another_signature_is_not_an_implementation(tmp_path):
    other = '''package audit

import (
	"context"
	"database/sql"
)

type Log struct{ db *sql.DB }

// same name, same number of parameters, another type: not store.Store.ListUsers
func (l *Log) ListUsers(tenant string) error {
	_, err := l.db.Query("SELECT id FROM users_audit WHERE tenant = $1")
	return err
}
'''
    inv = run(tmp_path, {"go.mod": GO_MOD, "api/api.go": API, "store/store.go": STORE, "pg/pg.go": SQL_IMPL,
                         "audit/audit.go": other})
    assert site(inv, "users_audit")["origins"] == []
    assert "verified" not in site(inv, "users_plain")["origins"][0]       # still the only implementation


def test_origin_limits_reach_the_walk_from_settings(tmp_path):
    files = {"go.mod": GO_MOD, "store/store.go": STORE, "pg/pg.go": SQL_IMPL,
             "api/api.go": API.replace('mux.HandleFunc("GET /users", a.listUsers)',
                                       'mux.HandleFunc("GET /users", a.listUsers)\n\tmux.HandleFunc("GET /people", a.listUsers)')}
    assert len(site(run(tmp_path, files), "users_plain")["origins"]) == 2
    assert len(site(run(tmp_path, files, settings={"origins": {"max_origins": 1}}), "users_plain")["origins"]) == 1
    assert site(run(tmp_path, files, settings={"origins": {"max_depth": 0}}), "users_plain")["origins"] == []
    # the same keys directly under [discover] work too
    assert len(site(run(tmp_path, files, settings={"max_origins": 1}), "users_plain")["origins"]) == 1


def test_java_and_rust_name_the_alternative_they_do_not_follow(tmp_path):
    java = '''import java.sql.Connection;

public class C {
    Connection conn;
    public void f(boolean order) throws Exception {
        String q = "SELECT a FROM t WHERE x = 1";
        if (order) {
            q += " ORDER BY a";
        } else {
            q += " ORDER BY b DESC";
        }
        conn.prepareStatement(q);
    }
}
'''
    rust = '''use sqlx::PgPool;

pub async fn f(pool: &PgPool, order: bool) {
    let mut q = String::from("SELECT a FROM t WHERE x = 1");
    if order {
        q.push_str(" ORDER BY a");
    } else {
        q.push_str(" ORDER BY b DESC");
    }
    sqlx::query(&q).fetch_all(pool).await.unwrap();
}
'''
    inv = run(tmp_path, {"src/main/java/C.java": java, "src/b.rs": rust})
    for lang in ("java", "rust"):
        # one statement per arm, as Go and Python do, instead of an «or: ...» run-time part
        arms = [c for c in inv["call_sites"] if c["language"] == lang]
        assert sorted(s["sql"] for s in arms) == ["SELECT a FROM t WHERE x = 1 ORDER BY a",
                                                  "SELECT a FROM t WHERE x = 1 ORDER BY b DESC"]
        assert len({s["id"] for s in arms}) == 2 and len({s["line"] for s in arms}) == 1
        for s in arms:
            assert s["parse_ok"] and s["resolution"] == "template" and s["tables"] == ["t"]


def test_a_call_that_only_forwards_to_the_parent_is_not_a_site(tmp_path):
    py = '''from airflow.models import BaseOperator


class MyOperator(BaseOperator):
    def execute(self, context):
        self.log.info("running")
        return super().execute(context)

    def run(self, cursor, sql):
        return cursor.execute(sql)
'''
    inv = run(tmp_path, {"ops/my_operator.py": py})
    assert [(s["line"], s["sink"]) for s in inv["call_sites"]] == [(10, "cursor.execute")]


def test_stable_id_survives_an_engine_label_correction(tmp_path):
    body = 'def f(db):\n    return db.execute("SELECT id, name FROM people WHERE id = 7")\n'
    plain = site(run(tmp_path, {"app/q.py": body}), "FROM people")
    # the same statement in a file that now imports a driver: the label changes, and with it the dialect
    # the SQL fingerprint is written in
    labelled = site(run(tmp_path, {"app/q.py": "import sqlite3\n" + body}), "FROM people")
    assert (plain["engine"], labelled["engine"]) == ("", "sqlite")
    assert plain["stable_id"] == labelled["stable_id"]
    # another statement, or the same one in another function, is another site
    other = site(run(tmp_path, {"app/q.py": body.replace("id = 7", "name = 'x'")}), "FROM people")
    moved = site(run(tmp_path, {"app/q.py": body.replace("def f(", "def g(")}), "FROM people")
    assert len({plain["stable_id"], other["stable_id"], moved["stable_id"]}) == 3
    # literals and layout do not matter, as for `id`
    spaced = site(run(tmp_path, {"app/q.py": body.replace("id = 7", "id   =  99")}), "FROM people")
    assert spaced["stable_id"] == plain["stable_id"]


def test_an_aliased_type_does_not_hide_an_implementation(tmp_path):
    # the interface names the result by an alias of the implementation's type: still the same method
    api = API.replace("type API struct{ db store.Store }", "type API struct{ db Reader }\n\ntype Rows = store.UserRows\n\n"
                      "type Reader interface {\n\tListUsers(ctx context.Context) (Rows, error)\n}")
    api = api.replace('"net/http"', '"context"\n\t"net/http"')
    impl = SQL_IMPL.replace("func (q *Querier) ListUsers(ctx context.Context) error {",
                            "func (q *Querier) ListUsers(ctx context.Context) (store.UserRows, error) {").replace(
        "return err", "return nil, err").replace('"database/sql"', '"database/sql"\n\t"example.com/svc/store"')
    inv = run(tmp_path, {"go.mod": GO_MOD, "api/api.go": api, "store/store.go": "package store\n\ntype UserRows []int\n", "pg/pg.go": impl})
    assert [o["name"] for o in site(inv, "users_plain")["origins"]] == ["GET /users"]
