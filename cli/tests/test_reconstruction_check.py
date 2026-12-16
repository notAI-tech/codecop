"""Guard against plausible, unrelated SELECTs being credited to dynamic reads."""
import pytest

from codecop.reconstruction_check import check


@pytest.fixture
def verify(tmp_path):
    (tmp_path / "repo.py").write_text("def by_owner(model, owner_id):\n    return db.fetch(model, owner_id)\n")
    (tmp_path / "api.py").write_text("by_owner(OrderLineModel, current_user)\n")
    site = {"file": "repo.py", "line": 2, "tables": ["«model»"]}
    definitions = [{"name": "order_lines"}, {"name": "stock"}]

    def run(baseline="SELECT * FROM order_lines WHERE owner_id = {owner:INTEGER}", *, engine="sqlite",
            evidence=("repo.py:2", "api.py:1"), tables=("order_lines",), params=None, source_tables=None, **anchors):
        if source_tables is not None:
            anchors["tables"] = source_tables
        candidate = {"baseline_sql": baseline, "tables": list(tables),
                     "params": [{"name": "owner", "value": "42"}] if params is None else params}
        return check(tmp_path, {**site, **anchors}, candidate, definitions, engine, list(evidence))

    return run


def test_branch_anchored_by_caller(verify):
    assert not verify()
    assert not verify("WITH q AS (SELECT * FROM order_lines WHERE owner_id={owner:INTEGER}) SELECT * FROM q")
    assert not verify("SELECT * FROM public.order_lines WHERE owner_id={owner:bigint}", engine="postgres")
    assert not verify("SELECT * FROM order_lines WHERE owner_id={owner:UInt64}", engine="clickhouse")


@pytest.mark.parametrize("citation", ["api.py:0", "api.py:2", "api.py:x", "api.py:1-2", "../api.py:1", "absent:1",
                                      ".env:1", "tests/api.py:1", "link.py:1"])
def test_only_valid_local_citations(verify, tmp_path, citation):
    (tmp_path / "link.py").symlink_to(tmp_path.parent)
    assert verify(evidence=["repo.py:2", citation]) == "invalid source citation"


def test_exact_site_and_table_evidence(verify):
    assert verify(evidence=["repo.py:1", "api.py:1"]) == "invalid source citation"
    assert verify(evidence=["repo.py:2"]) == "table absent from cited source"
    assert verify("SELECT * FROM stock", tables=["stock"]) == "table absent from cited source"
    assert verify("SELECT * FROM order_lines WHERE fake=1") == "filter absent from cited source"
    assert verify("SELECT * FROM order_lines JOIN stock USING(id)") == "unknown or undeclared table"
    assert verify("SELECT * FROM order_lines", tables=["order_lines", "stock"]) == "unknown or undeclared table"
    assert verify("SELECT * FROM bogus", tables=["bogus"]) == "unknown or undeclared table"


def test_wrong_site_even_with_known_tables(verify):
    assert verify(source_tables=["stock"]) == "missing site table"
    assert verify(sql="SELECT * FROM order_lines WHERE owner_id = ? AND active = 1") == "missing site predicate"
    assert verify("SELECT COUNT(*) FROM order_lines", sql="SELECT COUNT(*) FROM order_lines WHERE «filter»") == "missing WHERE"
    assert verify(sql="SELECT COUNT(*) FROM order_lines WHERE «filter»") == "missing COUNT"


@pytest.mark.parametrize("sql", ["", "SELECT * FROM «model»", "SELECT FROM", "SELECT 1", "DELETE FROM order_lines",
                                 "SELECT * FROM order_lines; SELECT 1", "SELECT * INTO other FROM order_lines",
                                 "WITH a AS (DELETE FROM order_lines RETURNING *) SELECT * FROM a"])
def test_only_complete_reads(verify, sql):
    assert verify(sql)


@pytest.mark.parametrize("placeholder", ["{missing:int}", "{owner}", "?", ":owner", "$owner", "@owner", "$1"])
def test_missing_or_untyped_param(verify, placeholder):
    assert verify("SELECT * FROM order_lines WHERE owner_id=" + placeholder)


def test_tests_can_support_but_never_establish_a_read(verify, tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/example.py").write_text("by_owner(OrderLineModel, 42)")
    cite = "tests/example.py:1"
    assert not verify(evidence=["repo.py:2", "api.py:1", cite])
    assert verify(evidence=["repo.py:2", cite]) == "table absent from cited source"
    assert verify(file="tests/example.py", line=1, evidence=[cite, "api.py:1"]) == "invalid source citation"
    assert verify(evidence=["repo.py:2", "api.py:1", "tests/example.py:2"]) == "invalid source citation"
    (tmp_path / "app.py").symlink_to(tmp_path / "tests/example.py")
    assert verify(evidence=["repo.py:2", "app.py:1"]) == "table absent from cited source"
