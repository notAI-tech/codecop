import json

from typer.testing import CliRunner

from codecop import access_review, cli, coverage, library_sql, rank
from codecop.agent import AgentResult
from codecop.discover import discover


def _project(tmp_path, monkeypatch, code):
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "app"
    root.mkdir()
    (root / "store.py").write_text("import sqlite_utils\ndb = sqlite_utils.Database('data.db')\n" + code)
    return root


def _group(method, line, columns=None):
    return dict(file="store.py", driver_file="store.py", library="sqlite-utils", engine="sqlite",
                operation="write", method=method, lines=[line], sample_columns=columns or [])


def test_review_to_rolled_back_pair_and_write_only_report(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch, """db["things"].create({"id": int, "label": str}, pk="id")
db["things"].upsert({"id": key, "label": name}, pk="id")
""")
    inv = discover(root)
    assert inv["tables"][0]["primary_key"] == "id"

    class Reviewer:
        def run(self, *args, **kwargs):
            return AgentResult(output={"areas": [], "database_calls": [_group("upsert", 4)], "connections": []})

    rank.classify_areas(inv, root, Reviewer())
    site = inv["call_sites"][0]
    assert site["insert_before_update"].endswith("VALUES ($2)")
    assert discover(root)["call_sites"][0]["library_trace"] == site["library_trace"]
    out = tmp_path / "out"
    res = CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--engine", "sqlite", "--only", "query",
                                       "--no-agent", "--no-upload", "--yes", "--max-rows", "1000"])
    assert res.exit_code == 0, res.output
    row, = coverage.from_out_dir(out, with_sites=True)["site_rows"]
    assert row["measured"] and row["representative"] and row["trace_statements"] == 2
    bench = json.loads((out / "bench.json").read_text())
    for scale in bench["scales"]:
        write = scale["findings"][0]["baseline"]["write"]
        assert write["affected_rows"] == 1
        assert "INSERT OR IGNORE" in write["sql_run"] and "; UPDATE" in write["sql_run"]
    assert not (root / "data.db").exists()


def test_pair_requires_matching_table_and_key():
    first = 'INSERT OR IGNORE INTO "t" ("a", "b") VALUES (?, ?)'
    second = 'UPDATE "t" SET "v" = ? WHERE "b" = ? AND "a" = ?'
    assert library_sql._prefix(first, second).endswith("VALUES ($3, $2)")
    assert not library_sql._prefix(first, second.replace('"t"', '"other"'))
    assert not library_sql._prefix(first, second.replace('"b"', '"other"'))


def test_row_hints_are_cited_and_cache_is_revalidated(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch, '''def save(rows):
    db["entries"].insert_all(rows, pk="code")
''')
    inv = discover(root)
    column = dict(name="code", type="int", line=4)
    access_review.apply(root, inv, [_group("insert_all", 4, [column, dict(name="absent", type="str", line=4)])])
    assert not discover(root)["call_sites"][0]["sql"]
    access_review.apply(root, inv, [_group("insert_all", 4, [column])])
    assert discover(root)["call_sites"][0]["sql"]
    (root / "store.py").write_text((root / "store.py").read_text().replace("code", "other"))
    assert not discover(root)["call_sites"]


def test_asserted_output_can_support_production_row_without_copying_values(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch, '''def save(rows):
    db["entries"].insert_all(rows, alter=True)
''')
    test = root / "test_import.py"
    test.write_text('''def test_imported(db):
    rows = list(db["entries"].rows)
    assert rows == [{"name": "example-only", "count": 4}]
''')
    inv = discover(root)
    access_review.apply(root, inv, [_group("insert_all", 4)])
    row, = [s for s in discover(root)["call_sites"] if s.get("access_method")]
    assert row["sample_source"] == "test_import.py:3"
    assert row["sample_columns"] == {"name": "str", "count": "int"} and row["sql"]
    assert "example-only" not in json.dumps(row)
    test.write_text(test.read_text().replace("entries", "unrelated"))
    assert not next(s for s in discover(root)["call_sites"] if s.get("access_method"))["sql"]


def test_agent_fields_need_key_context_not_incidental_literals(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch, '''def save(payload):
    message = "unrelated"
    row = {k: v for k, v in payload.items() if k in ("label", "code")}
    db["entries"].insert(row, pk="code")
''')
    inv = discover(root)
    columns = [dict(name=k, type="str", line=5) for k in ("label", "code")]
    access_review.apply(root, inv, [_group("insert", 6, columns + [dict(name="unrelated", type="str", line=4)])])
    assert not discover(root)["call_sites"][0]["sql"]
    access_review.apply(root, inv, [_group("insert", 6, columns)])
    assert discover(root)["call_sites"][0]["sample_columns"] == {"label": "str", "code": "str"}
