"""loop_context is ordered by relevance, a retry wrapper is never the per-item loop, `loop_summary` is the
compact form, and what is stored per site is capped by a setting while the counts stay whole."""

from test_loops import by_line, ctx, line_of, run, site

GO = '''package store

import (
	"context"
	"database/sql"
	"net/http"
)

type Store struct{ db *sql.DB }

func (s *Store) ListRepos(ctx context.Context) ([]int64, error) {
	rows, err := s.db.QueryContext(ctx, "SELECT id FROM repos WHERE archived = false")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []int64
	for rows.Next() {
		var id int64
		rows.Scan(&id)
		out = append(out, id)
	}
	return out, nil
}

func (s *Store) loadOwner(ctx context.Context, repo int64) error {
	_, err := s.db.ExecContext(ctx, "SELECT name FROM owners WHERE repo_id = $1", repo)
	return err
}

// the retry wrapper every store call goes through
func (s *Store) withRetry(ctx context.Context, repo int64) error {
	var err error
	for i := 0; i < 3; i++ {
		err = s.loadOwner(ctx, repo)
		if err == nil {
			return nil
		}
	}
	return err
}

func (s *Store) Handle(w http.ResponseWriter, r *http.Request) {
	repos, _ := s.ListRepos(r.Context())
	for _, repo := range repos {
		s.withRetry(r.Context(), repo)
	}
}

func Routes(mux *http.ServeMux, s *Store) {
	mux.HandleFunc("GET /repos", s.Handle)
}
'''


def test_the_per_item_loop_a_query_drives_comes_before_the_retry_wrapper_nearer_to_the_query(tmp_path):
    inv = run(tmp_path, {"store/store.go": GO, "go.mod": "module example.com/x\n"})
    owner = site(inv, "FROM owners")
    retry = by_line(owner, line_of(GO, "for i := 0; i < 3; i++"))
    per_item = by_line(owner, line_of(GO, "for _, repo := range repos"))
    assert (retry["hop"], retry["kind"], retry["kind_basis"]) == (1, "retry-poll", "tries again when a pass fails")
    assert (per_item["hop"], per_item["kind"], per_item["source"]) == (2, "per-item", "query")
    # nearest is the retry loop; first is the loop that multiplies the query
    assert [c["line"] for c in ctx(owner)] == [per_item["line"], retry["line"]]
    summary = owner["loop_summary"]
    assert (summary["kind"], summary["hop"], summary["line"], summary["query_per_item"]) == ("per-item", 2, per_item["line"], True)
    assert summary["driver"]["site_ids"] == [site(inv, "FROM repos")["id"]] and summary["uses_loop_var"] is True
    assert summary["by_kind"] == {"per-item": 1, "retry-poll": 1} and summary["loops"] == owner["loop_count"] == 2
    loops = inv["summary"]["origins"]["loops"]
    assert loops["by_most_relevant_kind"] == {"per-item driven by a query": 1} and loops["by_nearest_kind"] == {"retry-poll": 1}


NEAR_AND_FAR = '''
def load_owner(conn, repo_id):
    return conn.execute("SELECT name FROM owners WHERE repo_id = %s", (repo_id,)).fetchone()


def owners_of(conn, repo_ids):
    return [load_owner(conn, r) for r in repo_ids]            # the loop that multiplies the query: one call up


def list_teams(conn):
    return conn.execute("SELECT id, repo_a, repo_b FROM teams").fetchall()


def report(conn):
    teams = list_teams(conn)
    for team in teams:                                       # a loop over a query's rows, two calls up
        owners_of(conn, [team.repo_a, team.repo_b])
'''


def test_the_nearest_per_item_loop_comes_before_a_query_driven_one_further_up(tmp_path):
    inv = run(tmp_path, {"app/report.py": NEAR_AND_FAR})
    owner = site(inv, "FROM owners")
    near = by_line(owner, line_of(NEAR_AND_FAR, "for r in repo_ids"))
    far = by_line(owner, line_of(NEAR_AND_FAR, "for team in teams"))
    assert (near["hop"], near["kind"]) == (1, "per-item") and (far["hop"], far["kind"], far["source"]) == (2, "per-item", "query")
    assert [c["line"] for c in ctx(owner)] == [near["line"], far["line"]]
    assert owner["loop_summary"]["line"] == near["line"] and owner["loop_summary"]["driven_by_query"] == 1


def test_what_is_stored_per_site_is_a_setting_and_the_counts_stay_whole(tmp_path):
    inv = run(tmp_path, {"store/store.go": GO, "go.mod": "module example.com/x\n"}, settings={"max_loops": 1})
    owner = site(inv, "FROM owners")
    assert [(c["kind"], c["hop"]) for c in ctx(owner)] == [("per-item", 2)]        # the one kept is the most relevant, not the nearest
    assert owner["loop_count"] == 2 and owner["loop_summary"]["by_kind"] == {"per-item": 1, "retry-poll": 1}
    origin = next(o for o in owner["origins"] if o["kind"] == "http")
    assert [c["kind"] for c in origin["loop_context"]] == ["per-item"] and origin["loop_count"] == 2


