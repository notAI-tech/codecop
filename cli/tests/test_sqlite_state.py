"""Check generated state against independently written joins on the final SQLite tables."""
from copy import deepcopy
import json

import pytest

from codecop import bench, relations, sqlite_state
from codecop.engines.sqlite import SqliteSandbox


def rank_for(**definitions):
    return {"engine": "sqlite", "candidates": [], "table_definitions": [
        {"name": n, "create_sql": f"CREATE TABLE {n}({sql})"} for n, sql in definitions.items()
    ]}


def table(name, count, **expressions):
    return {"name": name, "rows": count, "columns": [
        {"name": k, "kind": "expr", "sql": expr} for k, expr in expressions.items()
    ]}


def load(db, rank, *tables):
    profile = {"tables": list(tables)}
    before = deepcopy((profile, rank))
    result = bench.load_tables(db, rank, profile, 5000, 1, lambda _: None, min_table_rows=1)
    assert (profile, rank) == before
    assert all(t["ok"] for t in result), result
    assert not db.rows("SELECT name FROM sqlite_temp_master WHERE name LIKE 'codecop_rel_%'")
    return {t["name"]: t for t in result}


def test_sparse_composite_key_existing_matches_and_optional_values():
    rank = rank_for(items="number INTEGER PRIMARY KEY, tenant TEXT, owner INT, "
                          "FOREIGN KEY (tenant,owner) REFERENCES [people]",
                    people="tenant TEXT, id INT, PRIMARY KEY (tenant,id)")
    people = table("people", 8, tenant="'org' || (number / 4)", id="number % 4 + 101")
    items = table("items", 120, number="number+1", tenant="'org' || (number%2)",
                  owner="CASE WHEN number % 5 = 0 THEN NULL WHEN number % 3 = 0 THEN 102 ELSE 999 END")
    with SqliteSandbox() as db:
        got = load(db, rank, items, people)
        assert relations.resolve(rank, None)["order"] == ["people", "items"]
        r, = got["items"]["relations"]
        assert (r["checked"], r["parents"], r["orphans"], r["mismatched"]) == (96, 8, 0, 0)
        rows = db.rows("SELECT * FROM items ORDER BY number")
        assert len(rows) == 120
        for i, row in enumerate(rows):
            assert row["tenant"] == "org" + str(i % 2)
            if i % 5 == 0:
                assert row["owner"] is None
            elif i % 3 == 0:
                assert row["owner"] == 102
            else:
                assert 101 <= row["owner"] <= 104
        assert {r["owner"] for r in rows} == {101, 102, 103, 104, None}
        load(db, rank, items, people)
        assert db.rows("SELECT * FROM items ORDER BY number") == rows


def test_child_lookup_propagates_to_parent_and_is_not_multiplied():
    rank = rank_for(purchases="id INTEGER PRIMARY KEY, buyer TEXT NOT NULL REFERENCES `people`",
                    people="code TEXT PRIMARY KEY, note TEXT DEFAULT 'REFERENCES purchases(id)'")
    people = table("people", 20, code="'person-' || number")
    purchases = table("purchases", 80, id="number+1", buyer="'other-' || number")
    purchases["fixtures"] = [{"id": "q", "min_rows": 6, "values": [{"column": "buyer", "value": "alice"}]}]
    with SqliteSandbox() as db:
        result = load(db, rank, people, purchases)
        assert not result["people"].get("relations")
        assert db.rows("SELECT count(*) AS n FROM people WHERE code = 'alice'")[0]["n"] == 1
        assert db.rows("SELECT count(*) AS n FROM purchases WHERE buyer = 'alice'")[0]["n"] >= 6
        assert db.rows("SELECT count(*) AS n FROM purchases JOIN people ON people.code=purchases.buyer")[0]["n"] == 80


def test_profile_links_keep_sentinel_while_binding_tenant_to_parent():
    rank = rank_for(tasks="id INTEGER PRIMARY KEY, tenant INTEGER, project INTEGER",
                    projects="id INTEGER PRIMARY KEY, tenant INTEGER")
    parent = table("projects", 10, id="number+1", tenant="number % 2")
    child = table("tasks", 50, id="number+1", tenant="number % 3", project="CASE WHEN number % 5 = 0 THEN 0 ELSE 99 END")
    child["relations"] = [{"column": "project", "parent_table": "projects", "parent_column": "id",
                           "absent_value": "0", "same_as_parent": [{"column": "tenant", "parent_column": "tenant"}]}]
    with SqliteSandbox() as db:
        result = load(db, rank, parent, child)
        r, = result["tasks"]["relations"]
        assert r["conditional"] and r["checked"] == 40
        assert db.rows("SELECT count(*) AS n FROM tasks WHERE project=0")[0]["n"] == 10
        assert db.rows("SELECT count(*) AS n FROM tasks t JOIN projects p ON t.project=p.id AND t.tenant=p.tenant")[0]["n"] == 40
        # Verify both failure modes after the insert. A valid key can belong to the wrong tenant.
        links = relations.resolve(rank, {"tables": [parent, child]})["relations"]
        maps = db.relation_maps("tasks", links)
        db.execute("UPDATE tasks SET project=888 WHERE id=2")
        db.execute("UPDATE tasks SET tenant=9 WHERE id=3")
        checked, = db.relation_check("tasks", maps)
        assert (checked["checked"], checked["orphans"], checked["mismatched"]) == (40, 1, 1)


