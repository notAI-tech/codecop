import pytest

from codecop import sqlite_tests as observe


def site(line=3):
    return dict(file="store.py", line=line, statement="select", sql="SELECT key FROM «name»", symbol="lookup",
                engine="sqlite", role="unknown", tables=["«name»"], id="read")


def test_observation_requires_direct_attribution_and_reach():
    inv = {"tables": [{"name": "items"}], "call_sites": [site()]}
    row = {"sql": "SELECT key FROM items", "direct": [], "types": []}
    data = {"rows": [row], "schema": [], "reached": [0]}
    assert not observe._attach(inv, inv["call_sites"], data, [])
    row["direct"] = [0]
    assert not observe._attach(inv, inv["call_sites"], dict(data, reached=[]), [])
    assert not observe._attach(inv, [site(), site(7)], dict(data, reached=[0, 1], rows=[dict(row, direct=[0, 1])]), [])
    assert observe._attach(inv, inv["call_sites"], data, []) == 1
    assert inv["call_sites"][0]["library_trace"]["representative"]
    assert "measured" not in inv["call_sites"][0]


@pytest.mark.parametrize("statement", ["SELECT key FROM items WHERE id=?", "SELECT key FROM items; SELECT 1",
                                      "SELECT key FROM items join users", "SELECT key FROM items--"])
def test_trace_cannot_supply_new_sql(statement):
    assert not observe._matched(site()["sql"], statement)


def test_scope():
    assert observe._eligible(site())
    assert not observe._eligible(dict(site(), engine="postgres"))
    assert not observe._eligible(dict(site(), is_test=True))
    assert not observe._eligible(dict(site(), sql="SELECT key FROM items WHERE id=«arg»"))


@pytest.mark.sandbox
def test_observe_worker_identity(tmp_path, monkeypatch):
    from codecop import exec as sandbox
    if not sandbox.runtime():
        pytest.skip("requires container runtime")
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "store.py").write_text('''import sqlite3
def lookup(name, use):
    query = "SELECT key FROM %s" % name
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE items (key INTEGER)")
    from concurrent.futures import ThreadPoolExecutor
    def worker(statement):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE items (key INTEGER)")
        return conn.execute(statement).fetchall()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(worker, query if use else "SELECT key FROM items").result()
''')
    out = tmp_path / "out"
    out.mkdir()
    for use in [False, True]:
        (root / "test_store.py").write_text(f'''import unittest
from store import lookup
class TestStore(unittest.TestCase):
    def test_lookup(self):
        self.assertEqual(lookup("items", {use}), [])
''')
        inv = {"call_sites": [site()], "tables": [{"name": "items"}]}
        assert observe.observe(root, out, inv, [], print) == int(use)


def test_selection_prioritizes_references_to_sqlite_target_class():
    files = {f"test_{backend}.py": f"""
from store import {backend}
def test_lookup():
    {backend}().lookup()
""" for backend in ("OtherStore", "SQLiteStore")}
    sites = [dict(site(), symbol=f"{cls}.lookup") for cls in ("OtherStore", "SQLiteStore")]
    assert observe._selectors(files, sites) == ("pytest", ["test_SQLiteStore.py::test_lookup"])


@pytest.mark.parametrize("column,ddl,expected", [
    ("item", "item INTEGER, price INTEGER", 1),
    ("price", "item INTEGER, price INTEGER", 0),  # real column but not a class constant
    ("item", "alternate INTEGER, price INTEGER", 0),  # changed schema
    ("item+1", "item INTEGER, price INTEGER", 0),
    ("item", "item INTEGER, price INTEGER, hidden TEXT", 0),
])
def test_dynamic_aggregate_requires_source_and_observed_schema(column, ddl, expected):
    read = dict(site(), symbol="Store.total", sql="SELECT SUM(«arg») FROM «arg»")
    create = dict(site(), symbol="Store", statement="ddl",
                  sql="CREATE TABLE «name» ({item_column} INTEGER, price INTEGER)")
    inv = {"call_sites": [read, create], "tables": []}
    files = {"store.py": "class Store:\n    _ITEM_COLUMN = 'item'\n"}
    data = {"schema": [{"sql": f"CREATE TABLE `stock` ({ddl})"}], "reached": [0],
            "rows": [{"sql": f"SELECT SUM({column}) FROM `stock`", "direct": [0], "types": []}]}
    assert observe._attach(inv, [read], data, [], files) == expected
    assert len(inv["tables"]) == expected


