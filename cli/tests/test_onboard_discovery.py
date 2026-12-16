import json

from codecop import onboard_discovery as onboarding


def _questions(result):
    return {q["key"]: q for q in result["questions"]}


def test_evidence_for_related_checkout(tmp_path):
    root = tmp_path / "worker"
    root.mkdir()
    (root / "run.py").write_text('db.execute("SELECT * FROM public.orders JOIN accounts USING (id)")')
    (root / "models.py").write_text('class Order:\n    __tablename__ = "orders"')
    api = tmp_path / "api"
    api.mkdir()
    (api / "schema.sql").write_text("CREATE TABLE accounts(id int);")
    result = onboarding.discover(root)
    assert result["missing_tables"] == ["accounts"]
    assert "accounts" in _questions(result)["schema_source"]["text"]
    linked = onboarding.discover(root, [api])
    assert not linked["missing_tables"]
    assert "schema_source" not in _questions(linked)
    assert linked["counts"]["tables"] == 1  # no attribution of sibling definitions to the worker
    assert sorted(p.name for p in root.iterdir()) == ["models.py", "run.py"]


def test_precise_questions(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"description": "Process  orders\nfor clients."}))
    (tmp_path / "schema.sql").write_text("""
        -- query examples; SELECT * FROM old_table
        CREATE TABLE orders(id integer primary key, tenant_id int);
        CREATE TABLE payments(id integer primary key, tenant_id int);
        CREATE VIEW latest AS SELECT * FROM orders;
        SELECT * FROM latest;
    """)
    (tmp_path / "db.ts").write_text("""
        db.query(`WITH recent AS (SELECT * FROM orders) SELECT * FROM recent`)
        db.query("SELECT * FROM orders WHERE id = $1 FOR UPDATE SKIP LOCKED")
        db.query("SELECT * FROM information_schema.columns")
    """)
    result = onboarding.discover(tmp_path)
    assert not result["missing_tables"]
    assert result["scope_tables"] == ["orders", "payments"]
    questions = _questions(result)
    assert questions["product"]["guess"] == "Process orders for clients."
    assert questions["scope"]["guess"] == "tenant_id"
    assert "rows:orders" in questions
    assert "rows:payments" not in questions
    assert "SELECT" not in json.dumps(result)


def test_bounded_read_omits_tests_and_links(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    (root / "test_db.py").write_text('db.query("SELECT * FROM fixtures")')
    (root / "vendor").mkdir()
    (root / "vendor" / "test.sql").write_text("SELECT * FROM dependencies")
    (tmp_path / "outside.sql").write_text("SELECT * FROM outside")
    (root / "shortcut.sql").symlink_to(tmp_path / "outside.sql")
    (root / "app.sql").write_text("SELECT * FROM over_limit")
    (root / "pyproject.toml").write_text("bad = ")
    monkeypatch.setattr(onboarding, "_MAX_BYTES", 8)
    result = onboarding.discover(root)
    assert result["partial"]
    assert result["counts"]["files"] == 0
    assert not result["missing_tables"]
    assert list(_questions(result)) == ["product"]


def test_dependency_is_only_a_suggestion(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "package.json").write_text(json.dumps({"dependencies": {"api": "file:../api"}}))
    assert _questions(onboarding.discover(root))["related_repo"]["guess"] == "../api"
    assert "related_repo" not in _questions(onboarding.discover(root, [root.parent / "api"]))


def test_dollar_quoted_seeds_and_read_priority(tmp_path):
    (tmp_path / "db.sql").write_text("""
        CREATE TABLE catalog(id int, description text);
        CREATE TABLE orders(id int);
        INSERT INTO catalog VALUES (1, $json$ {"description":"from the service; select * from ghost"} $json$);
        INSERT INTO catalog VALUES (2, 'second');
        SELECT * FROM orders;
    """)
    result = onboarding.discover(tmp_path)
    assert not result["missing_tables"]
    assert "rows:orders" in _questions(result)


def test_language_and_eta_use_all_source_files(tmp_path, monkeypatch):
    from codecop.initcli import static_seconds
    root = tmp_path / "main"
    root.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (root / "db.sql").write_text("SELECT * FROM orders;")
    (root / "frontend.tsx").write_text("export const App = null")
    (sibling / "worker.rs").write_text("fn main() {}")
    monkeypatch.setattr(onboarding, "_MAX_FILES", 1)
    result = onboarding.discover(root)
    assert result["counts"]["files"] == 1
    assert result["counts"]["source_files"] == 2
    assert "typescript" in result["summary"]
    earlier = dict(mapped=[str(root)], seconds=12)
    assert static_seconds([root], result, earlier) == 12
    assert 4 < static_seconds([root, sibling], result, earlier) < 5
    assert static_seconds([root], result, {}) < static_seconds([root, sibling], result, earlier)


def test_joint_architecture_estimate_counts_each_repository(monkeypatch, tmp_path):
    from codecop.archmap import areas, entrylines, estimate

    monkeypatch.setattr(areas, "run", lambda *a, **k: {"calls": 0, "cached": 0})
    monkeypatch.setattr(entrylines, "run", lambda *a, **k: {})
    part = {"_estimate": True, "steps": 3, "functions": 2, "values": 1, "reused": 4}
    roots = {"api": tmp_path, "worker": tmp_path / "worker"}
    single = estimate.build(None, part, roots={"api": tmp_path}, answers=None, settings={})
    combined = estimate.build(None, {k: part for k in roots}, roots=roots, answers=None, settings={})
    for field in ("calls", "steps", "values", "functions", "reused", "high_usd"):
        assert combined["steps"]["values"][field] == 2 * single["steps"]["values"][field]


def test_nonterminal_map_progress_has_phase_and_remaining_time(monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace
    from codecop import initcli
    from codecop.archmap import cli

    def fake_build(*args, **kwargs):
        kwargs["progress"]("Tracing entry points")
        return {"entry": 4, "links": 9}

    ticks = iter([0, 16, 35])
    monkeypatch.setattr(initcli, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(cli, "run_build", fake_build)
    monkeypatch.setattr(initcli, "ui", initcli.Console(stderr=True, force_terminal=False))
    initcli.build([tmp_path], tmp_path, 90)
    output = capsys.readouterr().err
    assert "estimated 1m 30s" in output
    assert "Tracing entry points" in output
    assert "1m 14s left" in output