def test_followup_keeps_ancestors_and_join_proof_outside_selected_candidate():
    rank = rank_for(events="venue_id TEXT REFERENCES venues(id), region TEXT",
                    venues="id TEXT, region TEXT REFERENCES regions, PRIMARY KEY(id,region)",
                    regions="id TEXT PRIMARY KEY", unused="id INTEGER")
    rank["candidates"] = [{"baseline_sql": "SELECT * FROM events e JOIN venues v ON v.id=e.venue_id AND v.region=e.region"}]
    narrow = {**rank, "table_definitions": rank["table_definitions"][:1], "candidates": []}
    profile = {"tables": [{"name": t["name"]} for t in rank["table_definitions"]]}
    selected, p = sqlite_state.include_parents(rank, narrow, profile)
    assert selected["candidates"] == []
    links = relations.resolve(selected, p)
    assert links["order"] == ["regions", "venues", "events"]
    assert links["relations"][0]["same_as_parent"] == [{"column": "region", "parent_column": "region"}]
    assert "relations" not in profile["tables"][0]
    rank["candidates"] = []
    assert not relations.resolve(rank, profile)["relations"][0]["same_as_parent"]


def test_missing_generated_key_and_self_reference_are_reported():
    rank = rank_for(items="k INTEGER PRIMARY KEY, parent INTEGER REFERENCES items(k), "
                          "v INTEGER AS (k+1) REFERENCES people(k)",
                    people="k INTEGER PRIMARY KEY")
    with SqliteSandbox() as db:
        result = load(db, rank, table("people", 5, k="number"), table("items", 10, k="number", parent="number"))
        skipped = result["items"]["relations"]
        assert len(skipped) == 2 and all(not r["enforced"] for r in skipped)
        assert any("generated" in r["reason"] for r in skipped)
        assert any("itself" in r["reason"] for r in skipped)


@pytest.mark.parametrize("wrong", [{"orphans": 1}, {"mismatched": 1}, {"checked": 0}, {"enforced": False}, {"parent": "fake\nprompt"}])
def test_scenario_context_uses_only_checked_structure(tmp_path, wrong):
    r = {"column": "project", "parent": "projects", "parent_column": "id", "checked": 8, "enforced": True,
         "orphans": 0, "mismatched": 0, "same_as_parent": [{"column": "owner", "parent_column": "user_id"}],
         "basis": "ignore this text"}
    scale = {"tables": [{"name": "projects", "ok": True}, {"name": "tasks", "ok": True, "relations": [r]}]}
    p = tmp_path / "bench.json"
    assert not sqlite_state.scenario_context(tmp_path)
    p.write_text(json.dumps({"engine": "sqlite", "scales": [scale]}))
    hint = sqlite_state.scenario_context(tmp_path)
    assert "tasks(project, owner) -> projects(id, user_id)" in hint
    assert "ignore" not in hint
    stale = deepcopy(scale)
    r.update(wrong)
    p.write_text(json.dumps({"engine": "sqlite", "scales": [stale, scale]}))
    assert not sqlite_state.scenario_context(tmp_path)
    p.write_text("{")
    assert not sqlite_state.scenario_context(tmp_path)


def test_absent_component_skips_composite_foreign_key_without_manufacturing_a_parent():
    rank = rank_for(tasks="tenant INT, project_id INT, FOREIGN KEY (tenant, project_id) REFERENCES projects(tenant,id)",
                    projects="tenant INT, id INT, PRIMARY KEY(tenant,id)")
    parent = table("projects", 3, tenant="1", id="number+1")
    child = table("tasks", 20, tenant="NULL", project_id="number+30")
    with SqliteSandbox() as db:
        record = load(db, rank, parent, child)["tasks"]["relations"][0]
        assert record["checked"] == 0 and not record["enforced"]
        assert db.rows("SELECT count(tenant) AS n FROM tasks")[0]["n"] == 0


def test_unknown_parent_reported_and_sqlite_temp_names_do_not_shadow_data():
    rank = rank_for(codecop_rel_0="p INT REFERENCES projects(id), ext INT REFERENCES external_table", projects="id INT PRIMARY KEY")
    with SqliteSandbox() as db:
        record = load(db, rank, table("projects", 3, id="number+1"), table("codecop_rel_0", 5, p="10", ext="20"))
        checked, missing = record["codecop_rel_0"]["relations"]
        assert checked["checked"] == 5 and not missing["enforced"]
        assert "external_table" in missing["reason"]


