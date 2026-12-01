"""Loop members made runnable from their ORM call's translation on the repository's own schema, and the widened paid step
(loopbench.member_text, loopschema.postgres_definition / extend, loopbench.needs_agent / ask_agent / agent_candidate)."""

import ast
import json

from codecop import loopbench as L, loopschema, patterns
from codecop.discover.orm_sqlalchemy import ann_type


def _site(sql, resolution="orm", tables=("doc_set",), sid="m1", **kw):
    return {"id": sid, "file": "svc/ds.py", "line": 42, "symbol": "load", "statement": "select", "engine": "postgres", "sql": sql,
            "resolution": resolution, "tables": list(tables), "is_test": False, **kw}


def test_an_orm_translation_becomes_a_statement_with_parameters():
    sql, notes, why = L.member_text(_site("SELECT ds.id, ds.name FROM doc_set WHERE doc_set.id = «ds_record.id» "
                                          "AND doc_set.status = 'ready' LIMIT «limit»"), "postgres")
    assert why == "" and sql == "SELECT ds.id, ds.name FROM doc_set WHERE doc_set.id = $1 AND doc_set.status = 'ready' LIMIT 50"
    assert any("orm_limit_value" in n for n in notes)
    # a value wrapped in calls is still one value
    sql, _, why = L.member_text(_site("SELECT * FROM job WHERE job.id = «UUID(str(message.id))»", tables=["job"]), "postgres")
    assert why == "" and sql.endswith("job.id = $1")


def test_a_run_time_part_is_not_runnable_by_rule_and_says_which():
    for part in ("«col(Job.status).in_([JobStatus.QUEUED])»", "«optional: flow.user_id = user_id»", "«*conditions»"):
        sql, _, why = L.member_text(_site(f"SELECT * FROM job WHERE job.asset_id = «x» AND {part}", tables=["job"]), "postgres")
        assert sql is None and why.startswith("a part of the statement is only known at run time"), part
    # a table chosen per call is not a value either
    sql, _, why = L.member_text(_site('SELECT a FROM "«table»" WHERE id = $1', resolution="template", tables=["«table»"]), "postgres")
    assert sql is None


def test_driver_placeholders_and_reserved_table_names():
    sql, _, _ = L.member_text(_site("SELECT type FROM blobs WHERE thread_id = %s AND ns = %(ns)s AND v = %(ns)s AND n LIKE '%s%'",
                                    resolution="literal", tables=["blobs"]), "postgres")
    assert sql == "SELECT type FROM blobs WHERE thread_id = $1 AND ns = $2 AND v = $2 AND n LIKE '%s%'"
    sql, _, _ = L.member_text(_site("SELECT x FROM t WHERE k = :key AND c::text = 'a:b'", resolution="template", tables=["t"]), "postgres")
    assert sql == "SELECT x FROM t WHERE k = $1 AND c::text = 'a:b'"
    sql, _, _ = L.member_text(_site("SELECT user.id, user.username FROM user WHERE user.username = «name»", tables=["user"]), "postgres")
    assert sql == 'SELECT "user".id, "user".username FROM "user" WHERE "user".username = $1'


def test_column_types_from_annotations():
    ann = lambda text: ann_type(ast.parse(text, mode="eval").body)       # noqa: E731
    assert ann("Mapped[Optional[int]]") == "int" and ann("UUID") == "UUID" and ann("str | None") == "str"
    assert ann("Mapped[dict[str, Any]]") == "dict" and ann("Mapped['datetime']") == "datetime" and ann("Literal['A']") == "str"


