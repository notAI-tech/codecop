import pytest

from codecop.archmap import change as C
from test_logic_change import repo, ORDERS, ORDERS2, ROUTES, git


def test_cold_slice_and_content_reuse(tmp_path, monkeypatch):
    root = repo(tmp_path, {"app/orders.py": ORDERS2}, before={
        "app/routes.py": ROUTES, "app/orders.py": ORDERS, "other/db.py": "def save(table, row): pass",
        "irrelevant.py": "def unrelated(): pass"})
    (root / "README.md").write_text("unrelated docs")
    git(root, "add", ".")
    git(root, "commit", "-qm", "unrelated")
    cache = tmp_path / "cache"
    parsed = []
    build = C._build

    def check(dest, name, files):
        assert not (dest / "irrelevant.py").exists()
        parsed.append(set(files))
        return build(dest, name, files)

    monkeypatch.setattr(C, "_build", check)
    first = C.compute(root, "HEAD~2", "HEAD~1", cache=cache, use_model=False)
    assert first["entry_points"][0]["entry"].endswith("POST /orders")
    assert parsed
    parsed.clear()
    again = C.compute(root, "HEAD~2", "HEAD", cache=cache, use_model=False)
    assert again["entry_points"] == first["entry_points"] and not parsed
    C.compute(root, "HEAD~2", "HEAD", cache=cache, use_model=False, scope_files=["other/db.py"])
    assert any("other/db.py" in files for files in parsed)


def test_old_route_and_removed_handler(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    git(root, "rm", "-q", "app/routes.py", "app/orders.py")
    git(root, "commit", "-qm", "remove")
    rec = C.run_job(root, tmp_path / "out", "HEAD~1", use_model=False)
    assert rec["entry_points"][0]["entry"].endswith("POST /orders")
    assert rec["map"]["graph_scope"]["head"]["parsed"] == 0


@pytest.mark.parametrize("path,old,new,match", [
    ("stats.sql", "SELECT sum(x) FROM t LIMIT 10", "SELECT avg(x) FROM t LIMIT 20", "SUM LIMIT 10 → AVG LIMIT 20"),
    ("stats.ts", "const rate = price * count", "const rate = price / count", "* → /"),
    ("stats.ts", "const text = 'private * count'", "const text = 'private / count'", ""),
])
def test_tiny_static_changes(tmp_path, path, old, new, match):
    root = repo(tmp_path, {path: new}, before={path: old})
    rec = C.compute(root, "HEAD~1", "HEAD", use_model=False)
    assert not rec["model"]["calls"] and not rec["shown"]
    section = C._pr_logic(rec)
    if match:
        assert match in section and f"base {path}:1" in section and f"head {path}:1" in section
    else:
        assert not section


def test_targeted_reference_finds_caller_outside_module_and_reports_gaps(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2}, before={
        "api/views.py": ROUTES, "app/orders.py": ORDERS, "app/db.py": "def save(table, row): pass"})
    full = C.compute(root, "HEAD~1", "HEAD", use_model=False)
    assert full["entry_points"][0]["entry"].endswith("POST /orders")
    limited = C.compute(root, "HEAD~1", "HEAD", config={"prove": {"max_resolve_files": 0}}, use_model=False)
    assert not limited["entry_points"]
    assert limited["map"]["graph_scope"]["head"]["omitted"] > 0
    assert any("resolver limits" in row["why"] for row in limited["not_read"])


def test_citation_paths_are_literal(tmp_path):
    path = "app/[id]/report.ts"
    sibling = "app/d/report.ts"
    root = repo(tmp_path, {path: "2 / 3", sibling: "3 / 4"}, before={path: "2 * 3", sibling: "3 * 4"})
    assert [h["file"] for h in C.diff(root, "HEAD~1", "HEAD", paths=[path])] == [path]
