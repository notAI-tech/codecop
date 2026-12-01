"""Call patterns: loops, repeats and polls as candidates with evidence (codecop/patterns.py). Each kind with a positive and a
negative case, the measured side with a pulled workload, the identity, and where the result lands (file, report, hand-off,
bundle, schema)."""

import json
from pathlib import Path

from typer.testing import CliRunner

from codecop import cli, client, patterns as P, patterns_view as V

ROOT = Path(__file__).parents[2]


def loop(**kw) -> dict:
    out = {"hop": 0, "file": "app/jobs.py", "line": 10, "function": "run", "form": "for-each", "vars": ["item"], "kind": "per-item",
           "kind_basis": "iterates a collection", "over": "items", "source": "parameter", "uses_loop_var": True}
    out.update(kw)
    return out


def site(sid: str, line: int, loops: list[dict], statement: str = "select", **kw) -> dict:
    out = {"id": sid, "file": "app/jobs.py", "line": line, "symbol": "run", "statement": statement, "tables": ["orders"],
           "sql": "SELECT * FROM orders WHERE id = ?", "is_test": False, "role": "app", "loop_context": loops,
           "origins": [{"kind": "http", "name": "GET /orders", "file": "app/api.py", "line": 3}]}
    out.update(kw)
    return out


def inv(*sites) -> dict:
    return {"generated_at": "2026-11-28T00:00:00+00:00", "repo": {"name": "demo", "commit": "abc1234", "branch": "main"},
            "summary": {"sites": len(sites), "files_scanned": 1}, "tables": [], "call_sites": list(sites)}


def kinds(data: dict) -> list[str]:
    return [p["kind"] for p in data["patterns"]]


DRIVER = site("drv", 9, [], symbol="run")


# --------------------------------------------------------------------------- static kinds

def test_query_per_row_of_another_query_is_n_plus_one():
    lp = loop(source="query", driver={"site_ids": ["drv"], "hops": 0}, over="rows")
    data = P.detect(inv(DRIVER, site("s1", 12, [lp])))
    [p] = data["patterns"]
    assert p["kind"] == "n_plus_one" and p["driver"]["site_ids"] == ["drv"] and p["driver"]["line"] == 9
    assert p["code"]["evidence"] == "verified" and p["confidence"] == "code_only" and p["confidence_notes"] == ["no_workload"]
    assert {c["proof"] for c in p["changes"]} == {"data_side_verifiable"} and "batched_query_not_benchmarked" in p["unknowns"]
    assert p["members"][0]["depends_on_loop_var"] is True and p["id"] == "P-001"


def test_the_driver_itself_and_a_query_in_the_loop_header_are_not_members():
    lp = loop(source="query", driver={"site_ids": ["drv"]}, line=9)
    data = P.detect(inv(site("drv", 9, [lp])))
    assert data["patterns"] == []
    data = P.detect(inv(site("x", 10, [loop(line=10)])))     # the query is the loop's own header line
    assert data["patterns"] == []


def test_query_per_item_of_a_list_built_in_code_is_per_item_not_n_plus_one():
    data = P.detect(inv(site("s1", 12, [loop(source="parameter")])))
    assert kinds(data) == ["per_item"]
    assert data["patterns"][0]["driver"] is None


def test_a_long_literal_list_is_per_item_and_a_short_one_is_set_aside():
    long_ = P.detect(inv(site("s1", 12, [loop(kind="fixed", count=40, source="literal")])))
    short = P.detect(inv(site("s1", 12, [loop(kind="fixed", count=3, source="literal")])))
    assert kinds(long_) == ["per_item"] and long_["patterns"][0]["loops"][0]["bound"] == 40
    assert short["patterns"] == [] and short["summary"]["set_aside"]["small_fixed_list"] == {"loops": 1, "sites": 1}
    custom = P.detect(inv(site("s1", 12, [loop(kind="fixed", count=3, source="literal")])), {"fixed_min_items": 2})
    assert kinds(custom) == ["per_item"], "the threshold is a setting"


