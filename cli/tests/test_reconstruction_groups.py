from codecop.reconstruction_groups import groups


def site(n, **overrides):
    return {"id": str(n), "file": "store.py", "line": n, "symbol": "records", "engine": "sqlite", "sink": "db.execute",
            "resolution": "template", "statement": "select", "sql": "SELECT id FROM records WHERE «filters()»", **overrides}


def missing(n, expr="query", **overrides):
    return site(n, resolution="unresolved", statement="unknown", expr=expr, sql=None, sql_hash="", **overrides)


def test_named_builder_across_classes_before_individual_reads(tmp_path):
    a, b = site(1), site(2, file="other.py", symbol="Other.find", sql="SELECT COUNT(*) FROM records WHERE «self.filters()»")
    c, d = site(3, file="sub/store.py"), site(4, engine="postgres")
    rows = [d, c, b, a]
    result = groups({"call_sites": rows}, tmp_path)
    assert result == groups({"call_sites": rows[::-1]}, tmp_path)
    assert result[0] == [b, a] and result[0][0] is b
    assert sorted(len(g) for g in result) == [1, 1, 2]


def test_do_not_spend_budget_on_complete_or_external_queries(tmp_path):
    rows = [site(1, resolution="parameter"), site(2, is_test=True), site(3, role="test"), site(4, file="tests/db.py"),
            site(5, role="migration"), site(6, statement="delete"), site(7, sql="SELECT * FROM records WHERE id = ?"),
            site(8, sql="SELECT * FROM records WHERE id = «value»"), site(9, sql="SELECT count(*) FROM records"),
            missing(10), site(11, writes=["records"]), site(12, statement="ddl"), site(13, role="tooling")]
    assert groups({"call_sites": rows}, tmp_path) == []


def test_unchanged_sql_hash_does_not_combine_distinct_textless_sinks(tmp_path):
    (tmp_path / "store.py").write_text(
        "def counts():\n"
        "    query = (\n"
        "        Query().SELECT('count(*)').FROM('records')\n"
        "    )\n"
        "    db.execute(str(query))\n"
        "def rows(query):\n"
        "    db.execute(str(query))\n"
        "    db.execute(self._query().filter_by(owner=id))\n"
        "    query = 'insert into records select * from backup'\n"
        "    db.execute(query)\n"
        "    user = request.sql\n"
        "    db.execute(user)\n")
    a, b = missing(5, "str(query)", symbol="counts"), missing(8, "self._query().filter_by(owner=id)", symbol="rows")
    rows = [a, missing(7, "str(query)"), b, missing(10), missing(12, "user")]
    assert groups({"call_sites": rows}, tmp_path) == [[a], [b]]


def test_go_builder_rebinding_across_render_and_driver(tmp_path):
    (tmp_path / "store.go").write_text(
        'func list() {\n sb.Select("id")\n query, args := sb.Build()\n query = db.Rebind(query)\n db.Query(query, args...)\n}\n'
        'func write() {\n query, args := sb.Build()\n db.Query(query, args...)\n}\n')
    a, b = missing(5, file="store.go"), missing(9, file="store.go")
    assert groups({"call_sites": [a, b]}, tmp_path) == [[a]]


def test_cli_queries_are_eligible_but_application_reads_come_first(tmp_path):
    a, b = site(1, role="script"), site(2, role="script")
    c = site(3, sql="SELECT * FROM «table»", file="app.py")
    assert groups({"call_sites": [a, b, c]}, tmp_path) == [[c], [a, b]]


def test_skip_missing_and_outside_sources(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    source = tmp_path / "external.py"
    source.write_text("query = select(User)\ndb.execute(query)\n")
    (root / "store.py").symlink_to(source)
    assert groups({"call_sites": [missing(2), missing(3, file="missing.py")]}, root) == []


def test_borrowed_rust_builder_requires_local_read(tmp_path):
    (tmp_path / "store.rs").write_text(
        "async fn report() {\n let mut q = Builder::select_from(table);\n let q = q.sql()?;\n sqlx::query(&q);\n}\n"
        "pub(crate) async fn forward(q: String) {\n sqlx::query(&q);\n}\n"
        "async fn save() {\n let q = Builder::insert_into(table);\n sqlx::query(&q);\n}\n")
    sites = [missing(n, "&q", language="rust", file="store.rs", sink="sqlx::query") for n in (4, 7, 11)]
    assert groups({"call_sites": sites}, tmp_path) == [[sites[0]]]
