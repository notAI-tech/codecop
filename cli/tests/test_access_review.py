import json

import pytest

from codecop import access_review as review, coverage, rank, reconstruction
from codecop.agent import AgentResult
from codecop.discover import discover


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.py").write_text("import sqlite_utils\ndb = sqlite_utils.Database('app.db')\n")
    (app / "store.py").write_text("""def save(db):
    db["things"].persist_many(items)
    db["things"].fetch_records()
    db["things"].create_index(["id"])
    # db["things"].invented()
    note = 'db["things"].invented()'
    db.execute("SELECT * FROM things")
""")
    (app / "test_data.py").write_text("db['t'].persist_many(items)")
    return app


def group(method, *lines, op="write", **options):
    return {**dict(file="store.py", driver_file="main.py", library="sqlite_utils", method=method,
                   engine="sqlite", operation=op, lines=list(lines)), **options}


def test_learn_only_uncovered_calls_and_reconstruct_only_reads(root, tmp_path):
    calls = [group("persist_many", 2), group("fetch_records", 3, op="read"), group("create_index", 4),
             group("invented", 5, 6), group("execute", 7), group("persist_many", 1, file="test_data.py")]

    class Reviewer:
        def run(self, prompt, schema, cwd, **kwargs):
            assert "store.py" in prompt and "main.py" in prompt and '"unverified_census_lines": [2]' in prompt
            assert "database_calls" in schema["required"]
            return AgentResult(output={"areas": [], "database_calls": calls, "connections": []})

    (tmp_path / "census.json").write_text(json.dumps({"items": [{"file": "store.py", "line": 2, "kind": "db"}]}))
    inv = discover(root)
    assert review.pending(inv)
    rank.classify_areas(inv, root, Reviewer(), out_dir=tmp_path)
    assert not review.pending(inv)
    warm = discover(root)
    assert not review.pending(warm)
    assert review.pending(warm, fresh=True)
    assert {s["id"] for s in warm["call_sites"]} == {s["id"] for s in inv["call_sites"]}
    reads = list(reconstruction.planned(warm, root, "sqlite", "app", [], set()))
    assert [s["line"] for s in reads] == [3]
    probes = {"missed": [{"file": "store.py", "line": 2, "library": "other"}]}
    report = coverage.repository(warm, [], probes, with_sites=True)
    assert report["learned_calls"] == {"sqlite_utils": 2}
    assert {r["line"]: r["kind"] for r in report["site_rows"]} == {2: "write", 3: "read", 7: "read"}
    assert report["sites"] == 3 and not report["judged_measured"]
    (root / "main.py").write_text("import sqlite_utils\n# changed\n")
    assert review.pending(discover(root))


def test_reject_conflicting_stale_or_invented_evidence(root):
    inv = discover(root)
    assert not review.apply(root, inv, [group("persist_many", 2), group("persist_many", 2, op="read"),
                                        group("fetch_records", 3, engine="mysql"), group("fetch_records", 3, driver_file="elsewhere.py")])
    (root / "store.py").write_text("def save(db):\n    db['elsewhere'].persist_many(items)")
    assert not review.apply(root, inv, [group("persist_many", 2)])
    assert review.pending(discover(root))


@pytest.mark.parametrize("lang,filename,text", [
    ("python", "db.py", '(db["data"]\n .load_all())'),
    ("typescript", "db.ts", "db.orders\n .load_all();"),
    ("go", "db.go", "package x\nfunc Run() { db.load_all() }"),
    ("java", "Db.java", "class DB { void run() {\n db.load_all(); } }"),
    ("rust", "db.rs", "fn read() {\n db.load_all(); }"),
])
def test_source_calls(lang, filename, text):
    assert (2, "load_all") in [(n, m) for n, m, *_ in review.calls(text, lang, filename)]


def test_chained_methods_count_once_and_reject_cache(root):
    (root / "store.py").write_text('db.execute("SELECT * FROM things")\nR.table("a").count().first()\ncache.get("a")\n')
    inv = discover(root)
    calls = [group(m, 2, op="read", unexpected="discard") for m in ["first", "count", "table"]]
    calls.append(group("get", 3, op="read"))
    assert review.apply(root, inv, calls) == 1
    assert inv["summary"]["sites"] == 2
    assert inv["access_review"]["confirmed"] == [group("first", 2, op="read")]
    assert len(discover(root)["call_sites"]) == 2


