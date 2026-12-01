"""Judged coverage: statements built at run time written out by the agent (`rank --focus assembled`), pieces judged with
their whole statement, what a "nothing to gain" stands on, and engine evidence from a Durable Object's own storage.
Fake agent: no agent CLI, no network."""

import json

from typer.testing import CliRunner

from codecop import assemble, blockers, budget, cli, rank, report
from codecop.agent import AgentResult
from codecop.discover.base import receiver_engine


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


def test_todo_takes_what_the_code_can_tell_and_restrict_keeps_every_site_of_a_query():
    inv = {"call_sites": SITES + [site("s5", "SELECT id FROM events WHERE «filters»", sql_hash="hs1", file="app/other.ts")]}
    assert assemble.todo(RANK, inv) == ["s1", "s2"], "SQL from a generic executor's parameter says nothing at the site"
    done = {**RANK, "shortlist": [{"id": "s1", "focus": "assembled"}]}
    assert assemble.todo(done, inv, asked_again=False) == ["s2"], "the queue leaves out what this pass answered"
    assert assemble.todo(done, inv) == ["s1", "s2"], "the command asks again (stored answers cost nothing)"
    kept = assemble.restrict(inv, ["s1"])
    assert sorted(s["id"] for s in kept["call_sites"]) == ["s1", "s5"]


def test_label_says_who_wrote_the_statement():
    filled = assemble.label({"baseline_sql": "SELECT id FROM events WHERE tenant = {t:uuid}", "assumptions": ["assembled: tenant filter only"]},
                            SITES[0])
    assert filled["sql_from"] == "agent" and filled["assembled"]["choices"] == ["assembled: tenant filter only"]
    own = assemble.label({"baseline_sql": "SELECT id FROM events WHERE id = {id:uuid}", "assumptions": []}, SITES[1])
    assert "sql_from" not in own and own["assembled"]["written"] is False, "the code's own text, only the definition was missing"
    piece = site("s6", "SELECT a FROM links GROUP BY a", resolution="literal")
    whole = assemble.label({"baseline_sql": "WITH links AS (SELECT a, b FROM edges WHERE tenant = {t:uuid} AND kind = {k:text} "
                                            "UNION ALL SELECT b, a FROM edges WHERE tenant = {t:uuid}) SELECT a FROM links GROUP BY a"}, piece)
    assert whole["sql_from"] == "agent", "a piece grown into the whole statement it belongs to is the agent's text"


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


