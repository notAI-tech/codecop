"""Close-out of the discovery survey work: origins that depend on a guess say so, limits reach the origin
walk from codecop.toml, an alternative is never dropped silently, and a site keeps one id across label fixes.

Fixtures are written for the tests."""

from pathlib import Path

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




def test_include_and_exclude_name_the_same_files_as_one_test_per_pattern():
    """The include and exclude lists are looked up by folder and by plain path; the answer is the per-pattern one."""
    import fnmatch
    import random

    from codecop.discover import _path_filter

    rnd = random.Random(7)
    bits = ["a", "b", "src", "x.py", "y.go", "a[1]", "A", "b.py", "*", "?.py", "[ab]", "*.go", ""]

    def path() -> str:
        return "/".join(rnd.choice(bits) for _ in range(rnd.randint(1, 4))) + rnd.choice(["", "", "/", "//"])

    for _ in range(300):
        patterns = [path() for _ in range(rnd.randint(1, 6))]
        include, exclude = _path_filter(patterns, exact=True), _path_filter(patterns)
        for f in [path().rstrip("/") or "a" for _ in range(30)] + patterns:
            assert include(f) == any(f == p or f.startswith(p.rstrip("/") + "/") or fnmatch.fnmatch(f, p) for p in patterns), (f, patterns)
            assert exclude(f) == any(f.startswith(p.rstrip("/") + "/") or fnmatch.fnmatch(f, p) for p in patterns), (f, patterns)