def test_a_loop_that_already_batches_is_set_aside():
    data = P.detect(inv(site("s1", 12, [loop(kind="chunk", kind_basis="steps by more than one", vars=["start"])])))
    assert data["patterns"] == [] and data["summary"]["set_aside"]["already_batches"]["loops"] == 1


def test_same_query_every_turn():
    data = P.detect(inv(site("s1", 12, [loop(uses_loop_var=False)])))
    [p] = data["patterns"]
    assert p["kind"] == "same_input" and p["changes"][0] == {"change": "move_out_of_loop", "touches": "code", "proof": "evidence_only"}
    assert p["members"][0]["depends_on_loop_var"] is False


def test_same_input_is_set_aside_when_the_loop_writes_or_the_relation_is_loaded_once():
    lp = loop(uses_loop_var=False)
    writes = P.detect(inv(site("s1", 12, [lp]), site("w1", 13, [lp], statement="update")))
    assert writes["patterns"] == [] and writes["summary"]["set_aside"]["loop_writes"]["sites"] == 1
    lazy = P.detect(inv(site("s1", 12, [lp], orm={"library": "django", "operation": "lazy_load"})))
    assert lazy["patterns"] == [] and "loaded_once_per_instance" in lazy["summary"]["set_aside"]


def test_same_input_reads_the_loop_from_the_source_when_it_is_there(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "jobs.go").write_text(
        "package app\n\nfunc run() {\n"                                  # 1-3
        "\tfor _, rule := range rules {\n"                              # 4
        "\t\tswitch rule {\n"                                           # 5
        "\t\tcase pubkey:\n"                                            # 6
        "\t\t\tok, err := userHasPubkeys(ctx, u.ID)\n"                  # 7
        "\t\t}\n\t}\n"
        "\tfor _, x := range xs {\n"                                    # 10
        "\t\tcount, err := countAll(ctx)\n"                             # 11
        "\t\t_ = count\n\t}\n}\n")
    guarded = loop(file="app/jobs.go", line=4, vars=["rule"], uses_loop_var=False)
    plain = loop(file="app/jobs.go", line=10, vars=["x"], uses_loop_var=False)
    data = P.detect(inv(site("g", 7, [guarded], file="app/jobs.go"), site("p", 11, [plain], file="app/jobs.go")), root=tmp_path)
    assert kinds(data) == ["same_input"] and data["patterns"][0]["loops"][0]["line"] == 10
    assert data["summary"]["set_aside"]["guarded_by_loop_variable"]["sites"] == 1
    # without the repository nothing is refined: both stay candidates
    assert kinds(P.detect(inv(site("g", 7, [guarded], file="app/jobs.go"), site("p", 11, [plain], file="app/jobs.go")))) == ["same_input"] * 2


def test_poll_is_reported_apart_and_a_retry_is_not_a_poll(tmp_path):
    poll = loop(kind="retry-poll", kind_basis="waits between passes", form="infinite", vars=[], uses_loop_var=False)
    data = P.detect(inv(site("s1", 12, [poll])))
    assert kinds(data) == ["poll"] and data["patterns"][0]["kind"] != "n_plus_one"
    assert {c["proof"] for c in data["patterns"][0]["changes"]} == {"data_side_verifiable", "trade_off"}
    retry = loop(kind="retry-poll", kind_basis="named as a retry", form="counted")
    assert P.detect(inv(site("s1", 12, [retry])))["summary"]["set_aside"]["retry"]["loops"] == 1
    # a wrapper that loops around a method of the same name retries it
    wrap = dict(poll, hop=1, function="(*RetryLayer).Get", path=["(*SqlStore).Get", "(*RetryLayer).Get"])
    assert P.detect(inv(site("s1", 12, [wrap])))["patterns"] == []
    # read from the source: the loop's words decide
    (tmp_path / "w.go").write_text("func a() {\n\tfor {\n\t\ttries++\n\t\tq()\n\t\ttime.Sleep(d)\n\t}\n}\n"
                                   "func b() {\n\tfor {\n\t\tdone, err := work()\n\t\tif done {\n\t\t\tbreak\n\t\t}\n\t\ttime.Sleep(d)\n\t}\n}\n"
                                   "func c() {\n\tfor {\n\t\tselect {\n\t\tcase job := <-jobs:\n\t\t\tdo(job)\n\t\t}\n\t}\n}\n"
                                   "func d() {\n\tfor {\n\t\tselect {\n\t\tcase <-ctx.Done():\n\t\t\treturn\n\t\tcase <-ticker.C:\n\t\t\tq()\n\t\t}\n\t}\n}\n")
    at = lambda line: dict(poll, file="w.go", line=line)  # noqa: E731
    got = P.detect(inv(site("a", 4, [at(2)], file="w.go"), site("b", 10, [at(9)], file="w.go"),
                       site("c", 21, [at(18)], file="w.go"), site("d", 31, [at(26)], file="w.go")), root=tmp_path)
    assert kinds(got) == ["poll"] and got["patterns"][0]["loops"][0]["line"] == 26
    assert {k for k in got["summary"]["set_aside"]} == {"retry", "leaves_when_done", "long_running"}