def test_a_postgres_definition_from_the_repository_schema():
    assert [loopschema.pg_type_of(t) for t in ("String NOT NULL", "BigInt", "Uuid", "UUIDstr", "JsonVariant", "String[]", "UtcTimeStamp",
                                                "DateTime", "bool", "Unknown", "")] == \
        ["text", "bigint", "uuid", "uuid", "jsonb", "text[]", "timestamptz", "timestamptz", "boolean", "text", "text"]
    inv = {"tables": [{"name": "LiteLLM_TeamTable", "engine": "", "primary_key": "team_id", "defined_at": ["schema.prisma:3"],
                       "columns": [{"name": "team_id", "type": "String NOT NULL"}, {"name": "organization_id", "type": "String"},
                                   {"name": "spend", "type": "Float NOT NULL"}],
                       "indexes": [{"columns": ["organization_id"], "unique": False}, {"columns": ["team_id"], "primary": True}]}]}
    d = loopschema.postgres_definition(inv, '"LiteLLM_TeamTable"')
    assert d["name"] == "LiteLLM_TeamTable" and d["schema_only"] and d["source"] == "repository"
    assert d["create_sql"] == ('CREATE TABLE "LiteLLM_TeamTable" (\n  "team_id" text PRIMARY KEY,\n  "organization_id" text,\n  "spend" double precision\n);\n'
                               'CREATE INDEX ON "LiteLLM_TeamTable" ("organization_id")')
    prof = loopschema.schema_profile(d, inv, "postgres", loopschema.settings_of(None))
    assert prof["basis"] == "schema only, no agent" and {c["name"]: c["kind"] for c in prof["columns"]}["team_id"] == "unique"
    assert loopschema.postgres_definition({"tables": [{"name": "users", "engine": "", "columns": [{"name": "id", "type": "uuid"}]}]},
                                          "auth.users")["create_sql"].startswith('CREATE SCHEMA IF NOT EXISTS "auth";\nCREATE TABLE "auth"."users"')


def _inventory(member_sql, uses=True, verified=True):
    lc = {"hop": 1, "file": "svc/ds.py", "line": 10, "function": "sweep", "form": "for-each", "vars": ["ds"], "kind": "per-item",
          "kind_basis": "iterates a collection", "over": "doc_sets", "source": "parameter", "uses_loop_var": uses, "path": ["load", "sweep"]}
    if not verified:
        lc["verified"] = False
    return {"repo": {"name": "demo"}, "tables": [
        {"name": "doc_set", "engine": "", "primary_key": "id", "columns": [{"name": "id", "type": "UUID"}, {"name": "name", "type": "str"},
                                                                                {"name": "status", "type": "str"}]}],
        "call_sites": [{**_site(member_sql), "loop_context": [lc], "orm": {"library": "sqlalchemy", "operation": "get"}}]}


def test_extend_builds_the_member_and_its_table_beside_the_ranked_ones():
    inv = _inventory("SELECT doc_set.id, doc_set.name FROM doc_set WHERE doc_set.id = «ds_id»")
    doc = patterns.detect(inv)
    rank = {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "other", "create_sql": "CREATE TABLE other (x int)"}]}
    r2, prof, rep = loopschema.extend(rank, {"tables": [{"name": "other"}]}, doc, inv)
    assert rep["built"] == 1 and rep["tables_added"] == ["doc_set"] and rank["candidates"] == [], "the rank is not changed"
    c = r2["candidates"][0]
    assert c["baseline_sql"].endswith("doc_set.id = {p1:uuid}") and c["built_for"] == "loop_member" and c["schema_only"]
    assert [t["name"] for t in prof["tables"]] == ["other", "doc_set"]
    plan = L.prepare(doc, r2, inv)[0]
    assert plan["key"]["column"] == "id" and plan["variants"][0]["rule"] == "in_list"