PY = '''
def load_flag(conn, name):
    return conn.execute("SELECT value FROM flags WHERE name = %s", (name,)).fetchone()


def load_flag_safely(conn, name):
    for attempt_no in range(3):
        try:
            return load_flag(conn, name)
        except Exception:
            continue
    return None


def load_twice(conn):
    for n in range(2):
        conn.execute("SELECT id FROM counters WHERE n = %s", (n,))
'''
TS = '''
import { pool } from "./db";

async function loadFlag(name: string) {
  return pool.query("SELECT value FROM flags WHERE name = $1", [name]);
}

export async function loadFlagSafely(name: string) {
  for (let i = 0; i < 3; i++) {
    try {
      return await loadFlag(name);
    } catch (e) {
      continue;
    }
  }
}
'''
JAVA = '''
package app;

import org.springframework.jdbc.core.JdbcTemplate;

public class Flags {
    private final JdbcTemplate jdbc;

    public Flags(JdbcTemplate jdbc) { this.jdbc = jdbc; }

    public String load(String name) {
        return jdbc.queryForObject("SELECT value FROM flags WHERE name = ?", String.class, name);
    }

    public String loadSafely(String name) {
        for (int i = 0; i < 3; i++) {
            try {
                return load(name);
            } catch (RuntimeException e) {
                continue;
            }
        }
        return null;
    }
}
'''
RUST = '''
use sqlx::PgPool;

pub async fn load_flag(pool: &PgPool, name: &str) -> Result<(), sqlx::Error> {
    sqlx::query("SELECT value FROM flags WHERE name = $1").bind(name).fetch_one(pool).await?;
    Ok(())
}

pub async fn load_flag_safely(pool: &PgPool, name: &str) -> Result<(), sqlx::Error> {
    for _ in 0..3 {
        match load_flag(pool, name).await {
            Ok(v) => return Ok(v),
            Err(_e) => { continue; }
        }
    }
    Ok(())
}
'''


def test_a_counted_loop_that_tries_again_on_failure_is_a_retry_in_every_language(tmp_path):
    for name, files, needle in (
        ("py", {"app/flags.py": PY}, "for attempt_no in range(3)"),
        ("ts", {"src/db.ts": 'import { Pool } from "pg";\nexport const pool = new Pool();\n', "src/flags.ts": TS}, "for (let i = 0; i < 3; i++)"),
        ("java", {"src/main/java/app/Flags.java": JAVA}, "for (int i = 0; i < 3; i++)"),
        ("rust", {"src/flags.rs": RUST, "Cargo.toml": '[package]\nname = "x"\n[dependencies]\nsqlx = { version = "0.7", features = ["postgres"] }\n'}, "for _ in 0..3"),
    ):
        inv = run(tmp_path / name, files)
        flag = site(inv, "FROM flags")
        text = next(iter(v for k, v in files.items() if "flags" in k.lower()))
        loop = by_line(flag, line_of(text, needle))
        assert loop["kind"] == "retry-poll", (name, loop)
        assert flag["loop_summary"]["kind"] == "retry-poll" and flag["loop_summary"]["query_per_item"] is False, name


def test_a_lazy_load_in_a_method_the_framework_calls_per_row_shows_the_frameworks_loop_as_a_guess(tmp_path):
    from test_discover_orm_python import django
    inv = django(tmp_path, "from .models import Review\n\n\ndef latest():\n    return Review.objects.filter(stars=5)\n", {
        "shop/serializers.py": "from rest_framework import serializers\nfrom .models import Review\n\n\n"
                               "class ReviewSerializer(serializers.ModelSerializer):\n    class Meta:\n        model = Review\n\n"
                               "    def get_product_title(self, obj):\n        return obj.product.title\n"})
    (lazy,) = [c for c in inv["call_sites"] if (c.get("orm") or {}).get("operation") == "lazy_load"]
    assert lazy["file"] == "shop/serializers.py" and lazy["in_loop"] is False          # no loop in the source
    (loop,) = lazy["loop_context"]
    assert (loop["kind"], loop["form"], loop["source"], loop["verified"], loop["hop"]) == ("per-item", "framework", "framework", False, 0)
    assert lazy["loop_summary"]["query_per_item"] is True and lazy["loop_summary"]["verified"] is False
    assert lazy["loop_summary"]["by_kind"] == {"per-item": 1}


def test_a_plain_fixed_count_is_still_fixed(tmp_path):
    inv = run(tmp_path, {"app/flags.py": PY})
    counters = site(inv, "FROM counters")
    assert [(c["kind"], c.get("count")) for c in ctx(counters)] == [("fixed", 2)]
    assert counters["loop_summary"]["by_kind"] == {"fixed": 1} and counters["loop_summary"]["query_per_item"] is False
