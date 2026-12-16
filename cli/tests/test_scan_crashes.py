"""What a crash in `codecop scan` leaves behind (errors.log, incomplete.json, a non-zero exit), and the cases that must not
crash, each on minimal data."""

import json
from pathlib import Path


from codecop import bench, blockers


def _inventory(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "inventory.json").write_text(json.dumps({"schema_version": 1, "sites": [], "areas": []}))


class _Console:
    def __init__(self):
        self.lines = []

    def rule(self, *a, **k):
        pass

    def print(self, text="", *a, **k):
        self.lines.append(str(text))


# ---- a partial index whose WHERE ends in a quoted identifier keeps its closing quote ------------------------------

PARTIAL_INDEX = '''CREATE INDEX IF NOT EXISTS "idx_t_open"
    ON "T" ("a")
    WHERE NOT "retired" AND "revision" <> "live_revision";
'''


def test_a_script_that_leaves_a_quote_open_is_not_sent_to_the_kept_session():
    from codecop.engines.postgres import open_quote
    assert open_quote('CREATE INDEX i ON t (a) WHERE NOT "retired" AND "revision" <> "live_revision;\nSELECT 1;')
    assert open_quote("SELECT 'it''s")
    assert open_quote("SELECT $$ body")
    assert open_quote("/* a comment")
    assert not open_quote("SELECT 'it''s', \"a\"\"b\", $f$ ' $f$, 1 - 2 -- it's a comment\n; SELECT $1, x$y FROM t /* ' */;")
    assert not open_quote(PARTIAL_INDEX)


# ---- the push a multi-engine scan prints works ---------------------------------------------------------------------

def test_push_of_an_engine_dir_reads_the_shared_inventory_and_the_root_pushes_every_engine(tmp_path: Path):
    from typer.testing import CliRunner
    from codecop import cli, client
    root = tmp_path / "out"
    inv = {"generated_at": "2026-11-30T10:00:00+00:00", "repo": {"name": "demo", "root": "/x/demo", "commit": "abc", "branch": "main"},
           "summary": {"sites": 0, "files_scanned": 1}, "tables": [], "call_sites": []}
    for name in ("postgres", "clickhouse"):
        (root / name).mkdir(parents=True)          # no inventory.json link in the engine dirs (a copied out dir)
    (root / "inventory.json").write_text(json.dumps(inv))
    (root / "engines.json").write_text(json.dumps({"engines": [{"engine": "postgres", "dir": "postgres", "status": "ok"},
                                                               {"engine": "clickhouse", "dir": "clickhouse", "status": "failed"}]}))
    (root / "postgres" / "findings.json").write_text(json.dumps({"generated_at": "2026-11-30T11:00:00+00:00", "findings": []}))
    bundle, _ = client.build_bundle(root / "postgres")
    assert bundle["repo"]["name"] == "demo"
    assert client.engine_dirs(root) == [root / "postgres"]      # the engine that reached its report
    res = CliRunner().invoke(cli.app, ["push", str(tmp_path), "--out", str(root), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "postgres" in res.output and "This would be sent" in res.output
    res = CliRunner().invoke(cli.app, ["push", str(tmp_path), "--out", str(root / "postgres"), "--dry-run"])
    assert res.exit_code == 0 and "No inventory.json" not in res.output


# ---- the same command again resumes --------------------------------------------------------------------------------


# ---- statements with run-time placeholders are classed before any sandbox run -------------------------------

USER_BUDGET = 'SELECT budget_limits FROM "LiteLLM_UserTable" WHERE user_id = {row_id:text}'


def test_unbound_parts():
    assert blockers.unbound_parts(USER_BUDGET) == ["{row_id:text}"]
    assert blockers.unbound_parts(USER_BUDGET, {"row_id"}) == []
    # a quoted array literal is not a placeholder; a «part» discover left is
    assert blockers.unbound_parts("SELECT 1 FROM t WHERE a = ANY('{x}') AND b = «cfg.where»") == ["«cfg.where»"]


def test_a_candidate_with_an_unbound_placeholder_is_classed_before_it_runs():
    class Sb:
        def measure(self, *a, **k):
            raise AssertionError("sent to the sandbox")
    cand = {"finding": "Q-001", "tables": ["LiteLLM_UserTable"], "baseline_sql": USER_BUDGET, "params": {}, "variants": []}
    out = bench.measure_group(Sb(), {"candidates": [cand]}, [{"name": "LiteLLM_UserTable", "ok": True}], {"tables": []}, {}, None, 1,
                              lambda m: None, lambda *a, **k: None, {})
    nb = out[0]["not_benchmarked"]
    assert nb["reason"] == blockers.RUNTIME_TEXT and "only known at run time" in nb["detail"] and "{row_id:text}" in nb["detail"]
    s = bench.summary({"scales": [{"findings": out, "tables": []}]})
    assert s["known_at_run_time"] == 1 and s["baseline_failed"] == 0 and not s["nothing_benchmarked"]


# ---- a free scan with nothing to plan: bench stopped on "No rank.json" ----------------------------------------------




def test_larger_proof_uses_the_engine_of_the_initial_measurement(tmp_path, monkeypatch):
    """Without rank.json, a narrowed write proof must not reselect a different engine."""
    from typer.testing import CliRunner
    from codecop import cli, provelarge

    repo, out = tmp_path / "project", tmp_path / "out"
    repo.mkdir()
    (repo / "schema.sql").write_text("CREATE TABLE notes (id INTEGER PRIMARY KEY, topic TEXT);")
    (repo / "app.py").write_text('''import sqlite3
def clear(db, name):
    db.execute("DELETE FROM notes WHERE topic = ?", (name,))
''')
    calls = []
    original = cli.bench

    def record(**kwargs):
        calls.append((kwargs.get("engine"), kwargs.get("only")))
        return original(**kwargs)

    monkeypatch.setattr(cli, "bench", record)
    monkeypatch.setattr(provelarge, "showed_something", lambda first: {"W-001": "won at the small scale"})
    result = CliRunner().invoke(cli.app, [
        "scan", str(repo), "--out", str(out), "--engine", "sqlite", "--parts", "database",
        "--no-agent", "--no-upload", "--yes", "--max-rows", "1000",
    ], env={"CODECOP_CONFIG_DIR": str(tmp_path / "config"), "CODECOP_STATE_DIR": str(tmp_path / "state")})
    assert result.exit_code == 0, result.output
    assert calls == [("sqlite", None), ("sqlite", "W-001")], result.output
    assert json.loads((out / "writes.json").read_text())["engine"] == "sqlite"