def test_fan_out_needs_the_time_steps_on_the_same_call_path():
    outer = loop(hop=2, function="Worker.runEverything", file="svc.go", line=170, path=["fetch", "handleBatch", "Worker.runEverything"],
                 source="query", driver={"site_ids": ["drv"]}, vars=["tenant"])
    steps = loop(hop=1, function="handleBatch", file="svc.go", line=320, kind="time-window", kind_basis="steps through time",
                 path=["fetch", "handleBatch"], vars=["bucket"], count=4)
    data = P.detect(inv(DRIVER, site("s1", 40, [outer, steps], file="src.go", symbol="fetch")))
    [p] = [p for p in data["patterns"] if p["loops"][0]["line"] == 170]
    assert p["kind"] == "fan_out" and [lp["line"] for lp in p["loops"]] == [170, 320] and p["loops"][1]["bound"] == 4
    elsewhere = dict(steps, path=["fetch", "other"], function="other")
    data = P.detect(inv(DRIVER, site("s1", 40, [outer, elsewhere], file="src.go", symbol="fetch")))
    assert [p["kind"] for p in data["patterns"] if p["loops"][0]["line"] == 170] == ["n_plus_one"]
    assert data["summary"]["set_aside"]["time_steps_only"]["loops"] == 1


def test_guessed_hops_are_said_and_one_off_code_is_set_aside():
    guessed = loop(hop=3, verified=False, uses_loop_var=None, path=["q", "a", "b", "run"])
    [p] = P.detect(inv(site("s1", 12, [guessed])))["patterns"]
    assert p["code"]["evidence"] == "guessed" and set(p["code"]["guessed_why"]) == {"guessed_call", "loop_variable_not_traced"}
    assert p["members"][0]["verified"] is False and p["members"][0]["path"] == ["q", "a", "b", "run"]
    mig = P.detect(inv(site("s1", 12, [loop()], role="migration")))
    assert mig["patterns"] == [] and mig["summary"]["set_aside"]["one_off_code"]["sites"] == 1
    assert kinds(P.detect(inv(site("s1", 12, [loop()], role="migration")), {"one_off_roles": []})) == ["per_item"]


def test_a_test_site_a_write_and_a_loop_beyond_max_hop_are_not_patterns():
    assert P.detect(inv(site("s1", 12, [loop()], is_test=True)))["patterns"] == []
    assert P.detect(inv(site("s1", 12, [loop()], statement="insert")))["patterns"] == []
    far = loop(hop=7)
    assert kinds(P.detect(inv(site("s1", 12, [far])))) == ["per_item"]
    assert P.detect(inv(site("s1", 12, [far])), {"max_hop": 6})["patterns"] == []


def test_the_fingerprint_survives_a_moved_line_and_ignores_members():
    a = P.detect(inv(site("s1", 12, [loop(line=10)])))["patterns"][0]["fingerprint"]
    b = P.detect(inv(site("s1", 32, [loop(line=30)]), site("s2", 33, [loop(line=30)])))["patterns"][0]["fingerprint"]
    c = P.detect(inv(site("s1", 12, [loop(line=10, function="other")])))["patterns"][0]["fingerprint"]
    assert a == b != c and a.startswith("pat_")


