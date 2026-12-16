from codecop import loopschema, sqlite_json
from codecop.engines.sqlite import SqliteSandbox


def test_json_inputs_use_valid_values_in_sandbox():
    d = {"name": "pages", "create_sql": "CREATE TABLE pages(id INTEGER PRIMARY KEY, metadata JSON, fields TEXT, notes TEXT)"}
    sql = """SELECT json_extract(p.metadata, '$.type') FROM pages p, json_each(p.fields) AS item
             WHERE json_extract(item.value, '$.flag') IS NULL"""
    inv = {"call_sites": [{"sql": q, "tables": ["pages"], "engine": "sqlite"} for q in
                         [sql, """UPDATE pages SET metadata = '{"type":"page"}'""", "UPDATE pages SET fields = 'bad'"]]}
    prof = loopschema.schema_profile(d, inv, "sqlite", loopschema.settings_of(None))
    assert sqlite_json.columns(inv, "pages") == {"metadata": False, "fields": True}
    with SqliteSandbox() as db:
        db.create_table(d)
        db.load("pages", db.insert_statements("pages", 100, prof["columns"], db.column_types("pages")))
        assert db.rows(sql)
        assert db.rows("""SELECT count(*) AS n FROM pages WHERE json_extract(metadata, '$.type') = 'page'""")[0]["n"] > 0


def test_do_not_infer_from_unrelated_tables_tests_or_path_arguments():
    inv = {"call_sites": [
        {"tables": ["a", "b"], "sql": "SELECT json_extract(b.doc,a.path) FROM a JOIN b", "engine": "sqlite"},
        {"tables": ["a"], "sql": "SELECT json_extract(a.doc,'$.key') FROM a", "engine": "sqlite", "role": "test"},
        {"tables": ["a", "b"], "sql": "SELECT json_extract(doc,'$.key') FROM a JOIN b", "engine": "sqlite"},
    ]}
    assert sqlite_json.columns(inv, "a") == {}
    assert sqlite_json.columns(inv, "b") == {"doc": False}


def test_reconstructed_sql_reads_valid_arrays_and_a_real_compound_key():
    from codecop import baseline, datagen

    definition = {"name": "items", "create_sql": "CREATE TABLE items(shop TEXT, sku TEXT, photos TEXT, PRIMARY KEY(shop,sku))"}
    common = {"tables": ["items"], "reconstruction": {"representative": True}}
    count = {**common, "finding": "Q-001", "params": {"shop": "blue"},
             "baseline_sql": "SELECT SUM(json_array_length(i.photos)) AS n FROM items i WHERE i.shop = {shop:TEXT}"}
    lookup = {**common, "finding": "Q-002", "params": {"shop": "blue", "sku": "shirt"},
              "baseline_sql": "SELECT sku FROM items WHERE shop = {shop:TEXT} AND sku = {sku:TEXT}"}
    rank = {"candidates": [count, lookup], "table_definitions": [definition]}
    inv = {"call_sites": []}  # no SQL text was available at discovery
    _, prof, _ = baseline.extend(rank, None, inv, "sqlite")
    # A second scan uses the saved profile without adding duplicate fixtures.
    _, again, _ = baseline.extend(rank, prof, inv, "sqlite")
    assert prof == again
    table = prof["tables"][0]
    assert len(table["fixtures"]) == 2
    with SqliteSandbox() as db:
        db.create_table(definition)
        db.load("items", db.insert_statements("items", 1000, table["columns"], db.column_types("items"),
                                               fixtures=table["fixtures"], placed=datagen.place_fixtures([table])))
        assert db.rows(count["baseline_sql"], count["params"])[0]["n"] > 0
        assert db.rows(lookup["baseline_sql"], lookup["params"]) == [{"sku": "shirt"}]


def test_array_length_preserves_explicit_profiles_and_ignores_json_path_column():
    from codecop import baseline

    sql = "SELECT json_array_length(doc, path) FROM items"
    inv = {"call_sites": [{"sql": sql, "tables": ["items"], "engine": "sqlite"}]}
    assert sqlite_json.columns(inv, "items") == {"doc": False}
    candidate = {"finding": "Q-001", "baseline_sql": sql, "tables": ["items"], "reconstruction": {"representative": True}}
    prof = {"tables": [{"name": "items", "columns": [{"name": "doc", "kind": "text"}]}]}
    _, result, _ = baseline.extend({"candidates": [candidate]}, prof, {"call_sites": []}, "sqlite")
    assert result == prof


def test_reconstructed_natural_key_lookup_preserves_table_size():
    from codecop import baseline, datagen

    definition = {"name": "shops", "create_sql": "CREATE TABLE shops(slug TEXT PRIMARY KEY, title TEXT)"}
    lookup = {"finding": "Q-001", "tables": ["shops"], "reconstruction": {"representative": True},
              "params": {"slug": "blue"}, "baseline_sql": "SELECT slug FROM shops WHERE slug = {slug:TEXT}"}
    rank = {"engine": "sqlite", "candidates": [lookup], "table_definitions": [definition]}
    _, prof, _ = baseline.extend(rank, None, {"call_sites": []}, "sqlite")
    table = prof["tables"][0]
    with SqliteSandbox() as db:
        db.create_table(definition)
        db.load("shops", db.insert_statements("shops", 1000, table["columns"], db.column_types("shops"),
                                               fixtures=table["fixtures"], placed=datagen.place_fixtures([table])))
        assert db.rows(lookup["baseline_sql"], lookup["params"]) == [{"slug": "blue"}]
        assert db.rows("SELECT count(*) AS n FROM shops") == [{"n": 1000}]