def test_the_paid_step_is_asked_for_what_rules_cannot_judge_and_its_statement_is_run_as_the_agents():
    inv = _inventory("SELECT doc_set.id FROM doc_set WHERE «col(KB.id).in_(ids)»")
    doc = patterns.detect(inv)
    r2, _, rep = loopschema.extend({"engine": "postgres", "candidates": [], "table_definitions": []}, None, doc, inv)
    assert rep["built"] == 0 and "only known at run time" in list(rep["not_built"])[0]
    plans = L.prepare(doc, r2, inv)
    ldoc = L.results_doc(doc, plans, [])
    m = ldoc["patterns"][0]["members"][0]
    assert m["outcome"]["reason"] == "loop_member_not_runnable" and m["outcome"]["next_step"] == "ask_agent_for_loop_statement"
    est = L.estimate(ldoc, None, doc)
    assert est["members"] == 1 and est["asks"] == {"statement": 1} and est["calls"] == 1

    class Runner:
        def run(self, text, schema, root, model=None, max_budget_usd=None):
            from codecop.agent import AgentResult
            assert "Never connect to a database" in text and "«col(KB.id).in_(ids)»" in text and "doc_set" in text
            return AgentResult(output={"members": [{"site_id": "m1", "statement": "SELECT doc_set.id FROM doc_set WHERE doc_set.id = {ds:uuid}",
                                                    "key_param": "ds", "tables": ["doc_set"],
                                                    "sql": "SELECT doc_set.id, doc_set.id AS codecop_k FROM doc_set WHERE doc_set.id = ANY({codecop_items:uuid[]})"}]},
                               model="m", cost_usd=0.05)
    got = L.ask_agent(ldoc, doc, r2, None, Runner(), engine="postgres", version="17", inventory=inv, max_budget_usd=1.0)
    assert got["with_statements"] == 1 and got["with_variants"] == 1 and got["cost_usd"] == 0.05
    assert L.estimate(ldoc, None, doc)["members"] == 0, "asked once"
    r3, _, rep = loopschema.extend({"engine": "postgres", "candidates": [], "table_definitions": []}, None, L.with_agent_statements(doc, ldoc),
                                   inv, agent_statements=ldoc["agent_statements"])
    c = r3["candidates"][0]
    assert c["sql_from"] == "agent" and c["finding"].startswith("LA-") and rep["by_agent"] == 1
    plan = L.prepare(doc, r3, inv)[0]
    assert plan["key"]["param"] == "ds" and [v["rule"] for v in plan["variants"]] == ["in_list", "agent"] and plan["sql_from"] == "agent"
    out = L.results_doc(doc, [plan], [])["patterns"][0]["members"][0]
    assert out["sql_from"] == "agent"


def test_a_guessed_path_is_asked_about_and_a_yes_qualifies_said_as_the_agents():
    inv = _inventory("SELECT doc_set.id FROM doc_set WHERE doc_set.id = «ds_id»", uses=None)
    doc = patterns.detect(inv)
    assert L.qualify(doc["patterns"][0]) == (False, "loop_not_traced")
    ldoc = L.results_doc(doc, [], [])
    todo = L.needs_agent(ldoc, doc)
    assert [m["ask"] for _, m in todo] == ["path"]
    fp = doc["patterns"][0]["fingerprint"]
    ldoc["agent_paths"] = {f"{fp}:m1": {"reaches": True, "item_reaches": True, "chain": ["sweep", "load"]}}
    again = L.with_agent_statements(patterns.detect(inv), ldoc)
    assert L.qualify(again["patterns"][0]) == (True, None)
    assert again["patterns"][0]["members"][0]["path_confirmed"]["by"] == "agent"
    # asked about its path, it is not asked again for that; once it qualifies with no batched statement, it is asked for one
    ldoc["agent_asked_sites"] = ["m1:path"]
    assert L.needs_agent(ldoc, again) == []
    r2, _, _ = loopschema.extend({"engine": "postgres", "candidates": [], "table_definitions": []}, None, again, inv)
    ldoc2 = {**L.results_doc(again, L.prepare(again, r2, inv), []), "agent_asked_sites": ["m1:path"]}
    ldoc2["patterns"][0]["members"][0]["outcome"]["reason"] = "loop_variants_not_asked"
    assert [m["ask"] for _, m in L.needs_agent(ldoc2, again)] == ["batch"]
    ldoc["agent_paths"][f"{fp}:m1"]["item_reaches"] = False
    assert L.qualify(L.with_agent_statements(patterns.detect(inv), ldoc)["patterns"][0])[0] is False, "a no stays not traced"


def test_the_pattern_states_the_loop_as_its_best_traced_member_sees_it():
    lc = {"file": "a.py", "line": 10, "function": "f", "form": "for-each", "vars": ["x"], "kind": "per-item", "kind_basis": "iterates a collection",
          "over": "xs", "source": "parameter"}
    sites = [{"id": "g", "file": "b.py", "line": 5, "statement": "select", "engine": "postgres", "sql": "SELECT 1 FROM t WHERE a = «x»", "tables": ["t"],
              "loop_context": [{**lc, "hop": 4, "verified": False, "uses_loop_var": None}]},
             {"id": "v", "file": "c.py", "line": 5, "statement": "select", "engine": "postgres", "sql": "SELECT 1 FROM u WHERE a = «x»", "tables": ["u"],
              "loop_context": [{**lc, "hop": 1, "uses_loop_var": True}]}]
    p = patterns.detect({"repo": {}, "call_sites": sites})["patterns"][0]
    assert p["loops"][0]["verified"] is True and p["loops"][0]["hop"] == 1 and L.qualify(p) == (True, None)
    assert json.dumps(p)  # serializable


