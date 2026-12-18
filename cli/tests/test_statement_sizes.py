"""A new read in a change: its statement read whole from a builder, or given as the app sends it; its three sizes run by
CodeCop itself; the expected values sent with `prove push`; a request value pasted into SQL. Names are invented."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codecop import proofs
from codecop.discover import discover
from codecop.proofs import expect as EX, items as IT, pasted, push, rules, sizes as SZ
from codecop.proofs import run as RUN

from test_limits import SCHEMA, repo

SQL_RS = '''use std::sync::LazyLock;

pub(crate) struct Sql {
    pub text: String,
    binds: Vec<String>,
}

impl Sql {
    pub fn new(text: impl Into<String>) -> Self {
        Self { text: text.into(), binds: Vec::new() }
    }
    pub fn push(&mut self, text: &str) -> &mut Self {
        self.text.push_str(text);
        self
    }
    pub fn push_bound(&mut self, text: &str, values: Vec<String>) -> &mut Self {
        self.text.push_str(text);
        self.binds.extend(values);
        self
    }
    pub fn append(&mut self, other: Sql) -> &mut Self {
        self.text.push_str(&other.text);
        self
    }
    pub fn run(&self, client: &Client) -> Rows {
        client.query(&self.text)
    }
}

impl Default for Sql {
    fn default() -> Self { Self::new("") }
}

pub(crate) const VISIT_SQL: &str = "ifNull(details.visit_id::Nullable(String), '')";
pub(crate) static KIND_SQL: LazyLock<String> = LazyLock::new(|| format!("if({VISIT_SQL} = '', 'none', 'visit')"));

pub(crate) struct Window { pub shop: String, pub ranges: Vec<(String, String)> }

impl Window {
    pub(crate) fn rows(&self, column: &str) -> Sql {
        let mut sql = Sql::default();
        sql.push_bound("shop_id = ?", vec![self.shop.clone()]);
        sql.push(" AND (");
        for (index, range) in self.ranges.iter().enumerate() {
            if index > 0 {
                sql.push(" OR ");
            }
            sql.push_bound(&format!("({column} >= ? AND {column} <= ?)"), vec![range.0.clone(), range.1.clone()]);
        }
        sql.push(")");
        sql
    }
}

pub(crate) fn window_rows(w: &Window) -> Sql {
    w.rows("events.happened_at")
}
'''
FILTERS_RS = '''use super::sql::{Sql, VISIT_SQL};

pub(crate) struct Filters { pub people: Vec<String>, pub kinds: Vec<String> }

impl Filters {
    pub(crate) fn predicate(&self) -> Sql {
        let mut sql = Sql::default();
        let list = |sql: &mut Sql, expression: &str, values: &[String]| {
            if !values.is_empty() {
                sql.push_bound(&format!(" AND {expression} IN ?"), values.to_vec());
            }
        };
        list(&mut sql, "person", &self.people);
        list(&mut sql, VISIT_SQL, &self.kinds);
        sql
    }
}
'''
VISITS_RS = '''use super::{filters::Filters, sql::{window_rows, Sql, Window, KIND_SQL, VISIT_SQL}};

const TOP: usize = 5;

fn visits_sql(w: &Window, f: &Filters, depth: u64) -> Sql {
    let mut rows = Sql::new(format!("SELECT {VISIT_SQL} AS vid, events.happened_at AS at, {} AS k FROM events WHERE ", *KIND_SQL));
    rows.append(window_rows(w));
    rows.append(f.predicate());
    let mut sql = Sql::default();
    sql.push_bound(&format!("SELECT count() AS total, groupArray({TOP})(vid) AS page FROM (SELECT vid, max(at) AS last FROM ("), vec![depth.to_string()]);
    sql.append(rows);
    sql.push(") GROUP BY vid");
    if depth > 10 {
        sql.push(" HAVING count() > 1");
    }
    sql.push(")");
    sql
}

pub async fn list(client: &Client, w: &Window, f: &Filters) -> Rows {
    visits_sql(w, f, 50).run(client)
}
'''
FILES = {"src/lib.rs": "mod sql;\nmod filters;\nmod visits;\n", "src/sql.rs": SQL_RS, "src/filters.rs": FILTERS_RS, "src/visits.rs": VISITS_RS}


# ---- 1. a statement built from pieces is read whole ---------------------------------------------------------------------

def test_a_builder_function_is_read_as_one_statement(tmp_path):
    for p, t in FILES.items():
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text(t)
    inv = discover(tmp_path, include=list(FILES))
    got = [s for s in inv["call_sites"] if s["file"] == "src/visits.rs"]
    (s,) = got          # the inner `rows` builder is a piece of this statement, not a statement of its own
    assert s["symbol"] == "visits_sql" and s["parse_ok"] and s["statement"] == "select"
    sql = s["sql"]
    # constants and a lazy static, a format! with a named constant, a helper returning a builder, a method on a typed
    # parameter, a loop's first round (no " OR "), and `?` kept as bound parameters
    assert "groupArray(5)(vid)" in sql and "if(ifNull(details.visit_id::Nullable(String), '') = '', 'none', 'visit') AS k" in sql
    assert "WHERE shop_id = ? AND ((events.happened_at >= ? AND events.happened_at <= ?))" in sql
    assert " OR " not in sql and "«" not in sql
    # the optional pieces an `if` adds (a filter's IN lists, HAVING) are left out and counted: bound to made-up values
    # they would match nothing and hide what the statement reads
    assert "HAVING" not in sql and " IN ?" not in sql and s["built"]["optional_left_out"] == 3


# ---- 1b. the statement as sent, when CodeCop could not read it whole -----------------------------------------------------

PARTIAL = ("def album_photos(db, album_id, cond):\n"
           "    return db.fetch(f'SELECT p.id, p.path FROM album_photo ap JOIN photo p ON p.id = ap.photo_id WHERE {cond} "
           "ORDER BY p.taken_at', album_id)\n")


def test_a_read_not_read_whole_asks_for_the_statement_and_uses_it(tmp_path):
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"}, {"app/repo.py": PARTIAL})
    doc = proofs.what_to_prove(root)
    (q,) = [it for it in doc["items"] if it["kind"] == "query"]
    assert q["detail"]["gap"] == "it could not follow `cond`"
    assert not q.get("not_checked") and not q["optional"]          # a normal row: never exempt for being hard to read
    spec = q["detail"]["limit"]
    assert rules.answer_call(q["id"], "query", None, spec) == rules.sent_call(q["id"])
    words = rules.spec_words(spec)
    assert "Give it as the app sends it" in words and "unit test or a debug print" in words and "Token" not in words
    assert "how many rows does it read" in doc["expected"]["missing"][0]["line"]
    with pytest.raises(RUN.ProveError, match="does not look like the statement"):
        proofs.prove(root, q["id"], answer={"sql": "SELECT id, team_id FROM member WHERE email = $1"})
    with pytest.raises(RUN.ProveError, match="cannot read what you gave as one SQL statement"):
        proofs.prove(root, q["id"], answer={"sql": "SELECT p.id FROM album_photo WHERE ((("})
    with pytest.raises(RUN.ProveError, match="goes alone"):
        proofs.prove(root, q["id"], answer={"sql": "SELECT 1", "sizes": []})
    sent = ("SELECT p.id, p.path FROM album_photo ap JOIN photo p ON p.id = ap.photo_id WHERE ap.album_id = $1 "
            "ORDER BY p.taken_at")
    got = proofs.prove(root, q["id"], answer={"sql": sent, "how": "printed by a unit test"})
    assert got["answer"].startswith("Statement recorded as the app sends it. CodeCop reads it now: it grows with album_photo rows per album_id")
    after = got["item"]
    assert after["id"] == q["id"] and after["detail"]["sent"] and not after["detail"].get("gap")
    assert after["detail"]["limit"]["grows"] == "album_photo rows per album_id"
    (rec,) = [r for r in got["recorded"]]
    assert rec["state"] == rules.SENT_STATE and rec["evidence"]["sent"]["sql"] == sent and rec["basis"] == "claimed"


def test_a_known_query_is_never_exempt_even_when_its_statement_cannot_be_had(tmp_path):
    # the owner: "if we know it's a query, we should make the agent test its performance and record. Why mark optional?"
    from codecop.proofs import ci
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"}, {"app/repo.py": PARTIAL})
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    assert q["detail"]["limit"]["grows"] == "rows in album_photo"       # named from the known part, the hole read as no condition
    with pytest.raises(RUN.ProveError, match="say why"):
        proofs.prove(root, q["id"], answer={"sql": ""})
    got = proofs.prove(root, q["id"], answer={"sql": "", "why": "a library builds it at run time; nothing here prints it"})
    assert "still asks for its sizes" in got["answer"]
    it = got["item"]
    assert not it["optional"] and not it.get("not_checked") and it["words"] == "No proof yet"
    # the agent measures and names what grows: CodeCop computes the limit from its numbers (Claimed)
    pts = [{"size": n, "rows": {"album_photo": n}, "data": "generated", "runs": 5, "p50_ms": ms, "p95_ms": ms, "rows_returned": 10,
            "plan": "seq scan"} for n, ms in ((10_000, 10), (100_000, 100), (1_000_000, 1000))]
    done = proofs.prove(root, q["id"], answer={"grows": "photos per album", "statement": "prepared", "command": "psql", "sizes": pts},
                        found="nothing", because="measured")
    fig = next(p for p in done["item"]["proof"] if p["state"] == rules.FIGURES_STATE)
    assert fig["status"] == "claimed" and "holds up to about 1,000,000 photos per album" in done["answer"]
    # a skip of a new query's sizes reads Not measured and the pull-request comment names it
    root2 = repo(tmp_path / "b", {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"}, {"app/repo.py": PARTIAL})
    (q2,) = [it for it in proofs.what_to_prove(root2)["items"] if it["kind"] == "query"]
    sk = proofs.prove(root2, q2["id"], state=rules.FIGURES_STATE, skip="no database reachable from here")
    assert sk["item"]["words"] == rules.NOT_MEASURED and rules.result_of(sk["item"]) == "Not measured: no database reachable from here"
    summary = ci.limits_of(proofs.what_to_prove(root2)["items"], None)
    (nm,) = summary["not_measured"]
    assert nm["name"] == "album_photos" and "no database reachable" in nm["why"]
    lines = "\n".join(ci.section({"items": [1], "strip": {}, **summary}))
    assert "1 not measured" in lines or "not measured" in lines.lower()


def test_conditions_built_before_the_query_are_read_with_every_filter_on():
    sql = ("SELECT id FROM job WHERE job.status IN (?) AND («`job`.owner_id = ?») AND («`job`.repo_id = ?») «or: job.x = 1»")
    filled, kept, neutral = IT.fill_holes(sql, "postgres")
    assert (kept, neutral) == (2, 0) and "(`job`.owner_id = ?)" in filled and "job.x" not in filled
    filled, kept, neutral = IT.fill_holes("SELECT id FROM job WHERE «filters.predicate()» AND job.a = ?", "postgres")
    assert (kept, neutral) == (0, 1) and "1 = 1" in filled


def test_the_statement_as_sent_has_one_shape():
    assert rules.sent_of({"sizes": []}) is None
    assert rules.sent_of({"sql": " SELECT 1 ", "how": "a debug print"}) == {"sql": "SELECT 1", "how": "a debug print"}
    with pytest.raises(ValueError, match="goes alone"):
        rules.sent_of({"sql": "SELECT 1", "found": "nothing"})
    assert RUN.plausible("SELECT a FROM orders o WHERE o.shop = $1", "SELECT a FROM orders o WHERE «x»")[0]
    assert not RUN.plausible("SELECT 1 FROM members", "SELECT total, placed_at FROM orders o JOIN shops s ON s.id = o.shop_id WHERE «x»")[0]


# ---- 2. CodeCop runs the sizes itself ------------------------------------------------------------------------------------

def test_sizes_are_scaled_to_the_sandbox_and_said_so():
    got, note = SZ.plan_sizes({"sizes": [1_500_000, 15_000_000, 150_000_000]}, 4_000_000)
    assert got == [30_000, 300_000, 3_000_000] and "estimated beyond what was run" in note
    assert SZ.plan_sizes({"sizes": [1000, 10_000, 100_000]}, 4_000_000) == ([1000, 10_000, 100_000], "")


def test_the_generated_rows_match_what_the_statement_reads():
    sql = ("SELECT count() FROM (SELECT ifNull(details.visit_id::Nullable(String), '') AS vid FROM events FINAL WHERE shop_id = {p1:String} "
           "AND kind = 'page' AND notEmpty(ifNull(details.visit_id::Nullable(String), '')) AND details.cost.cents::Nullable(UInt64) > 0 "
           "AND details.flagged::Nullable(Bool)) GROUP BY vid")
    assert SZ._eq_columns(sql, "clickhouse", {"p1": "shop_1"}) == {"shop_id": "shop_1", "kind": "page"}
    assert SZ.json_paths(sql, ["details", "shop_id"]) == {"details": {"visit_id": "string", "cost.cents": "number", "flagged": "bool"}}
    group = SZ._group_paths(sql, "clickhouse")
    assert group and "visit_id" in group[0]
    expr = SZ.json_expr({"visit_id": "string", "cost.cents": "number"}, {"visit_id"}, 50, 1)
    assert "'{'" in expr and '"cost":' in expr and "intDiv(number, 20) % 50" in expr
    assert SZ._inline_params("SELECT groupArraySorted({p1:String})((a, b)) FROM t", {"p1": "p1_1"}) == "SELECT groupArraySorted(100)((a, b)) FROM t"


def test_codecops_own_run_reads_shown_with_its_limit_and_problem_found_below_the_expected_value(tmp_path, monkeypatch):
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"},
                {"app/repo.py": "def album_photos(db, album_id):\n    return db.fetch('SELECT p.id FROM album_photo ap JOIN photo p "
                                "ON p.id = ap.photo_id WHERE ap.album_id = $1 ORDER BY p.taken_at', album_id)\n"})
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    pts = [{"size": n, "rows": {"album_photo": n}, "data": "generated", "runs": 5, "p50_ms": ms, "p95_ms": ms, "rows_returned": n,
            "plan": "index"} for n, ms in ((10_000, 12), (100_000, 130), (1_000_000, 1300))]

    def fake_run(root_, it, found, st, config, log=None):
        spec = {**it["detail"]["limit"], "expected": {"n": 1_000_000, "words": "album_photo rows per album: up to 1,000,000 (user)"}}
        fig = rules.figures_of({"grows": "as named", "statement": "prepared", "command": "CodeCop's sandbox", "sizes": pts}, spec, strict=False)
        lim = rules.limit_of(fig, spec)
        return {"figures": fig, "limit": lim, "run": {"engine": "postgres", "notes": ["about 20 rows per value of what it groups by"]}}
    monkeypatch.setattr(SZ, "run", fake_run)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    (rec,) = got["recorded"]
    assert rec["basis"] == "shown" and rec["by"] == "codecop" and rec["outcome"] == "does_not_hold"
    assert got["item"]["words"] == "Problem found"
    assert rec["result"].startswith("CodeCop ran 3 sizes in its sandbox: `album_photos`: holds up to about 770,000 album_photo rows per album_id")
    assert rec["evidence"]["limit"]["verdict"] == "problem"
    line = rules.limit_line(got["item"])
    assert line.startswith("CodeCop ran it: `album_photos`: holds up to about 770,000") and "about 20 rows per value" in line


def test_codecop_says_why_it_could_not_run_the_sizes_and_the_ask_stays(tmp_path, monkeypatch):
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"},
                {"app/repo.py": "def album_photos(db, album_id):\n    return db.fetch('SELECT p.id FROM album_photo ap JOIN photo p "
                                "ON p.id = ap.photo_id WHERE ap.album_id = $1 ORDER BY p.taken_at', album_id)\n"})
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]

    def cannot(*a, **k):
        raise SZ.Cannot("No container runtime is running. Install and start Docker or Podman")
    monkeypatch.setattr(SZ, "run", cannot)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    (c,) = got["cannot"]
    assert c["why"].startswith("CodeCop could not run the sizes itself: No container runtime") and not got["recorded"]
    assert got["item"]["words"] == "No proof yet" and not got["item"]["optional"]


def test_the_container_runtime_is_found_outside_a_short_path(tmp_path, monkeypatch):
    from codecop.engines import base
    tool = tmp_path / "bin" / "podman"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(base, "RUNTIME_DIRS", (str(tool.parent),))
    assert base.runtime_on_path("podman") and str(tool.parent) in base.os.environ["PATH"]
    assert not base.runtime_on_path("docker")


# ---- 3. expected values travel with the proof -----------------------------------------------------------------------------

def test_prove_push_carries_the_expected_values_recorded_here(tmp_path):
    from codecop import mcpserver
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"},
                {"app/repo.py": "def album_photos(db, album_id):\n    return db.fetch('SELECT p.id FROM album_photo ap JOIN photo p "
                                "ON p.id = ap.photo_id WHERE ap.album_id = $1 ORDER BY p.taken_at', album_id)\n"})
    srv = mcpserver.Server(None, None, root=root, extended=True)
    srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "note", "arguments": {
        "kind": "expect", "item": "album_photos", "item_kind": "query", "path": "app/repo.py#album_photos",
        "expected": ["album_photo rows per album: up to 100,000"], "source": "user"}}})
    doc = proofs.what_to_prove(root)
    notes = push.expected_notes(root, doc)
    assert len(notes) == 1 and notes[0]["value"]["expected"]["item"] == "album_photos"
    (line,) = notes[0]["value"]["expected"]["lines"]
    assert line["source"] == "user"          # said by the user, relayed: stays labelled so until a person confirms it
    body, _ = push.payload(doc, [], repo="acme/shop", branch="b", pr_number=None, expected=notes)
    assert body["expected_notes"] == notes
    assert "expected_notes" not in push.payload(doc, [], repo="acme/shop", branch="b", pr_number=None)[0]


# ---- 4. what_to_prove names the missing expected values itself ------------------------------------------------------------

def test_new_outbound_calls_consumers_and_caches_are_major_items(tmp_path):
    root = repo(tmp_path, {"app/a.py": "X = 1\n"}, {
        "app/a.py": "import httpx\n\ndef rates():\n    client = httpx.AsyncClient(timeout=5)\n    return client\n",
        "app/b.py": "async def listen(nc):\n    await nc.queue_subscribe('orders.created', 'workers', cb=handle)\n",
        "app/c.ts": "export function warm() {\n  setInterval(() => refreshPrices(), 60000);\n}\n"})
    ch = {"files": [{"path": p, "status": "added"} for p in ("app/a.py", "app/b.py", "app/c.ts")]}
    kinds = sorted(x["kind"] for x in EX.major_items(root, ch))
    assert kinds == ["cache", "outbound", "queue"]
    miss = EX.missing(root, ch, [])
    assert any("No expected value for the new outbound call" in m["line"] and "how long may one take" in m["line"] for m in miss)
    assert any("cache or background refresh" in m["line"] for m in miss)


# ---- 5. a request value pasted into SQL ----------------------------------------------------------------------------------

def _pasted(tmp_path, files: dict) -> list[dict]:
    root = repo(tmp_path, {"README": "x\n"}, files)
    ch = {"files": [{"path": p, "status": "added"} for p in files]}
    return pasted.find(root, ch, IT.sha, IT.item_id)


def test_a_request_value_pasted_into_sql_is_one_check_row(tmp_path):
    rows = _pasted(tmp_path, {
        "src/orders.rs": ("async fn search(Query(params): Query<Search>, db: Db) -> Rows {\n"
                          "    let sql = format!(\"SELECT id FROM orders WHERE customer = '{}'\", params.customer);\n"
                          "    db.query(&sql).await\n}\n"),
        "app/views.py": ("@app.get('/orders')\ndef orders(request):\n    name = request.args.get('name')\n"
                         "    return db.execute(f\"SELECT id FROM orders WHERE name = '{name}'\")\n"),
        "web/orders.ts": ("router.get('/orders', async (req, res) => {\n"
                          "  const rows = await db.query(`SELECT id FROM orders WHERE status = '${req.query.status}'`);\n});\n")})
    assert sorted((r["file"], r["what"]) for r in rows) == [
        ("app/views.py", "value pasted into SQL: bind it (`name`)"),
        ("src/orders.rs", "value pasted into SQL: bind it (`params.customer`)"),
        ("web/orders.ts", "value pasted into SQL: bind it (`req.query.status`)")]
    assert all(r["kind"] == "query" and r["must_show"] == [pasted.STATE] for r in rows)


def test_constants_numbers_bound_values_and_names_are_never_flagged(tmp_path):
    rows = _pasted(tmp_path, {
        "src/a.rs": ("const TABLE: &str = \"orders\";\nfn q(limit: usize) -> String {\n"
                     "    format!(\"SELECT id FROM orders WHERE shop = ? LIMIT {}\", LIMIT)\n}\n"
                     "async fn h(Query(p): Query<P>) -> String {\n    let n = p.page.parse::<i64>()?;\n"
                     "    format!(\"SELECT id FROM orders WHERE page = {n}\")\n}\n"),
        "app/b.py": ("def report(db, table):\n    return db.execute(f\"SELECT count(*) FROM {table} WHERE a = 1\")\n"
                     "@app.get('/x')\ndef x(request):\n    n = int(request.args['n'])\n    return db.execute(f\"SELECT a FROM t WHERE id = {n}\")\n"),
        "web/c.ts": "const q = sql`SELECT id FROM orders WHERE status = ${status}`;\n"})
    assert rows == []


def test_codecop_reads_the_pasted_line_again_when_run(tmp_path):
    files = {"app/views.py": ("@app.get('/orders')\ndef orders(request):\n    name = request.args.get('name')\n"
                              "    return db.execute(f\"SELECT id FROM orders WHERE name = '{name}'\")\n")}
    root = repo(tmp_path, {"README": "x\n"}, files)
    doc = proofs.what_to_prove(root)
    (r,) = [it for it in doc["items"] if (it.get("detail") or {}).get("statement") == "pasted"]
    got = proofs.prove(root, r["id"])
    assert got["item"]["words"] == "Problem found" and "bind it" in got["recorded"][0]["result"]


CH_DDL = ("CREATE TABLE events (shop_id String, kind LowCardinality(String), happened_at DateTime64(3), details JSON, "
          "event_id String) ENGINE = ReplacingMergeTree ORDER BY (shop_id, kind, happened_at, event_id);\n")
CH_READ = ('from clickhouse_connect import get_client\n\ndef visits(ch, shop):\n'
           '    return ch.query("SELECT vid, count() AS n FROM (SELECT ifNull(details.visit_id::Nullable(String), \'\') AS vid '
           'FROM events FINAL WHERE shop_id = %(shop)s AND kind = \'page\') GROUP BY vid", {"shop": shop})\n')


@pytest.mark.sandbox
def test_codecop_runs_three_sizes_of_a_clickhouse_read_in_its_sandbox(tmp_path):
    from codecop.engines.base import SandboxError, find_runtime
    try:
        find_runtime()
    except SandboxError:
        pytest.skip("no container runtime")
    root = repo(tmp_path, {"db/events.sql": CH_DDL, "app/visits.py": "X = 1\n"}, {"app/visits.py": CH_READ})
    (root / "codecop.toml").write_text("[prove]\nsizes_max_rows = 20000\ncheck_again = false\n")
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    assert q["detail"]["limit"]["grows"] == "events rows per shop_id"
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    (rec,) = got["recorded"]
    assert rec["basis"] == "shown" and rec["by"] == "codecop", got["cannot"]
    fig = rec["evidence"]["figures"]
    assert [p["size"] for p in fig["sizes"]] == [200, 2000, 20000] and all(p["rows"]["events"] >= p["size"] for p in fig["sizes"])
    assert rec["evidence"]["run"]["read_rows"][-1] >= 20000 * 0.9       # every generated row is one the read reads
    assert "estimated beyond what was run" in rec["result"]


def test_a_range_keeps_its_upper_bound():
    for text, n, unit in (("50-100 items", 100, "items"), ("between 1,000 and 5,000 rows", 5000, "rows"), ("2k to 5k", 5000, "")):
        got = rules.amount_of(text)
        assert (got["n"], got["unit"]) == (n, unit)


def test_the_ask_names_the_librarys_own_way_to_print_the_statement(tmp_path):
    (tmp_path / "a.py").write_text("from sqlalchemy import select\n")
    (tmp_path / "b.ts").write_text("import { Kysely } from 'kysely'\n")
    (tmp_path / "c.go").write_text("import \"xorm.io/xorm\"\n")
    assert "stmt.compile(" in IT.sent_how(tmp_path, "a.py") and ".compile().sql" in IT.sent_how(tmp_path, "b.ts")
    assert "ShowSQL" in IT.sent_how(tmp_path, "c.go")
    words = rules.spec_words({"name": "feed", "gap": "it could not follow `qb`", "sent_how": IT.sent_how(tmp_path, "b.ts")})
    assert "Here: Kysely gives it as `query.compile().sql`" in words
    assert "not read: name it" not in rules.spec_words({"name": "x", "sizes": [1, 2, 3]})


def test_a_time_the_user_gave_for_the_feature_is_the_reads_budget_and_a_handler_puts_it_on_a_request_path(tmp_path):
    from codecop import mcpserver
    root = repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"},
                {"app/repo.py": "def album_photos(db, album_id):\n    return db.fetch('SELECT p.id FROM album_photo ap JOIN photo p "
                                "ON p.id = ap.photo_id WHERE ap.album_id = $1 ORDER BY p.taken_at', album_id)\n",
                 "app/feed.controller.ts": "@Get('feed')\nfeed() { return this.repo.album_photos(1); }\n"})
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    assert q["detail"]["limit"]["budget_ms"] == 100 and q["detail"]["limit"]["budget_why"] == "on a request path"
    srv = mcpserver.Server(None, None, root=root, extended=True)
    srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "note", "arguments": {
        "kind": "expect", "item": "feed", "item_kind": "api", "path": "app/feed.controller.ts",
        "expected": ["feed answers within: 200 ms"], "source": "user"}}})
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    assert q["detail"]["limit"]["budget_ms"] == 200 and q["detail"]["limit"]["budget_why"] == "recorded as must fit in"


SHARED_RS = '''use super::sql::{window_rows, Sql, Window};

fn latest(w: &Window, select: &str) -> Sql {
    let mut sql = Sql::new(format!("SELECT {select} FROM (SELECT shop_id, kind FROM events WHERE "));
    sql.append(window_rows(w));
    sql.push(")");
    sql
}

fn counts_sql(w: &Window) -> Sql {
    let mut sql = latest(w, "kind, count() AS n");
    sql.push(" GROUP BY kind");
    sql
}

pub async fn counts(client: &Client, w: &Window) -> Rows {
    counts_sql(w).run(client)
}
'''


def test_a_helper_that_builds_part_of_a_statement_is_read_where_it_is_called(tmp_path):
    files = {**FILES, "src/shared.rs": SHARED_RS, "src/lib.rs": "mod sql;\nmod filters;\nmod visits;\nmod shared;\n"}
    for p, t in files.items():
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text(t)
    inv = discover(tmp_path, include=list(files))
    got = [(s["symbol"], s["sql"]) for s in inv["call_sites"] if s["file"] == "src/shared.rs"]
    assert [g[0] for g in got] == ["counts_sql"]          # `latest` is a piece: its `{select}` is the caller's argument
    assert got[0][1].startswith("SELECT kind, count() AS n FROM (SELECT shop_id, kind FROM events WHERE shop_id = ?")
    assert got[0][1].endswith(") GROUP BY kind")


def test_every_clickhouse_statement_gets_a_parametric_aggregates_parameter_as_a_literal(monkeypatch):
    """A real run: the sizes ran (sizes.py inlined the parameter) but the same row's "reads no more" failed in the sandbox
    with "Parameter for aggregate function groupArraySorted should be positive number": that path sent {p1:String}."""
    from codecop.engines import clickhouse as CHE
    sent = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"ok"

    def urlopen(req, timeout=0):
        sent["sql"], sent["url"] = req.data.decode(), req.full_url
        return Resp()
    monkeypatch.setattr(CHE.urllib.request, "urlopen", urlopen)
    class Box(CHE.ClickHouseSandbox):
        activity = type("A", (), {"add": lambda *a: None})()
        database = "db"

        def __init__(self):
            pass

        def base_url(self):
            return "http://sandbox.invalid"
    box = Box()
    box._http("SELECT groupArraySorted({p1:UInt32})(t) FROM e WHERE s = {p2:String}", {"p1": "5", "p2": "x"})
    assert sent["sql"] == "SELECT groupArraySorted(5)(t) FROM e WHERE s = {p2:String}" and "param_p2=x" in sent["url"]