def test_dev_only_pytest_uses_project_dependencies(tmp_path):
    class Capture:
        def run(self, **kwargs):
            return kwargs

    (tmp_path / "pyproject.toml").write_text('[dependency-groups]\ntest = ["pytest", "pytest-mock"]\n')
    plan = observe._run(tmp_path, Capture(), [site()], {"store.py": ""}, "pytest", ["test_store.py::test_lookup"])
    assert plan["package_base"] == "." and plan["dev"]


@pytest.mark.parametrize("runtime", [True, False])
def test_pytest_install_failure_only_retries_for_dev_only_projects(tmp_path, runtime):
    calls = []

    class Blocked:
        def run(self, **kwargs):
            calls.append(kwargs["package_base"])
            return {"ok": False, "ran": {"dependency_problem": "wheel unavailable"}}

    (tmp_path / "pyproject.toml").write_text('[dependency-groups]\ntest = ["pytest", "pytest-mock"]\n')
    if runtime:
        (tmp_path / "requirements.txt").write_text("pandas\n")
    observe._run(tmp_path, Blocked(), [site()], {"store.py": ""}, "pytest", ["test_store.py::test_lookup"])
    assert calls == (["."] if runtime else [".", None])


def test_lint_only_dependencies_still_use_standalone_pytest(tmp_path):
    class Capture:
        def run(self, **kwargs):
            return kwargs

    (tmp_path / "pyproject.toml").write_text('[dependency-groups]\ndev = ["ruff"]\n')
    plan = observe._run(tmp_path, Capture(), [site()], {"store.py": ""}, "pytest", ["test_store.py::test_lookup"])
    assert plan["package_base"] is None and plan["imports"] == ["pytest"]


def test_target_class_fixture_outranks_import_and_unrelated_method_names():
    files = {
        "test_other.py": """
from store import SQLiteStore
# SQLiteStore also has this name
def test_lookup():
    other.lookup()
""",
        "test_store.py": """
class TestBackend:
    backend = store.SQLiteStore
    def test_lookup(self):
        target = self.backend()
        assert target.lookup()
""",
    }
    sites = [dict(site(), symbol="SQLiteStore.lookup")]
    assert observe._selectors(files, sites) == ("pytest", ["test_store.py::TestBackend::test_lookup"])


def test_selection_includes_mapping_access_alongside_repeated_method_tests():
    text = "class TestSQLiteStore:\n"
    text += "".join(f"    def test_lookup_{i}(self):\n        self.store.lookup()\n" for i in range(12))
    text += "    def test_remove(self):\n        del self.store['key']\n"
    sites = [dict(site(), symbol=f"SQLiteStore.{method}") for method in ("lookup", "__delitem__")]
    runner, selectors = observe._selectors({"test_store.py": text}, sites)
    assert runner == "pytest" and len(selectors) == 8
    assert "test_store.py::TestSQLiteStore::test_remove" in selectors


def test_unavailable_trace_mentions_excluded_import_without_naming_it(tmp_path, monkeypatch):
    from types import SimpleNamespace
    pkg = tmp_path / "db"
    pkg.mkdir()
    (pkg / "keys.py").write_text("withheld")
    (pkg / "__init__.py").write_text("from .keys import value")
    (pkg / "store.py").write_text("def lookup(): pass")
    (tmp_path / "test_store.py").write_text("def test_lookup(): lookup()")
    ex = SimpleNamespace(level="functions", st={"max_input_mb": 1})
    monkeypatch.setattr(observe.sandbox.Exec, "of", lambda *args: ex)
    monkeypatch.setattr(observe, "_run", lambda *args: {"ok": False, "code": "other"})
    messages = []
    inv = {"call_sites": [dict(site(), file="db/store.py")]}
    assert not observe.observe(tmp_path, tmp_path, inv, [], messages.append)
    assert "private file filter" in messages[-1]
    assert "keys" not in str(messages) and "withheld" not in str(messages)