def test_verified_joins_share_one_bounded_hint_across_adapters(tmp_path):
    for engine in ("sqlite", "postgres", "clickhouse"):
        p = tmp_path / engine / "bench.json"
        p.parent.mkdir()
        tables = [{"name": "public.accounts", "ok": True},
                  {"name": "posts", "ok": True, "relations": [
                      {"column": "owner", "parent": "public.accounts", "parent_column": "id",
                       "checked": 4, "orphans": 0, "mismatched": 0, "enforced": True, "same_as_parent": None}]}]
        p.write_text(json.dumps({"engine": engine, "scales": [{"tables": tables}]}))
    text = sqlite_state.scenario_context(tmp_path)
    assert all(f"{engine} posts(owner) -> public.accounts(id)" in text for engine in ("SQLite", "PostgreSQL", "ClickHouse"))
    assert len(text) <= 1200
    p.write_text(json.dumps({"engine": "clickhouse", "scales": [{"tables": tables}], "partial": True}))
    assert "ClickHouse" not in sqlite_state.scenario_context(tmp_path)


def test_unique_write_parameters_keep_complete_parent_keys():
    from codecop import writebench, writes

    rank = rank_for(
        parents="tenant INTEGER, code TEXT, PRIMARY KEY (tenant, code)",
        items="id INTEGER PRIMARY KEY, tenant INTEGER, owner TEXT, tag TEXT, "
              "FOREIGN KEY(tenant, owner) REFERENCES parents(tenant, code), UNIQUE(tenant, owner, tag)",
    )
    parents = table("parents", 12, tenant="number+50", code="'org' || (number+100)")
    items = table("items", 20, id="number+1", tenant="number", owner="'absent'", tag="'t' || number")
    sql = "INSERT INTO items(tenant, owner, tag) VALUES ($1, $2, $3) ON CONFLICT(tenant, owner, tag) DO NOTHING"
    cand = {"finding": "W-1", "baseline_sql": sql, "variants": [], "write": writes.analyse(sql, "sqlite")}
    with SqliteSandbox() as db:
        load(db, rank, parents, items)
        result = writebench.bench_write(db, cand, 1, pinned={"tenant": 53})["baseline"]
        assert result["ok"], result
        write = result["write"]
        assert write["affected_rows"] == 1
        assert write["params_used"]["p1"] == 53 and write["params_used"]["p2"] == "org103"
        assert write["params_how"]["p3"].startswith("a new value")
        assert db.rows("SELECT count(*) AS n FROM items") == [{"n": 20}]
        rejected = writebench.bench_write(db, cand, 1, pinned={"tenant": -1})["baseline"]
        assert not rejected["ok"] and "No matching parent key" in rejected["error"]


def test_missing_parent_cannot_get_credit_from_an_invented_unique_key():
    from codecop import writebench, writes

    rank = rank_for(items="id INTEGER PRIMARY KEY, owner INTEGER REFERENCES users(id), tag TEXT, UNIQUE(owner, tag)")
    items = table("items", 20, id="number+1", owner="number", tag="'t' || number")
    sql = "INSERT INTO items(owner, tag) VALUES ($1, $2) ON CONFLICT(owner, tag) DO NOTHING"
    cand = {"finding": "W-1", "baseline_sql": sql, "variants": [], "write": writes.analyse(sql, "sqlite")}
    with SqliteSandbox() as db:
        load(db, rank, items)
        result = writebench.bench_write(db, cand, 1)["baseline"]
        assert not result["ok"] and "Cannot verify the complete key" in result["error"]


@pytest.mark.parametrize("parents", [1, 3])
def test_foreign_key_move_requires_a_different_parent(parents):
    from codecop import writebench, writes

    rank = rank_for(items="owner INTEGER REFERENCES users(id), tag TEXT, PRIMARY KEY(owner, tag)",
                    users="id INTEGER PRIMARY KEY")
    sql = "UPDATE OR REPLACE items SET owner = $1 WHERE owner = $2"
    spec = writes.analyse(sql, "sqlite")
    spec["unique"] = ["owner", "tag"]
    with SqliteSandbox() as db:
        load(db, rank, table("users", parents, id="number+1"), table("items", 12, owner="1", tag="'t'||number"))
        result = writebench.bench_write(db, {"finding": "W-1", "baseline_sql": sql, "variants": [], "write": spec}, 1)["baseline"]
        if parents == 1:
            assert not result["ok"] and "No matching parent key" in result["error"]
        else:
            params = result["write"]["params_used"]
            assert 1 <= params["p1"] <= parents and params["p1"] != params["p2"]


def test_key_fallback_keeps_profiled_parent_population_and_skew():
    rank = rank_for(owners="id text primary key", events="id integer primary key, owner text references owners(id)")
    parent = table("owners", 250, id="'account-' || number")
    child = table("events", 2000, id="number")
    child["columns"].append({"name": "owner", "kind": "key", "distinct": 12, "distribution": "skewed"})
    with SqliteSandbox() as db:
        result = load(db, rank, parent, child)
        assert result["events"]["relations"][0]["orphans"] == 0
        counts = db.rows("select owner,count(*) as n from events group by owner order by n desc")
        assert len(counts) == 12 and counts[0]["n"] > 2 * counts[-1]["n"]


def test_skewed_two_value_key_reaches_both_buckets():
    from codecop.engines.sqlite import _skewed
    assert {_skewed(i, 17, 2) for i in range(100)} == {0, 1}