# --------------------------------------------------------------------------- measured side

def workload(sites: dict, queries: list[dict], total_bytes: int, total_runs: int = 0, texts=None) -> list[P.Workload]:
    match = {"engines": {"clickhouse": {"window_hours": 9.9, "workload": {"read_bytes": total_bytes, "executions": total_runs},
                                        "sites": sites, "queries": queries}}}
    wl = {"connections": {"clickhouse": {"queries": [{"hash": q["hash"], "kind": "select", "text": (texts or {}).get(q["hash"], "")}
                                                     for q in queries]}}}
    return P.Workload.load(match, wl)


def row(h, runs, read, rows=5.0, **kw) -> dict:
    out = {"match": "exact", "hashes": [h], "executions": runs, "read_bytes": read, "rows_returned_per_run": rows,
           "bytes_read_per_run": read / runs, "no_result_share": 0.1, "share_of_read_bytes": 0.1}
    out.update(kw)
    return out


def shape(h, runs, read, sites=(), rows=5.0, **kw) -> dict:
    out = {"hash": h, "match": "exact" if sites else "none", "site_ids": list(sites), "executions": runs, "read_bytes": read,
           "rows_returned_per_run": rows, "bytes_read_per_run": read / runs, "tables": ["proddb.orders"]}
    out.update(kw)
    return out


def test_n_plus_one_measured_agrees_with_the_driver_rows():
    lp = loop(source="query", driver={"site_ids": ["drv"]})
    sites = {"drv": row("h0", 100, 1_000, rows=39.0), "s1": row("h1", 3_900, 9_000)}
    wl = workload(sites, [shape("h0", 100, 1_000, ["drv"], rows=39.0), shape("h1", 3_900, 9_000, ["s1"])], total_bytes=100_000)
    [p] = [p for p in P.detect(inv(DRIVER, site("s1", 12, [lp])), workloads=wl)["patterns"] if p["kind"] == "n_plus_one"]
    m = p["measured"]
    assert m["executions_per_driver_run"] == 39.0 and m["expected_per_driver_run"] == 39.0 and m["code_and_log"] == "agree"
    assert p["confidence"] == "code_and_production" and m["basis"] == "all_callers" and m["share_of_read_bytes"] == 0.09
    off = workload({"drv": row("h0", 100, 1_000, rows=39.0), "s1": row("h1", 100, 9_000)},
                   [shape("h0", 100, 1_000, ["drv"], rows=39.0), shape("h1", 100, 9_000, ["s1"])], total_bytes=100_000)
    [q] = [p for p in P.detect(inv(DRIVER, site("s1", 12, [lp])), workloads=off)["patterns"] if p["kind"] == "n_plus_one"]
    assert q["measured"]["code_and_log"] == "disagree" and q["confidence"] == "code_only" and "log_disagrees_with_code" in q["confidence_notes"]


def test_measured_kinds_and_each_byte_counted_once():
    queries = [shape("a", 1_000, 50_000, ["m1"]), shape("b", 1_005, 40_000),             # fire together (within 1%)
               shape("c", 5_000, 1_000, ["m2"], rows=0.5),                             # hot, tiny result
               shape("d", 200, 4_000_000_000, ["m3"], rows=3, aggregate=True),         # heavy aggregate
               shape("e", 50, 5_000, ["m4"], rows=20_000),                            # large result
               shape("f", 10, 500, ["m5"]),                                           # OFFSET paging
               shape("g", 10, 100, ["m6"])]                                           # nothing
    sites = {f"m{i}": row(q["hash"], q["executions"], q["read_bytes"]) for i, q in zip(range(1, 7), [queries[0]] + queries[2:])}
    total = sum(q["read_bytes"] for q in queries)
    wl = workload(sites, queries, total, texts={"f": "SELECT a FROM t ORDER BY a LIMIT ? OFFSET ?"})
    found = [site(f"m{i}", 100 + i, [], file=f"m{i}.py") for i in range(1, 7)]
    data = P.detect(inv(*found), workloads=wl)
    assert sorted(kinds(data)) == sorted(["fires_together", "hot_small", "heavy_aggregate", "large_result", "offset_paging"])
    together = next(p for p in data["patterns"] if p["kind"] == "fires_together")
    assert together["confidence"] == "production_only" and together["measured"]["shapes"] == 2 and together["tables"] == ["orders"]
    assert data["patterns"][0]["kind"] == "heavy_aggregate", "ranked by measured bytes"
    acc = {r["kind"]: r for r in data["accounting"][0]["by_kind"]}
    assert sum(r["read_bytes"] for r in acc.values()) == total and acc["no_signal"]["shapes"] == 1
    assert all(p["code"] is None for p in data["patterns"])
    loose = P.detect(inv(*found), {"together_tolerance": 0.0}, workloads=wl)
    assert "fires_together" not in kinds(loose), "the tolerance is a setting"