def test_rank_focus_assembled_dry_run(tmp_path):
    inv = {"schema_version": 1, "repo": {"name": "x"}, "summary": {}, "tables": [], "areas": [], "entry_points": [], "call_sites": SITES,
           "version_evidence": [{"engine": "postgres", "version": "17", "source": "x"}]}
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps(inv))
    (out / "rank.json").write_text(json.dumps(RANK))
    res = CliRunner().invoke(cli.app, ["rank", str(tmp_path), "--engine", "postgres", "--focus", "assembled", "--dry-run",
                                       "--engine-version", "17"], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    assert "Assembled focus: 2 queries" in res.output and "2 distinct queries" in res.output
    lo, hi = budget.AGENT_DEFAULTS["cost_per_assembled_usd_low"], budget.AGENT_DEFAULTS["cost_per_assembled_usd_high"]
    assert f"${2 * lo:.2f} to ${2 * hi:.2f}" in res.output, "a query written out from its builder is estimated above a rank item"
    assert "## Focus: statements assembled at run time" in (out / "rank_prompt.md").read_text()


def test_budget_knows_the_kind():
    it = budget.item("assembled", "s1", label="app/s1.ts:10")
    assert it["step"] == "assemble" and budget.NEXT_STEP["assembled"] == "ask_agent_to_assemble"
    est = budget.Estimator(budget.agent_settings({}))
    assert est.per_item("assemble")[2] == "prior" and est.per_item("assemble")[0] > est.per_item("rank")[0]
    assert budget.agent_settings({})["items_per_call"]["assemble"] == 6


def test_a_piece_is_judged_with_its_whole_statement():
    whole = {"id": "s1", "finding": "Q-001", "outcome": blockers.outcome("not_judged", "sandbox_could_not_run", "sandbox")}
    piece = {"id": "s2", "code": "duplicate", "detail": "part of s1 builder"}
    piece["outcome"] = blockers.rejection_outcome(piece, None, blockers.settings_of(None))
    queries = [whole, {"id": "s2", "finding": None, "outcome": piece["outcome"]}]
    report._part_of(queries, [piece])
    assert piece["outcome"]["state"] == "not_judged" and piece["outcome"]["reason"] == "sandbox_could_not_run"
    assert piece["outcome"]["evidence"]["part_of"] == "Q-001"
    judged = {"id": "s1", "finding": "Q-001", "outcome": blockers.outcome("fixed", "verified", "sandbox")}
    other = {"id": "s2", "code": "duplicate", "detail": "part of Q-001"}
    other["outcome"] = blockers.rejection_outcome(other, None, blockers.settings_of(None))
    report._part_of([judged], [other])
    assert other["outcome"]["state"] == "nothing_to_gain" and other["outcome"]["reason"] == "same_as_another"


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


def test_a_durable_objects_own_storage_is_sqlite():
    assert receiver_engine("this.ctx.storage.sql.exec") == "sqlite"
    assert receiver_engine("state.storage.sql.exec") == "sqlite"
    assert receiver_engine("this.pgPool.query") == "postgres"
    assert receiver_engine("storage.sqlx.exec") == ""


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


def test_a_candidate_added_after_its_table_was_described_gets_rows_with_its_values():
    from codecop import profile
    prof = {"tables": [{"name": "agg.runs", "columns": [{"name": "tenant_id", "kind": "key", "content": "uuid"},
                                                        {"name": "started_at", "kind": "timestamp"}],
                        "fixtures": [{"id": "Q-001", "share": 0.02, "values": [{"column": "tenant_id", "value": "t-a"}]}]},
                       {"name": "other.runs", "columns": [{"name": "tenant_id", "kind": "key"}], "fixtures": []},
                       {"name": "users", "columns": [{"name": "id", "kind": "unique"}], "fixtures": []}]}
    defs = [{"name": "agg.runs", "create_sql": "CREATE TABLE agg.runs (tenant_id text, n int, started_at timestamptz, u uuid)"},
            {"name": "users", "create_sql": "CREATE TABLE users (id uuid, org text)"}]
    cands = [{"finding": "Q-001", "tables": ["agg.runs"], "baseline_sql": "SELECT 1 FROM agg.runs WHERE tenant_id = {t:text}", "params": {"t": "t-a"}},
             {"finding": "Q-002", "tables": ["agg.runs"], "params": {"t": "tenant-1", "s": "2026-11-01", "n": "x", "u": "not-a-uuid"},
              "baseline_sql": "SELECT count(*) FROM agg.runs r WHERE r.tenant_id = {t:text} AND started_at >= {s:timestamptz} "
                              "AND n = {n:int} AND u = {u:uuid}"},
             {"finding": "Q-003", "tables": ["users", "runs"], "params": {"o": "{acme,beta}"},
              "baseline_sql": "SELECT id FROM users WHERE org = ANY({o:text[]})"}]
    added = profile.rule_fixtures(prof, {"candidates": cands, "table_definitions": defs})
    assert added == [{"table": "agg.runs", "finding": "Q-002", "columns": ["tenant_id"]},
                     {"table": "users", "finding": "Q-003", "columns": ["org"]}]
    runs = prof["tables"][0]["fixtures"]
    assert len(runs) == 2 and runs[1]["values"] == [{"column": "tenant_id", "value": "tenant-1"}] and runs[1]["share"] == 0.02, \
        "the agent's own fixture stays; the time, the number and the uuid that do not fit get no value"
    assert prof["tables"][2]["fixtures"][0]["values"] == [{"column": "org", "value": "acme"}]
    assert not prof["tables"][1]["fixtures"], "a bare name never lands on a table of that name in another schema"


def test_a_schema_change_whose_sql_is_a_placeholder_runs_the_baseline():
    cand = {"baseline_sql": "SELECT a FROM t WHERE b = {b:int}",
            "variants": [{"kind": "index", "sql": "SAME_AS_BASELINE", "setup_sql": ["CREATE INDEX codecop_b ON t (b)"]},
                         {"kind": "rewrite", "sql": "SELECT a FROM t WHERE b = {b:int} LIMIT 1"},
                         {"kind": "index", "sql": "  -- the baseline\nSELECT a FROM t WHERE b = {b:int}"}]}
    got = rank._variants_runnable(cand)
    assert got[0]["sql"] == cand["baseline_sql"] and got[0]["sql_from_baseline"] is True
    assert got[1] == cand["variants"][1] and got[2] == cand["variants"][2]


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


def test_names_a_set_returning_function_defines_are_not_table_columns():
    from codecop import definitions
    sure, either = definitions.columns_read(
        "SELECT value, domain FROM u CROSS JOIN LATERAL jsonb_array_elements_text(u.facts -> 'd') AS domain "
        "WHERE EXISTS (SELECT 1 FROM unnest(u.ids) AS item(value) WHERE value <> '')", "postgres")
    assert not any("value" in cols or "domain" in cols for cols in either.values())


def test_a_baseline_that_read_no_row_is_never_cheap():
    rec = {"baseline": {"ok": True, "read_rows": 0, "read_bytes": 32768, "result_rows": 1}, "variants": []}
    o = blockers.candidate_outcome("postgres", {"tables": ["t"]}, rec, [], [], {}, {}, blockers.settings_of(None), floors=(131072, 200))
    assert o["state"] == "not_judged" and o["reason"] == "parameters_match_no_rows", "a count over no matching row returns one row"


def test_prose_from_the_assembled_pass_is_still_built_at_run_time(tmp_path):
    class Lazy(AssembleRunner):
        def run(self, prompt, schema, cwd, **kw):
            res = super().run(prompt, schema, cwd, **kw)
            res.output["candidates"] = []
            res.output["rejected"] = [{"id": "s1", "code": "other", "detail": "too large to assemble in this pass"},
                                      {"id": "s2", "code": "small_table", "detail": "few rows"}]
            return res
    inv = {"summary": {}, "tables": [], "entry_points": [], "call_sites": SITES}
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "rank.json").write_text(json.dumps(RANK))
    scoped = assemble.restrict(inv, assemble.todo(RANK, inv))
    plan = rank.plan(scoped, "postgres", depth="app")
    plan.focus = "assembled"
    result = rank.run_plan(scoped, tmp_path, Lazy(), plan, engine_version="17", out_dir=out, full_inventory=inv)
    r = {x["id"]: x for x in result["rejected"]}
    assert r["s1"]["code"] == "unresolved_sql" and r["s1"]["agent_code"] == "other", "never nothing to gain on prose"
    assert r["s2"]["code"] == "small_table"
