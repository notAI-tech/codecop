"""Loop members made runnable from their ORM call's translation on the repository's own schema, and the widened paid step
(loopbench.member_text, loopschema.postgres_definition / extend, loopbench.needs_agent / ask_agent / agent_candidate)."""


from codecop import loopbench as L, loopschema, patterns


def _site(sql, resolution="orm", tables=("doc_set",), sid="m1", **kw):
    return {"id": sid, "file": "svc/ds.py", "line": 42, "symbol": "load", "statement": "select", "engine": "postgres", "sql": sql,
            "resolution": resolution, "tables": list(tables), "is_test": False, **kw}


def test_driver_placeholders_and_reserved_table_names():
    sql, _, _ = L.member_text(_site("SELECT type FROM blobs WHERE thread_id = %s AND ns = %(ns)s AND v = %(ns)s AND n LIKE '%s%'",
                                    resolution="literal", tables=["blobs"]), "postgres")
    assert sql == "SELECT type FROM blobs WHERE thread_id = $1 AND ns = $2 AND v = $2 AND n LIKE '%s%'"
    sql, _, _ = L.member_text(_site("SELECT x FROM t WHERE k = :key AND c::text = 'a:b'", resolution="template", tables=["t"]), "postgres")
    assert sql == "SELECT x FROM t WHERE k = $1 AND c::text = 'a:b'"
    sql, _, _ = L.member_text(_site("SELECT user.id, user.username FROM user WHERE user.username = «name»", tables=["user"]), "postgres")
    assert sql == 'SELECT "user".id, "user".username FROM "user" WHERE "user".username = $1'


def _inventory(member_sql, uses=True, verified=True):
    lc = {"hop": 1, "file": "svc/ds.py", "line": 10, "function": "sweep", "form": "for-each", "vars": ["ds"], "kind": "per-item",
          "kind_basis": "iterates a collection", "over": "doc_sets", "source": "parameter", "uses_loop_var": uses, "path": ["load", "sweep"]}
    if not verified:
        lc["verified"] = False
    return {"repo": {"name": "demo"}, "tables": [
        {"name": "doc_set", "engine": "", "primary_key": "id", "columns": [{"name": "id", "type": "UUID"}, {"name": "name", "type": "str"},
                                                                                {"name": "status", "type": "str"}]}],
        "call_sites": [{**_site(member_sql), "loop_context": [lc], "orm": {"library": "sqlalchemy", "operation": "get"}}]}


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