def test_measured_fingerprints_are_unique_stable_and_unchanged_where_a_call_site_is_located():
    # Two groups that fire together on the same table, neither sent by a located call site: the tables alone gave both
    # one fingerprint. Their shape hashes tell them apart, whatever order the query log lists the shapes in.
    unlocated = [shape("a1", 1_000, 50_000), shape("a2", 1_004, 40_000), shape("b1", 9_000, 7_000), shape("b2", 9_010, 6_000)]
    located = [shape("c", 5_000, 1_000, ["m2"], rows=0.5),
               shape("e1", 50, 5_000, ["m4"], rows=20_000), shape("e2", 60, 7_000, ["m4"], rows=30_000)]
    queries = unlocated + located
    sites = {"m2": row("c", 5_000, 1_000, rows=0.5), "m4": row("e1", 110, 12_000, rows=25_000)}
    found = [site("m2", 102, [], file="m2.py"), site("m4", 104, [], file="m4.py")]

    def fingerprints(qs):
        wl = workload(sites, qs, sum(q["read_bytes"] for q in qs))
        return {(p["kind"], tuple(sorted(m["site_id"] for m in p["members"]))): p["fingerprint"]
                for p in P.detect(inv(*found), workloads=wl)["patterns"]}, P.detect(inv(*found), workloads=wl)["patterns"]

    first, pats = fingerprints(queries)
    together = [p["fingerprint"] for p in pats if p["kind"] == "fires_together"]
    assert len(together) == 2 and len(set(together)) == 2, "two groups on one table, two fingerprints"
    assert len({p["fingerprint"] for p in pats}) == len(pats), "no fingerprint twice in one run"
    again, pats_again = fingerprints(list(reversed(queries)))
    assert sorted(p["fingerprint"] for p in pats_again) == sorted(p["fingerprint"] for p in pats), "stable across rescans"
    # A located pattern keeps the fingerprint it always had (kind, engine, call sites), and one call site whose query the
    # log records as two shapes of one kind is one pattern, not two under one fingerprint.
    assert first[("hot_small", ("m2",))] == "pat_09231e7e6c42"
    assert first[("large_result", ("m4",))] == "pat_4a523fe626f5"
    [large] = [p for p in pats if p["kind"] == "large_result"]
    assert large["measured"]["shapes"] == 2 and large["measured"]["read_bytes"] == 12_000


def test_a_shape_a_loop_pattern_already_holds_is_not_counted_again():
    lp = loop(source="query", driver={"site_ids": ["drv"]})
    queries = [shape("h0", 1_000, 10, ["drv"]), shape("h1", 1_004, 9_000, ["s1"])]
    wl = workload({"drv": row("h0", 1_000, 10), "s1": row("h1", 1_004, 9_000)}, queries, 9_010)
    data = P.detect(inv(DRIVER, site("s1", 12, [lp])), workloads=wl)
    acc = {r["kind"]: r["read_bytes"] for r in data["accounting"][0]["by_kind"]}
    assert acc["n_plus_one"] == 9_000 and "fires_together" not in kinds(data)


# --------------------------------------------------------------------------- where it lands

def write_out(tmp_path: Path, data: dict) -> Path:
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps(data))
    return out


