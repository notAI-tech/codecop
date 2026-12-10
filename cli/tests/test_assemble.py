"""Judged coverage: statements built at run time written out by the agent (`rank --focus assembled`), pieces judged with
their whole statement, what a "nothing to gain" stands on, and engine evidence from a Durable Object's own storage.
Fake agent: no agent CLI, no network."""

import json


from codecop import assemble, blockers, budget, cli, rank
from codecop.agent import AgentResult


def site(sid: str, sql: str, **kw) -> dict:
    base = dict(id=sid, file=f"app/{sid}.ts", line=10, symbol="f", sink="db.query", resolution="template", engine="postgres",
                statement="select", sql=sql, tables=["events"], flags=[], sql_hash=f"h{sid}", is_test=False, known_sink=True,
                kind="call", role="app", parse_ok=True, origins=[{"kind": "http", "name": "GET /e", "file": "r.ts", "line": 1, "hops": 1}],
                origin_count=1)
    return {**base, **kw}


SITES = [site("s1", "SELECT id FROM events WHERE «filters»"),
         site("s2", "SELECT id FROM events WHERE id = $1", resolution="literal"),
         site("s3", "«sql»", resolution="parameter"),
         site("s4", "SELECT count(*) FROM events WHERE tenant = $1", resolution="literal")]
RANK = {"engine": "postgres", "engine_version": "17", "candidates": [], "table_definitions": [], "shortlist": [],
        "rejected": [{"id": "s1", "code": "unresolved_sql", "detail": "filters at run time"},
                     {"id": "s2", "code": "unresolved_sql", "detail": "table not in repo"},
                     {"id": "s3", "code": "unresolved_sql", "detail": "generic executor"},
                     {"id": "s4", "code": "small_table", "detail": "few rows"}]}


class AssembleRunner:
    """Writes s1 out as a candidate with no variant, rejects s2 as a piece of s1."""
    name = "fake"

    def __init__(self):
        self.prompts = []

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        self.prompts.append(prompt)
        cand = {"id": "s1", "title": "events by tenant", "severity": "medium", "confidence": "medium", "causes": [],
                "assumptions": ["assembled: tenant filter, default page"], "baseline_sql": "SELECT id FROM events WHERE tenant = {t:uuid}",
                "params": [{"name": "t", "value": "00000000-0000-0000-0000-000000000001"}], "tables": ["events"], "variants": []}
        return AgentResult(output={"candidates": [cand], "rejected": [{"id": "s2", "code": "duplicate", "detail": "part of s1 builder"}],
                                   "table_definitions": [{"name": "events", "create_sql": "CREATE TABLE events (id uuid, tenant uuid)",
                                                          "inferred": True, "basis": "struct"}]},
                           model="fake-1", cost_usd=0.2, duration_s=1.0, turns=2, usage={})


def test_focus_assembled_labels_what_it_wrote_and_keeps_the_rest_of_the_ranking(tmp_path):
    inv = {"summary": {}, "tables": [], "entry_points": [], "call_sites": SITES}
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "rank.json").write_text(json.dumps(RANK))
    scoped = assemble.restrict(inv, assemble.todo(RANK, inv))
    plan = rank.plan(scoped, "postgres", depth="app", batch_size=8)
    plan.focus = "assembled"
    runner = AssembleRunner()
    result = rank.run_plan(scoped, tmp_path, runner, plan, engine_version="17", out_dir=out, full_inventory=inv)
    assert "## Focus: statements assembled at run time" in runner.prompts[0]
    c = next(c for c in result["candidates"] if c["id"] == "s1")
    assert c["sql_from"] == "agent" and c["assembled"]["choices"] == ["assembled: tenant filter, default page"]
    codes = {r["id"]: r["code"] for r in result["rejected"]}
    assert codes == {"s2": "duplicate", "s3": "unresolved_sql", "s4": "small_table"}, "what the pass did not ask about is kept"
    assert {s["id"]: s.get("focus") for s in result["shortlist"]}["s1"] == "assembled"
    # a different prompt from the plain question: its answers are stored under their own key
    assert rank.rank_prompt_version("postgres", "assembled") != rank.rank_prompt_version("postgres")


def test_budget_knows_the_kind():
    it = budget.item("assembled", "s1", label="app/s1.ts:10")
    assert it["step"] == "assemble" and budget.NEXT_STEP["assembled"] == "ask_agent_to_assemble"
    est = budget.Estimator(budget.agent_settings({}))
    assert est.per_item("assemble")[2] == "prior" and est.per_item("assemble")[0] > est.per_item("rank")[0]
    assert budget.agent_settings({})["items_per_call"]["assemble"] == 6


class Facts:
    def __init__(self, rows):
        self.rows_ = rows

    def tables(self, engine):
        return {k: {"name": k, "rows": v} for k, v in self.rows_.items()}