def test_one_hop_down_the_parameter_the_loop_passes_its_item_to_is_the_key(tmp_path):
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "ds.py").write_text(
        "async def load(session, user_id, ds_name):\n    return await session.get(...)\n\n\n"
        "async def sweep(session, user, doc_sets):\n" + "\n" * 4 + "    for ds in doc_sets:\n        await load(session, user.id, ds_name=ds.name)\n")
    loop = {"hop": 1, "file": "svc/ds.py", "line": 10, "vars": ["ds"]}
    assert L.passed_params(tmp_path, loop, "svc/ds.py", "load") == {"ds_name"}
    cand = {"baseline_sql": "SELECT id FROM ds WHERE ds.user_id = {p1:uuid} AND ds.name = {p2:text}"}
    site = {"sql": "SELECT id FROM ds WHERE ds.user_id = «user_id» AND ds.name = «ds_name»"}
    key, basis = L.find_key(cand, site, loop, None, "postgres", "", {"ds_name"})
    assert key["column"] == "name" and basis.startswith("the loop passes its item")


def test_a_lazy_load_whose_eager_option_was_assumed_is_guessed_not_traced():
    inv = _inventory("SELECT doc_set.id FROM doc_set WHERE doc_set.id = «rev.ds_id»")
    inv["call_sites"][0]["orm"] = {"library": "sqlalchemy", "operation": "lazy_load", "confidence": "low"}
    p = patterns.detect(inv)["patterns"][0]
    assert p["members"][0]["verified"] is False and p["members"][0]["lazy_load"] == "eager_option_unknown"
    assert "lazy_load_eager_unknown" in p["code"]["guessed_why"] and L.qualify(p) == (False, "loop_not_traced")
    inv["call_sites"][0]["orm"]["confidence"] = "medium"      # the loop's own query has no eager option: read, not assumed
    assert L.qualify(patterns.detect(inv)["patterns"][0]) == (True, None)


def test_a_loop_that_writes_the_table_it_reads_is_not_called_fixed():
    inv = _inventory("SELECT doc_set.id FROM doc_set WHERE doc_set.id = «ds_id»")
    lc = dict(inv["call_sites"][0]["loop_context"][0])
    inv["call_sites"].append({"id": "w1", "file": "svc/ds.py", "line": 44, "statement": "update", "engine": "postgres", "resolution": "orm",
                              "sql": "UPDATE doc_set SET status = «s» WHERE id = «ds_id»", "tables": ["doc_set"],
                              "writes": ["doc_set"], "is_test": False, "loop_context": [lc]})
    doc = patterns.detect(inv)
    p = doc["patterns"][0]
    assert p["loop_writes"] == ["doc_set"]
    plan = {"id": f"{p['id']}.1", "pattern": p["id"], "fingerprint": p["fingerprint"], "site_id": "m1", "tables": ["doc_set"], "variants": [{}]}
    won = {"variants": [{"index": 0, "verdict": "same_rows_reads_no_more"}]}
    m = L.results_doc(doc, [plan], [{**won, "id": plan["id"]}])["patterns"][0]["members"][0]
    assert m["outcome"]["reason"] == "loop_writes_rows_it_reads" and m["outcome"]["state"] == "not_judged"


def test_a_server_call_in_a_loop_is_not_a_read():
    inv = _inventory("SELECT pg_try_advisory_xact_lock(«key»)")
    inv["call_sites"][0]["tables"] = []
    doc = patterns.detect(inv)
    plans = L.prepare(doc, {"engine": "postgres", "candidates": [], "table_definitions": []}, inv)
    assert plans[0]["skip"] == "loop_member_not_a_read"
    ldoc = L.results_doc(doc, plans, [])
    assert L.estimate(ldoc, None, doc)["members"] == 0, "nothing to ask"