def test_cli_writes_patterns_the_report_and_the_handoff(tmp_path):
    lp = loop(source="query", driver={"site_ids": ["drv"]})
    out = write_out(tmp_path, inv(DRIVER, site("s1", 12, [lp])))
    res = CliRunner().invoke(cli.app, ["patterns", str(tmp_path), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "P-001 query per row of another query" in res.output and "codecop handoff P-001" in res.output
    data = json.loads((out / "patterns.json").read_text())
    text = CliRunner().invoke(cli.app, ["handoff", "P-001", str(tmp_path), "--out", str(out)])
    assert text.exit_code == 0, text.output
    for words in ("Where", "app/jobs.py:10", "rows of the query at app/jobs.py:9", "Suggested, not verified by CodeCop",
                  "Not known", "not benchmarked", "in code only", data["patterns"][0]["fingerprint"]):
        assert words in text.output, words
    as_json = json.loads(CliRunner().invoke(cli.app, ["handoff", data["patterns"][0]["fingerprint"], str(tmp_path), "--out", str(out),
                                                       "--format", "json"]).output)
    assert as_json["pattern"]["id"] == "P-001" and as_json["repo"]["name"] == "demo"
    assert CliRunner().invoke(cli.app, ["handoff", "P-999", str(tmp_path), "--out", str(out)]).exit_code == 2
    rep = CliRunner().invoke(cli.app, ["report", str(tmp_path), "--out", str(out)])
    assert rep.exit_code == 0, rep.output
    page = (out / "report.html").read_text()
    assert "How queries are called" in page and "pat-loop" in page and "Data side verifiable" in page
    assert not (out / "findings.json").exists(), "an inventory without a scan has no findings"


def test_the_bundle_carries_patterns_rebuilt_without_sql_or_database_names(tmp_path):
    lp = loop(source="query", driver={"site_ids": ["drv"]})
    out = write_out(tmp_path, inv(DRIVER, site("s1", 12, [lp])))
    old, _ = client.build_bundle(out)
    assert "patterns" not in old, "an out dir from before patterns sends none"
    data = P.detect(inv(DRIVER, site("s1", 12, [lp])))
    data["patterns"][0]["members"][0]["sql"] = "SELECT secret"          # anything not on the list is dropped
    data["patterns"][0]["measured"] = {"executions": 1, "host": "db.internal"}
    (out / "patterns.json").write_text(json.dumps(data))
    bundle, _ = client.build_bundle(out)
    sent = json.dumps(bundle["patterns"])
    assert "SELECT" not in sent and "db.internal" not in sent and bundle["patterns"]["patterns"][0]["kind"] == "n_plus_one"
    assert client.find_forbidden(bundle) == []
    jsonschema = __import__("pytest").importorskip("jsonschema")
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    jsonschema.validate(bundle["patterns"], {**schema["$defs"]["patterns"], "$defs": schema["$defs"]})


def test_schema_and_api_document_every_kind_and_reason():
    schema = json.loads((ROOT / "schemas" / "run_bundle.schema.json").read_text())
    assert schema["$defs"]["pattern"]["properties"]["kind"]["enum"] == list(P.KINDS)
    assert schema["$defs"]["pattern"]["properties"]["confidence"]["enum"] == list(P.CONFIDENCE)
    assert all(r in schema["$defs"]["patterns"]["properties"]["summary"]["properties"]["set_aside"]["description"] for r in P.SET_ASIDE)
    assert "patterns" not in schema["required"]
    changes = {c for v in P.CHANGES.values() for c, _, _ in v}
    assert changes <= set(V.CHANGE_TEXT) and set(sum(P.UNKNOWNS.values(), [])) <= set(V.UNKNOWN_TEXT)
    assert set(P.SET_ASIDE) <= set(V.SET_ASIDE_TEXT)


def test_the_handoff_text_matches_its_golden_text():
    """The hand-off text is pinned to one fixture and its golden text: a change of words changes the golden text too."""
    fixtures = ROOT / "schemas" / "fixtures"
    d = json.loads((fixtures / "handoff_pattern.json").read_text())
    assert V.handoff({"window_hours": d["window_hours"]}, d["pattern"], d["repo"]) == (fixtures / "handoff_pattern.txt").read_text()
