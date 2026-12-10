"""yesno_merge: a proven yes/no form reaches the finding, and an agent's EXISTS form at the same site is verified by it."""

from codecop import blockers, yesno_merge


def _doc(site="s1", finding="B-1", fixed=True, fraction=1.0):
    return {"sites": [{
        "id": "YN-001", "site_id": site, "finding": finding, "k": 1, "callers_testing": 1, "callers_using_value": 0,
        "variant": {"rule": "exists", "form": "count", "k": 1, "sql": "SELECT EXISTS (SELECT 1 FROM t WHERE a = {p1:int}) AS codecop_exists"},
        "result": {"with_rows": {"statement": True, "variant": True}, "empty_tables": {"statement": False, "variant": False},
                   "before": {"ok": True, "read_rows": 5000, "read_bytes": 400000, "duration_ms": 2.0},
                   "after": {"ok": True, "read_rows": 1, "read_bytes": 8192, "duration_ms": 0.01}, "fraction": fraction},
        "outcome": {"state": "fixed" if fixed else "nothing_to_gain", "reason": "yes_no_form_verified" if fixed else "yes_no_reads_no_less"}}]}


def _rank_bench():
    cand = {"id": "s1", "finding": "B-1", "baseline_sql": "SELECT count(*) FROM t WHERE a = {p1:int}", "tables": ["t"], "variants": []}
    bench = {"scales": [{"fraction": 1.0, "tables": [], "findings": [
        {"finding": "B-1", "baseline": {"ok": True, "read_rows": 5000, "read_bytes": 409600, "result_rows": 1, "duration_ms": 2.1}, "variants": []}]}]}
    return {"engine": "postgres", "candidates": [cand]}, bench


def test_attach_adds_a_verified_yes_no_variant():
    rank, bench = _rank_bench()
    got = yesno_merge.attach(rank, bench, _doc())
    assert got == {"variants": 1, "sites": 1}
    cand = rank["candidates"][0]
    assert cand["variants"][0]["yes_no"]["id"] == "YN-001" and cand["yes_no_proof"]
    rec = bench["scales"][0]["findings"][0]["variants"][0]
    assert rec["verdict"] == "win" and rec["results_match"] is True and rec["measurement"]["read_bytes"] == 8192


def test_attach_skips_unproven_and_other_scales():
    rank, bench = _rank_bench()
    assert yesno_merge.attach(rank, bench, _doc(fixed=False)) == {"variants": 0, "sites": 0}
    rank, bench = _rank_bench()
    got = yesno_merge.attach(rank, bench, _doc(fraction=0.1))      # measured at a smaller scale than the finding's largest
    assert got == {"variants": 0, "sites": 1} and not rank["candidates"][0]["variants"]


def test_promote_verifies_the_agents_exists_form():
    cand = {"id": "s1", "finding": "Q-1", "baseline_sql": "SELECT count(*) AS n FROM t WHERE a = {p1:int}",
            "yes_no_proof": {"id": "YN-001", "k": 1, "callers_testing": 2, "callers_using_value": 0}}
    v = {"kind": "rewrite", "verdict": "mixed", "results_match": None, "same_results": False,
         "sql": "SELECT EXISTS (SELECT 1 FROM t WHERE a = {p1:int}) AS has_any",
         "scales": [{"baseline": {"read_bytes": 400000}, "variant": {"read_bytes": 8192}}]}
    other = {**v, "sql": "SELECT 1 FROM t WHERE a = {p1:int} AND b = 2 LIMIT 1"}
    assert yesno_merge.promote("postgres", cand, [v, other]) == 1
    assert v["verdict"] == "win" and v["yes_no"]["id"] == "YN-001" and other["verdict"] == "mixed"
    cand["yes_no_proof"]["callers_using_value"] = 1        # one caller reads the rows: no evidence every caller only tests
    assert yesno_merge.promote("postgres", cand, [{**v, "verdict": "mixed", "yes_no": None}]) == 0


def test_callers_only_test_is_not_fix_changes_results():
    """No yes/no proof at the site, every caller only tests: not judged (answer not compared), never 'fix changes results'."""
    cand = {"id": "s1", "finding": "Q-1", "tables": ["t"], "baseline_sql": "SELECT count(*) FROM t WHERE a = {p1:int}",
            "result_use": {"exists_only": 2, "uses_value": 0}}
    record = {"baseline": {"ok": True, "read_rows": 5000, "read_bytes": 409600, "result_rows": 1}}
    var = {"kind": "rewrite", "verdict": "mixed", "same_results": False, "results_match": None, "compared": "", "reason": "",
           "sql": "SELECT EXISTS (SELECT 1 FROM t WHERE a = {p1:int})", "var": {"ok": True, "read_rows": 1, "read_bytes": 8192, "result_rows": 1}}
    o = blockers.candidate_outcome("postgres", cand, record, [var], [], {}, {}, blockers.settings_of(None))
    assert (o["state"], o["reason"], o["evidence"]["why"]) == ("not_judged", "sameness_not_shown", "yes_no_answer_not_compared")
    cand["result_use"] = {"exists_only": 1, "uses_value": 1}
    o = blockers.candidate_outcome("postgres", cand, record, [var], [], {}, {}, blockers.settings_of(None))
    assert o["reason"] == "fix_changes_results"