def test_nothing_to_gain_says_what_it_stands_on():
    s = blockers.settings_of(None)
    small = blockers.catalog_basis("small_table", {"tables": ["public.flags"]}, Facts({"flags": 120}), "postgres", s)
    assert small == {"basis": "catalog", "catalog_max_rows": 120}
    big = blockers.catalog_basis("small_table", {"tables": ["events", "flags"]}, Facts({"flags": 1, "events": 5_000_000}), "postgres", s)
    assert big["basis"] == "agent" and big["disputed"] is True
    assert blockers.catalog_basis("already_cheap", {"tables": ["missing"]}, Facts({}), "postgres", s) == {"basis": "agent"}
    assert blockers.catalog_basis("small_table", {"tables": ["flags"]}, None, "postgres", s) == {"basis": "agent"}
    q = [{"outcome": blockers.outcome("nothing_to_gain", "small_table", "agent", small)},
         {"outcome": blockers.outcome("nothing_to_gain", "small_table", "agent", big)},
         {"outcome": blockers.outcome("nothing_to_gain", "already_cheap_measured", "sandbox")}]
    assert blockers.rollup(q, s)["nothing_to_gain_basis"] == {"measured": 1, "catalog": 1, "agent": 1, "disputed": 1}


def test_the_run_queue_carries_what_an_earlier_rank_could_not_resolve(tmp_path):
    inv = {"schema_version": 1, "repo": {"name": "x"}, "summary": {}, "tables": [], "areas": [], "entry_points": [], "call_sites": SITES,
           "version_evidence": [{"engine": "postgres", "version": "17", "source": "x"}]}
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps(inv))
    (out / "rank.json").write_text(json.dumps({**RANK, "shortlist": [{"id": "s2", "focus": "assembled"}]}))
    cfg = budget.agent_settings({})
    q = cli._agent_queue(tmp_path, out, "postgres", "17", depth="app", include=[], fresh=False, estimator=budget.Estimator(cfg), cfg=cfg)
    got = [it["ref"] for it in q["items"] if it["kind"] == "assembled"]
    assert got == ["s1"], "s2 was answered by the assembled pass already; s3's SQL comes from outside the code"
    p = budget.plan(q["items"], 50.0, budget.Estimator(cfg), concurrency=6, items_per_call=cfg["items_per_call"])
    assert any(k["kind"] == "assembled" for k in p["by_kind"])
    # ask = "flagged" (askflags.leave_out -> set aside): what was measured with nothing flagged is neither asked nor priced
    aside = {"s1": "measured, nothing flagged (B-1)", "s4": "measured, nothing flagged (B-2)"}
    qf = cli._agent_queue(tmp_path, out, "postgres", "17", depth="app", include=[], fresh=False, estimator=budget.Estimator(cfg), cfg=cfg,
                          set_aside=aside)
    left = {it["ref"] for it in qf["items"] if it["kind"] in ("assembled", "statement")}
    assert not left & set(aside) and qf["set_aside"]["codes"].get("sandbox")
    pf = budget.plan(qf["items"], 50.0, budget.Estimator(cfg), concurrency=6, items_per_call=cfg["items_per_call"])
    assert pf["est_high_usd"] < p["est_high_usd"], "the plan prices the flagged order, not every statement"


def test_the_repositorys_sql_functions_are_created_with_the_table_that_needs_them():
    from codecop import definitions
    from codecop.discover import schema
    text = ("CREATE OR REPLACE FUNCTION g.needs(a boolean, n bigint)\nRETURNS boolean LANGUAGE sql IMMUTABLE AS $$\n"
            "    SELECT a IS FALSE OR n > 0;\n$$;\n"
            "CREATE FUNCTION g.on_write() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$;\n")
    found = schema.find_sql_functions("migrations/1.sql", text)
    assert [f["name"] for f in found] == ["g.needs"], "a trigger or a plpgsql body is not what a read calls"
    rank_doc = {"engine": "postgres", "table_definitions": [{"name": "g.entity", "create_sql": "CREATE TABLE g.entity (a boolean, n bigint)"}],
                "candidates": [{"finding": "Q-001", "tables": ["g.entity"], "baseline_sql": "SELECT g.needs(a, n) FROM g.entity", "variants": []},
                               {"finding": "Q-002", "tables": ["g.entity"], "baseline_sql": "SELECT count(*) FROM g.entity WHERE g.needs(a, n)",
                                "variants": []}]}
    done, rep = definitions.complete(rank_doc, {"tables": [], "sql_functions": schema.last_functions(found)})
    script = done["table_definitions"][0]["create_sql"]
    assert script.count("CREATE OR REPLACE FUNCTION g.needs") == 1 and script.index("FUNCTION") < script.index("CREATE TABLE")
    assert rep["functions_added"] == [{"table": "g.entity", "function": "g.needs", "from": "migrations/1.sql:1"}]
    again, _ = definitions.complete(done, {"tables": [], "sql_functions": schema.last_functions(found)})
    assert again["table_definitions"][0]["create_sql"].count("FUNCTION g.needs") == 1, "never added twice"


def test_a_baseline_that_read_no_row_is_never_cheap():
    rec = {"baseline": {"ok": True, "read_rows": 0, "read_bytes": 32768, "result_rows": 1}, "variants": []}
    o = blockers.candidate_outcome("postgres", {"tables": ["t"]}, rec, [], [], {}, {}, blockers.settings_of(None), floors=(131072, 200))
    assert o["state"] == "not_judged" and o["reason"] == "parameters_match_no_rows", "a count over no matching row returns one row"