def test_learned_calls_explain_only_probes_in_their_own_span(monkeypatch, root):
    from codecop.discover import probes

    site = dict(file="store.py", line=10, end_line=13, access_method={"operation": "write"})
    hits = {"py_raw": [("store.py", line, "") for line in (5, 9, 11, 14)]}
    monkeypatch.setattr(probes, "probe_repo", lambda root: hits)
    assert [m["line"] for m in probes.missed(root, [site])["missed"]] == [5, 9, 14]


def test_no_parsed_sites_still_queue_review_then_only_reads(root, tmp_path):
    from codecop import budget, cli

    (root / "store.py").write_text('db["things"].persist_many(items)\ndb["things"].fetch_records()\n')
    inv = discover(root)
    out = tmp_path / "out"
    out.mkdir()
    cfg = budget.agent_settings({})

    def queue():
        (out / "inventory.json").write_text(json.dumps(inv))
        return cli._agent_queue(root, out, "sqlite", "3", depth="app", include=[], fresh=False,
                                estimator=budget.Estimator(cfg), cfg=cfg)

    assert not inv["call_sites"]
    assert any(i["kind"] == "areas" for i in queue()["items"])
    assert review.apply(root, inv, [group("persist_many", 1), group("fetch_records", 2, op="read")]) == 2
    assert queue()["trace"] == [inv["call_sites"][1]["id"]]


def test_rust_prepared_bindings_do_not_add_another_execution_site():
    source = """
fn load(db: Connection) {
    let mut stmt = db.prepare("SELECT x FROM data").unwrap_or_else(|_| panic!());
    for id in ids { stmt.query_map([id], row); }
    let mut other = db.prepare_cached("UPDATE data SET x=?")?;
    other.execute([1]);
    db.execute("DELETE FROM data", []);
    { let stmt = other_db; stmt.query("SELECT 1"); }
}
"""
    assert sorted((line, name) for line, name, *_ in review.calls(source, "rust", "src/lib.rs")
            if name.startswith(("execute", "query"))) == [(7, "execute"), (8, "query")]


def test_scan_reaches_reconstruction_after_area_review(root, tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from codecop import agent, cli

    (root / "store.py").write_text('db["things"].fetch_records()\n')
    out = tmp_path / "out"
    traced = []

    class Reviewer:
        name = "codex"

        def run(self, prompt, schema, cwd, **kwargs):
            return AgentResult(output={"areas": [], "database_calls": [group("fetch_records", 1, op="read")],
                                       "connections": []})

    monkeypatch.setattr(agent, "get_runner", lambda *a, **kw: Reviewer())
    monkeypatch.setattr(reconstruction, "run", lambda root, out, engine, version, ids, *a: traced.extend(ids))
    result = CliRunner().invoke(cli.app, [
        "scan", str(root), "--out", str(out), "--engine", "sqlite", "--only", "query",
        "--agent", "codex", "--no-upload", "--yes", "--max-rows", "1000",
    ], env={"CODECOP_CONFIG_DIR": str(tmp_path / "config")})
    assert result.exit_code == 0, result.output
    assert len(traced) == 1, result.output


def test_dbapi_result_consumption_is_not_another_read(root):
    (root / "main.py").write_text("import sqlite3\ndb = sqlite3.connect('app.db')\n")
    (root / "store.py").write_text("""def read(db, self):
    records = db.cursor()
    records.execute("SELECT * FROM things")
    one = records.fetchone()
    batch = records.fetchmany(7)
    rest = self.cursor.fetchall()
    db.execute("SELECT * FROM things").fetchall()
    return db.custom().fetchall()
""")
    inv = discover(root)
    claims = [group("fetchone", 4, op="read", library="sqlite3"),
              group("fetchmany", 5, op="read", library="sqlite3"),
              group("fetchall", 6, 7, 8, op="read", library="custom")]
    assert review.apply(root, inv, claims) == 1
    assert inv["access_review"]["confirmed"] == [group("fetchall", 8, op="read", library="custom")]
    assert [s["line"] for s in inv["call_sites"]] == [3, 7, 8]
    # Old cached verdicts must be subject to the same filter.
    inv["access_review"]["confirmed"] = claims
    assert review.apply(root, inv) == 1
    assert [s["line"] for s in inv["call_sites"]] == [3, 7, 8]
