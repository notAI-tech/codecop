"""Whether a verified win is a fix worth doing (worth.py, advisor_worth.py, loopworth.py) and the indexes discover keeps."""

from codecop import advisor_worth, fixgroups, loopworth, worth
from codecop.blockers import settings_of
from codecop import loopbench
from codecop.kinds import pipeline
from codecop.shapes import substring


def _finding(fid, table, cols, scales, est=None, indexes=(), freq=None, include=()):
    """A verified index finding measured at the given scales: [(table_rows, before_ms, after_ms, rows_before, rows_after)]."""
    return {"finding": fid, "status": "verified", "tables": [table], "site": {"file": f"app/{fid}.py", "line": 1},
            "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox", "evidence": {}},
            "origin": {"frequency": freq or {"trigger": "per_request"}},
            "access": [{"table": table, "indexes": [{"name": n, "columns": c} for n, c in indexes]}],
            "variants": [{"kind": "index", "verdict": "win", "new_index": {"table": table, "columns": list(cols), "include": list(include)},
                          "scales": [{"rows": r, "baseline": {"ok": True, "duration_ms": b, "read_rows": rb},
                                      "variant": {"ok": True, "duration_ms": a, "read_rows": ra}} for r, b, a, rb, ra in scales]}]}


def _apply(findings, rows, plausible):
    return worth.apply(findings, table_rows=rows, plausible=plausible, settings=settings_of(None))


def test_a_constant_factor_gain_and_a_rare_schedule_are_negligible():
    f = _finding("Q-3", "events", ["kind"], [(10000, 10.0, 7.0, 14000, 9400), (400000, 12.0, 9.0, 93000, 62000)])
    g = _finding("Q-4", "reports", ["created_at"], [(10000, 0.4, 0.1, 2000, 300), (30000, 3.0, 0.4, 20000, 400)],
                 freq={"trigger": "scheduled", "every_seconds": 300})
    # 5 ms saved only from a command-line program: a Low value fix on a rare path, never a fix
    c = _finding("Q-5", "jobs", ["state"], [(10000, 2.0, 0.5, 9000, 10), (40000, 6.0, 1.0, 39000, 10)])
    c["origin"]["entry_points"] = [{"kind": "cli", "name": "migration_preflight"}]
    # a whole-table guess of 12 billion rows: carried no further than projection_max_factor times the rows measured
    h = _finding("Q-6", "hits", ["site"], [(50000, 111.0, 6.0, 400000, 28000), (250000, 123.0, 6.0, 2000000, 28000)])
    _apply([f, g, c, h], [{"events": 10000, "reports": 10000, "jobs": 10000, "hits": 50000},
                          {"events": 400000, "reports": 30000, "jobs": 40000, "hits": 250000}],
           {"events": (400000, "profile estimate"), "reports": (30000, "profile estimate"), "jobs": (40000, "profile estimate"),
            "hits": (12_000_000_000, "profile estimate")})
    assert f["outcome"]["reason"] == "negligible_gain" and f["outcome"]["evidence"]["worth"]["why"] == "constant_factor"
    assert g["outcome"]["reason"] == "negligible_gain" and g["outcome"]["evidence"]["worth"]["why"] == "rare_schedule"
    assert c["outcome"]["state"] == "nothing_to_gain" and c["outcome"]["reason"] == "rare_path"
    assert fixgroups.proof_state(c) == "rare_path"
    assert h["outcome"]["state"] == "fixed" and h["outcome"]["evidence"]["worth"]["projected_rows"] == 25_000_000
    # a saving larger than its endpoint's whole estimated time: the share is not estimated (never over 100%), not decided
    from codecop import endpointworth
    r = endpointworth.judge({"origin": {"entry_points": [{"kind": "http", "name": "GET /x"}]}}, 500.0,
                            {"endpoints": {"http GET /x": {"ms": 10.0, "basis": "est."}}, "by_finding": {}}, settings_of(None))
    assert r["share"] is None and r["worth"] is None and "not estimated" in endpointworth.words(r)


def test_an_index_the_repository_already_has_is_not_a_fix():
    f = _finding("Q-5", "traces", ["project_id", "user_id"], [(10000, 0.4, 0.2, 900, 900), (300000, 5.7, 1.9, 7000, 7000)],
                 indexes=[("ix_traces_project_user", ["project_id", "user_id"])], include=["started_at"])
    _apply([f], [{"traces": 10000}, {"traces": 300000}], {"traces": (50_000_000, "profile estimate")})
    assert f["outcome"]["reason"] == "already_indexed" and f["outcome"]["evidence"]["existing_index"] == "ix_traces_project_user"
    assert fixgroups.proof_state(f) == "already_indexed"


def test_a_prefix_index_is_the_same_fix_and_its_call_site_counts_under_the_longer_one():
    long_ = _finding("Q-6", "runs", ["project_id", "kind", "created_at"], [(10000, 0.1, 0.03, 160, 50), (200000, 0.08, 0.03, 160, 50)])
    short_ = _finding("Q-7", "runs", ["project_id", "kind"], [(10000, 0.13, 0.05, 700, 400), (200000, 2.7, 0.4, 6100, 4300)])
    _apply([long_, short_], [{"runs": 10000}, {"runs": 200000}], {"runs": (200000, "profile estimate")})
    assert short_["outcome"]["reason"] == "same_as_another" and short_["outcome"]["evidence"]["same_fix_as"] == "Q-6"
    # the longer index is kept: it serves the other statement, whose saving is not negligible; an index to add, not a fix
    assert long_["outcome"]["state"] == "fixed" and fixgroups.proof_state(long_) == "index"
    assert [x["finding"] for x in long_["outcome"]["evidence"]["also_serves"]] == ["Q-7"]
    assert fixgroups.summary([long_, short_])["fixes"] == 0


def test_insert_limit_follows_how_busy_the_table_is():
    inv = {"call_sites": [{"statement": "insert", "writes": ["events"], "origins": [{"kind": "http"}]},
                          {"statement": "insert", "writes": ["runs"], "origins": [{"kind": "job"}]}]}
    busy = worth.write_class("events", inv, plausible=(50_000_000, "profile estimate"))
    quiet = worth.write_class("runs", inv, plausible=(200_000, "profile estimate"))
    cfg = settings_of(None)
    ic = {"measured": True, "insert_time_ratio": 1.6, "insert_time_ratio_range": [1.4, 1.7], "storage_ratio": 1.2,
          "thresholds": {"insert_cost_max_time_ratio": 1.5, "insert_cost_max_storage_ratio": 1.5}}
    assert busy["class"] == "busy" and quiet["class"] == "quiet" and "1 insert site (job)" in quiet["words"]
    assert worth.reweigh_insert(ic, busy, cfg, 1.5)["within"] is False
    assert worth.reweigh_insert(ic, quiet, cfg, 1.5)["within"] is True


def _sugg(sid, cols, won_ms, include=(), insert=1.2, slower=False):
    before, after = won_ms
    return {"id": sid, "table": "scores", "ddl": [f"CREATE INDEX ON scores ({', '.join(cols)})"],
            "key": {"columns": [{"column": c} for c in cols], "include": list(include), "where": "", "method": "btree"},
            "write_cost": {"insert_time_ratio": insert},
            "serves": [{"statement": "site:a", "site_ids": ["a"], "role": "measured", "verdict": "win",
                        "before": {"ok": True, "duration_ms": before, "read_rows": 10000}, "after": {"ok": True, "duration_ms": after, "read_rows": 20}}],
            "verdict": {"state": "fixed", "reason": "verified", "evidence": {"statements_won": 1}}}


def test_advisor_permutations_and_covering_twins_count_once_and_small_savings_are_negligible():
    a = _sugg("IX-1", ["name", "status", "trace_id"], (3.0, 0.1))
    b = _sugg("IX-2", ["status", "name", "trace_id"], (3.0, 0.1), insert=1.3)
    c = _sugg("IX-3", ["name", "status", "trace_id"], (3.0, 0.1), include=["created_at"], insert=1.4)
    d = {**_sugg("IX-4", ["org_id"], (0.15, 0.01)), "table": "members"}
    # an index blocked on its insert side alone is weighed as any: a low value fix when it saves next to nothing, else an
    # index to add (never a trade-off, never a fix)
    trade = {"state": "blocked", "reason": "insert_cost_near_limit", "evidence": {"trade_off": True}}
    e = {**_sugg("IX-5", ["team_id"], (0.4, 0.01), insert=1.45), "table": "teams", "verdict": dict(trade)}
    f = {**_sugg("IX-6", ["owner_id"], (4.0, 0.01), insert=1.45), "table": "teams", "verdict": dict(trade)}
    # a partial index kept first (it won two statements) and a full one on the same key: the full one stands for both
    g = {**_sugg("IX-7", ["email"], (3.0, 0.1)), "table": "users"}
    g["key"]["where"], g["serves"] = "active", g["serves"] * 2
    h = {**_sugg("IX-8", ["email"], (3.0, 0.1), include=["id"]), "table": "users"}
    # a trade-off that slows other statements and saves next to nothing is a low value fix too, not "Problem found"
    i = {**_sugg("IX-9", ["kind"], (0.4, 0.01)), "table": "jobs",
         "verdict": {"state": "blocked", "reason": "fix_slows_other_statements", "evidence": {"trade_off": True, "slower": ["site:b"]}}}
    doc = {"table_suggestions": [a, b, c, d, e, f, g, h, i]}
    got = advisor_worth.apply(doc)
    assert i["verdict"]["reason"] == "negligible_gain" and i["verdict"]["evidence"]["was"] == "fix_slows_other_statements"
    got.pop("cheap_at_stated_size")
    got["negligible_gain"] -= 1
    assert h["verdict"]["state"] == "fixed" and g["verdict"]["evidence"]["same_fix_as"] == "IX-8"
    assert a["verdict"]["state"] == "fixed" and [x["id"] for x in a["verdict"]["evidence"]["alternatives"]] == ["IX-2", "IX-3"]
    assert b["verdict"]["reason"] == c["verdict"]["reason"] == "same_as_another" and b["verdict"]["evidence"]["same_fix_as"] == "IX-1"
    assert d["verdict"]["reason"] == "negligible_gain" and got == {"same_as_another": 3, "negligible_gain": 2, "already_indexed": 0, "kept": 3,
                                                                   "index_suggestions": 3}
    assert e["verdict"]["reason"] == "negligible_gain" and not fixgroups.is_trade_off({"outcome": e["verdict"]})
    assert f["verdict"]["state"] == "fixed" and f["verdict"]["evidence"]["was"] == "insert_cost_near_limit"
    assert fixgroups.display_state(f["verdict"]) == "index" and fixgroups.headline([], [{**f, "outcome": f["verdict"]}])["fixes"] == 0


def test_problem_found_needs_a_problem_at_a_stated_size_never_at_a_guessed_one():
    """A suggestion no index idea read less for, measured on 100,000 rows taking 5 ms: at a stated 1,000 rows it would take
    0.05 ms, nothing to fix; at a profile estimate of 1,000, or a stated size at or over the measured one, it stays."""
    for size, basis, want in [(1000, "stated size (codecop.toml [sizes])", "nothing_to_gain"), (1000, "real catalog", "nothing_to_gain"),
                              (1000, "profile estimate", "blocked"), (100_000, "stated size (learning L-1)", "blocked"),
                              (900_000, "stated size (learning L-1)", "blocked")]:
        s = {**_sugg("IX-1", ["kind"], (5.0, 5.0)), "table": "events"}
        s["serves"][0]["verdict"] = "no_change"
        s["verdict"] = {"state": "blocked", "reason": "no_variant_reads_less", "evidence": {}}
        advisor_worth.apply({"table_suggestions": [s]}, plausible={"events": (size, basis)}, measured_rows={"events": 100_000})
        assert s["verdict"]["state"] == want, (size, basis)


def test_an_index_is_an_index_to_add_by_its_read_time_whatever_its_insert_cost():
    """Fixed is free wins only: an added index whose read time drops is an index to add (insert cost shown, a warning past
    index_insert_warn_ratio), one whose rows drop and time does not is a low value fix, a rewrite stays Fixed."""
    def ic(r):
        return {"measured": True, "insert_time_ratio": r, "storage_ratio": 1.2, "within": r <= 1.5}
    for name, scales, outcome, insert, kind, want, warn in [
        ("faster, cheap inserts", (4.0, 1.0), "fixed", 1.2, "index", "index", False),
        ("faster, inserts over the old limit", (4.0, 1.0), "fix_costs_inserts", 2.0, "index", "index", False),
        ("faster, inserts past the warning", (4.0, 1.0), "insert_cost_near_limit", 4.0, "index", "index", True),
        ("rows drop, time barely", (40.0, 32.0), "fix_costs_inserts", 1.2, "index", "negligible", None),
        ("a rewrite", (4.0, 1.0), "fixed", None, "rewrite", "proven", None),
    ]:
        f = _finding("Q-1", "events", ["kind"], [(10000, scales[0] / 4, scales[1] / 4, 9000, 90), (400000, *scales, 360000, 3600)])
        f["variants"][0]["kind"] = kind
        if kind == "rewrite":
            f["variants"][0].pop("new_index")
        if outcome != "fixed":
            f["outcome"] = {"state": "blocked", "reason": outcome, "from": "sandbox", "evidence": {"trade_off": True}}
        if insert:
            f["variants"][0]["insert_cost"] = f["outcome"]["evidence"]["insert_cost"] = ic(insert)
        _apply([f], [{"events": 10000}, {"events": 400000}], {"events": (400000, "profile estimate")})
        assert fixgroups.proof_state(f) == want, name
        assert fixgroups.headline([f])["fixes"] == (want == "proven") and fixgroups.headline([f])["indexes"] == (want == "index"), name
        if warn is not None:
            assert f["outcome"]["evidence"]["index_suggestion"]["warn"] is warn, name


def test_a_small_index_saving_is_fixed_only_when_it_grows_on_a_larger_table_the_code_never_caps():
    insert = {"statement": "insert", "tables": ["scores"], "sql": "INSERT INTO scores (name) VALUES ($1)", "file": "a.py", "line": 1}
    purge = {"statement": "delete", "tables": ["scores"], "sql": "DELETE FROM scores WHERE created_at < now() - interval '7 days'",
             "file": "b.py", "line": 2}
    rows = lambda b, a, rb, ab: {"statement": "site:a", "results_match": True,       # noqa: E731
                                 "before": {"ok": True, "duration_ms": b, "read_bytes": rb}, "after": {"ok": True, "duration_ms": a, "read_bytes": ab}}
    for growth, sites, want in [
        ({"measured": True, "rows": [10_000, 100_000], "statements": [rows(3.5, 0.02, 9_000_000, 16_000)]}, [insert], "fixed"),
        ({"measured": True, "rows": [10_000, 100_000], "statements": [rows(3.5, 0.02, 9_000_000, 16_000)]}, [insert, purge], "nothing_to_gain"),
        ({"measured": True, "rows": [10_000, 100_000], "statements": [rows(0.36, 0.02, 950_000, 16_000)]}, [insert], "nothing_to_gain"),
        ({"measured": True, "rows": [10_000, 100_000], "statements": [{**rows(3.5, 0.02, 9_000_000, 16_000), "results_match": None}]},
         [insert], "nothing_to_gain"),
    ]:
        s = _sugg("IX-1", ["name"], (0.35, 0.01))
        s["serves"][0].update(before={"ok": True, "duration_ms": 0.35, "read_bytes": 950_000}, after={"ok": True, "duration_ms": 0.01, "read_bytes": 16_000})
        s["measured"] = {"growth": growth}
        advisor_worth.apply({"table_suggestions": [s]}, inventory={"call_sites": sites})
        assert s["verdict"]["state"] == want, (sites, growth)
        assert s["verdict"]["evidence"]["grows"]["fix"] is (want == "fixed")


def test_a_loop_that_does_more_than_the_read_is_not_fixed():
    body = "slots <- struct{}{}\n\tgo func() {\n\t\tdefer wg.Done()\n\t\tcheck(ctx, m)\n\t}()\n"
    assert loopworth.does_more(body, []) == ["items_run_concurrently"]
    assert "takes_locks_per_item" in loopworth.does_more("x := repo.Find(ctx, id)", ["SELECT id FROM w WHERE id = $1 FOR UPDATE"])
    assert "per_item_errors_handled" in loopworth.does_more("if err != nil {\n log(err)\n continue\n}", [])
    assert loopworth.does_more("v, err := repo.Find(ctx, id)\nif err != nil {\n return nil, err\n}", []) == []


# ---- from test_c3_sizing_slower -------------------------------------------------------------------------------


def _member(before_ms=2.0, after_ms=0.3, items=50):
    return {"site_id": "s1", "outcome": {"state": "fixed", "reason": "batch_verified", "next_step": "batch_the_loop", "evidence": {"variant": 0}},
            "result": {"runs": {"typical": {"items": items, "baseline": {"duration_ms": before_ms}}},
                       "variants": [{"verdict": "same_rows_reads_no_more", "typical": {"measurement": {"duration_ms": after_ms}}}]}}


def _pattern(collection="parameter", driver_ids=()):
    return {"fingerprint": "fp1", "loops": [{"file": "app/jobs.py", "line": 10, "collection": collection}],
            "driver": {"site_ids": list(driver_ids)}, "members": [{"site_id": "s1"}]}


def _doc(m):
    return {"patterns": [{"fingerprint": "fp1", "members": [m], "outcome": dict(m["outcome"])}]}


def test_a_loop_with_no_known_item_count_is_sized_by_assumption_not_fixed_or_negligible():
    m = _member()
    doc = _doc(m)
    counts = loopworth.apply(doc, {"patterns": [_pattern()]}, settings={"loop_plausible_items": 0})       # 0: no plausible count, the question stays
    o = m["outcome"]
    assert (o["state"], o["reason"]) == ("not_judged", "loop_sized_by_assumption") and counts["loop_sized_by_assumption"] == 1
    w = o["evidence"]["worth"]
    assert w["items"] is None and w["sized_by_assumption"] and w["saved_ms_at"] == {"10": 0.34, "100": 3.4, "1000": 34.0}
    assert "sized by assumption" in o["evidence"]["words"] and "loop_sized_by_assumption" in loopbench.WORDS
    # the report recomputes: a second pass keeps the same verdict (and an old negligible-by-assumption is judged again)
    loopworth.apply(doc, {"patterns": [_pattern()]}, settings={"loop_plausible_items": 0})
    assert m["outcome"]["reason"] == "loop_sized_by_assumption"
    old = _member()
    old["outcome"] = {"state": "nothing_to_gain", "reason": "negligible_gain", "next_step": "none",
                      "evidence": {"variant": 0, "verified": True, "worth": {"items": 5, "items_basis": "assumed (no measured driver)"}}}
    loopworth.apply(_doc(old), {"patterns": [_pattern()]}, settings={"loop_plausible_items": 0})
    assert old["outcome"]["reason"] == "loop_sized_by_assumption"


def test_a_loop_whose_driver_has_a_literal_limit_is_sized_by_it():
    m = _member(before_ms=2.0, after_ms=0.3, items=50)
    inv = {"call_sites": [{"id": "d1", "sql": "SELECT id FROM monitors WHERE active ORDER BY id LIMIT 200"}]}
    loopworth.apply(_doc(m), {"patterns": [_pattern("call", ["d1"])]}, inventory=inv, settings=None)
    w = m["outcome"]["evidence"]["worth"]
    assert m["outcome"]["state"] == "fixed" and w["items"] == 200 and "LIMIT 200" in w["items_basis"]
    tiny = _member(before_ms=0.06, after_ms=0.05, items=50)
    loopworth.apply(_doc(tiny), {"patterns": [_pattern("call", ["d1"])]}, inventory=inv, settings=None)
    assert tiny["outcome"]["reason"] == "negligible_gain", "0.0002 ms an item x 200 is under the limit: negligible on a count the code gives"


def test_a_slower_variant_is_no_gain_not_verified_negligible():
    f = {"finding": "Q-1", "status": "verified", "tables": ["t"], "site": {"file": "a.py", "line": 1}, "summary": "",
         "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox", "evidence": {}}, "origin": {},
         "variants": [{"kind": "rewrite", "verdict": "win", "scales": [
             {"rows": 10000, "baseline": {"ok": True, "duration_ms": 0.13, "read_rows": 26}, "variant": {"ok": True, "duration_ms": 0.32, "read_rows": 404}}]}]}
    got = worth.apply([f], table_rows=[{"t": 10000}], plausible={}, settings=settings_of(None))
    assert (f["outcome"]["state"], f["outcome"]["reason"]) == ("blocked", "no_variant_reads_less") and got["slower"] == 1
    assert f["status"] == "unverified" and fixgroups.proof_state(f) == "blocked" and f["outcome"]["evidence"]["slower"]["after_ms"] == 0.32


def test_the_needle_is_the_rarest_window_and_a_needle_matching_every_row_is_not_chosen():
    rows = {"exam": 9748, "mple": 9748, "ser1": 9748, "r1x7": 3}
    needle, n, counts = substring.pick_needle(["user1x7q2z@example.com"], lambda x: rows.get(x, 0), {"trigram_min_len": 3, "substring_needles": 16})
    assert needle == "r1x7" and n == 3 and len(counts) > 3
    needle, n, _ = substring.pick_needle(["useruser@example.com"], lambda x: rows.get(x, 9748), {"trigram_min_len": 3})
    assert n == 9748, "every window matches every row: the caller then does not judge (substring_needle_not_selective)"


def test_the_trigram_insert_limit_is_the_one_every_index_kind_uses():
    limit, basis = substring.insert_limit("events", {"call_sites": []}, {"trigram_max_insert_ratio": 0.0})
    assert limit <= 3.0 and "insert_cost_max_time_ratio 1.5" in basis
    assert substring.insert_limit("events", None, {"trigram_max_insert_ratio": 2.5}) == (2.5, "[shapes] trigram_max_insert_ratio")


def test_a_correctness_harm_counts_only_where_it_is_shown():
    found = [{"harm": "correctness", "outcome": {"state": "not_judged"}}, {"harm": "both", "outcome": {"state": "blocked"}},
             {"harm": "speed", "outcome": {"state": "not_judged"}}]
    assert pipeline.summary(found, 3)["harm"] == {"unconfirmed": 1, "both": 1, "speed": 1}


def test_a_win_that_flipped_on_the_same_saved_data_keeps_the_previous_cautious_outcome():
    from codecop import flips
    win = {"verdict": "win", "sql": "SELECT 1"}
    prev = {"findings": [{"finding": "Q-1", "baseline_sql": "SELECT x", "status": "unverified", "variants": [win],
                          "outcome": {"state": "blocked", "reason": "no_variant_reads_less", "from": "sandbox", "evidence": {}}}]}

    def now():
        return {"finding": "Q-1", "baseline_sql": "SELECT x", "status": "verified", "tables": ["t"], "variants": [win],
                "outcome": {"state": "fixed", "reason": "verified", "from": "sandbox", "evidence": {}}}
    saved = {"scales": [{"tables": [{"name": "t", "reused_from_saved": True}]}]}
    f = now()
    assert flips.cautious([f], prev, saved) == 1 and f["outcome"]["state"] == "blocked" and f["status"] == "unverified"
    assert f["outcome"]["evidence"]["flipped"]["this_scan"]["state"] == "fixed"
    # the data was loaded again (another key), or the fix changed: judged afresh
    for bench, change in (({"scales": [{"tables": [{"name": "t"}]}]}, {}), (saved, {"variants": [{"verdict": "win", "sql": "SELECT 2"}]})):
        f = {**now(), **change}
        assert flips.cautious([f], prev, bench) == 0 and f["outcome"]["state"] == "fixed"


def test_low_value_doubtful_and_noise_rules_of_audit_three():
    # an index that extends an existing one and reads the same rows: already indexed (a Low value fix), not Fixed
    ext = _finding("Q-8", "scores", ["project_id", "run_id", "status"], [(10000, 0.9, 0.3, 150, 150), (100000, 4.0, 0.2, 155, 155)],
                   indexes=[("ix_scores_run", ["run_id"])])
    # a request the agent notes as rate limited per caller, saving 1.4 ms: rare, a Low value fix
    rare = _finding("Q-9", "users", ["lower(email)"], [(1000, 0.8, 0.01, 999, 1), (10000, 1.4, 0.003, 9997, 1)],
                    freq={"trigger": "per_request", "note": "rate limited 10/hour"})
    # an index of the time column of a child table, the narrowing filter on the joined parent: doubtful, never Fixed
    tw = _finding("Q-10", "spans", ["started_at"], [(10000, 5.5, 3.1, 21000, 4000), (200000, 72.0, 19.8, 211000, 45000)])
    tw["baseline_sql"] = ("SELECT sum(spans.cost) FROM spans JOIN traces ON spans.trace_id = traces.trace_id "
                          "WHERE traces.project_id = :p AND spans.started_at >= now() - interval '7 days'")
    _apply([ext, rare, tw], [{"scores": 10000, "users": 1000, "spans": 10000}, {"scores": 100000, "users": 10000, "spans": 200000}],
           {"users": (10000, "profile estimate"), "spans": (400_000_000, "profile estimate")})
    assert ext["outcome"]["reason"] == "already_indexed" and ext["outcome"]["evidence"]["existing_index_is"] == "extended"
    assert rare["outcome"]["reason"] == "negligible_gain" and rare["outcome"]["evidence"]["worth"]["why"] == "rare_schedule"
    assert tw["outcome"]["state"] == "not_judged" and tw["outcome"]["reason"] == "index_ignores_other_filters"
    # a write batch slower by 0.03 ms at 10 items and faster at 100 and 500 does not cost more: the loop's body decides
    from codecop import loopwrites
    o = {"state": "blocked", "reason": "write_batch_costs_more", "evidence": {"tradeoff": True, "changes": ["per_item_errors_handled"], "runs": {
        "small": {"time_ms_before": 0.157, "time_ms_after": 0.185, "wal_before": 7590, "wal_after": 7642},
        "typical": {"time_ms_before": 1.22, "time_ms_after": 0.599, "wal_before": 76815, "wal_after": 75956},
        "heavy": {"time_ms_before": 6.416, "time_ms_after": 3.862, "wal_before": 389089, "wal_after": 400811}}}}
    assert loopwrites.rejudge(o)["reason"] == "write_batch_changes_semantics"


def test_matters_from_is_an_estimate_never_a_win_and_a_fixed_finding_is_never_flagged():
    from codecop import flagged, mattersfrom
    st = {"negligible_saved_ms": 0.5, "projection_max_factor": 1000}
    out = {"state": "estimate", "measured_at": 10_000, "now_ms": 0.1, "target_ms": 0.5}
    assert mattersfrom._solve_into(dict(out), 0.1, 0.5, 1.0, st)["rows"] == 50_000          # linear: 5x the saving, 5x the rows
    assert mattersfrom._solve_into(dict(out), 0.1, 0.5, 0.05, st)["state"] == "does_not_grow"
    assert mattersfrom._solve_into(dict(out), 0.001, 0.5, 0.5, st)["state"] == "beyond"     # past 1000x the measured size
    known = mattersfrom._finish({**out, "rows": 50_000, "production": {"rows": 80_000, "from": "real catalog", "known": True}})
    guessed = mattersfrom._finish({**out, "rows": 50_000, "production": {"rows": 80_000, "from": "profile estimate", "known": False}})
    assert known["state"] == "matters_in_production" and guessed["state"] == "estimate"     # only a known size says production
    fixed = {"outcome": {"state": "fixed", "reason": "verified", "evidence": {"matters_from": known}}, "harm": "correctness"}
    assert flagged.of_finding(fixed) is None
    item = flagged.of_finding({"finding": "Q-1", "outcome": {"state": "nothing_to_gain", "reason": "negligible_gain",
                                                              "evidence": {"matters_from": guessed}}})
    assert item["group"] == "low_value_fix" and " win" not in item["estimate"] and "fixed" not in item["estimate"]


def test_a_loop_problem_the_code_bounds_small_is_low_value_and_a_capped_page_in_a_paging_loop_is_not(tmp_path):
    from codecop import loopcount
    (tmp_path / "job.py").write_text("ALL = [1, 2, 3]\n\ndef run(xs=None):\n    xs = sorted(set(xs or ALL))\n    for x in xs:\n"
                                     "        db.execute('SELECT 1 WHERE id=%s', (x,))\n")
    loop = {"file": "job.py", "line": 5, "function": "run", "over": "xs"}
    p = {"loops": [loop], "members": [{"site_id": "m"}]}
    inv = {"call_sites": [{"id": "m", "file": "job.py", "line": 6, "role": "job", "loop_context": [{**loop, "path": []}]}]}
    e = {"outcome": {"state": "blocked", "reason": "loop_body_does_more"}}
    assert loopcount.set_aside(e, p, tmp_path, None, inv) and e["outcome"]["reason"] == "loop_count_small" and e["outcome"]["evidence"]["items"] == 3
    assert loopcount.set_aside(e, p, tmp_path, None, inv, {"loop_small_items": 2}) is False and e["outcome"]["state"] == "blocked"
    # an outer loop nothing bounds (a paging loop) repeats it: never small
    inv["call_sites"][0]["loop_context"].append({"file": "job.py", "line": 1, "over": "pages", "path": []})
    assert loopcount.set_aside(e, p, tmp_path, None, inv) is False and e["outcome"]["state"] == "blocked"


def test_size_prompt_uses_only_supported_catalog_queries():
    from codecop import statedsizes
    cov = {"findings_assumed": 3, "assumed": ["orders", "items"]}
    for engine in ("sqlite", "mysql", ""):
        line = statedsizes.ask_line(cov, engine, 3)
        assert "--query" not in line and "learn sizes table_sizes.json" in line
    assert "--query clickhouse" in statedsizes.ask_line(cov, "clickhouse", 3)


def test_index_size_uses_statement_rows_for_matching_timing():
    from codecop import indexadd
    scale = {"rows": 800000, "baseline": {"ok": True, "duration_ms": 17.1},
             "variant": {"ok": True, "duration_ms": 5.2}}
    for duration, expected in [(17.1, 200000), (13, 800000)]:
        evidence = {"worth": {"at_rows": 200000, "before_ms": duration, "after_ms": 5.2}}
        finding = {"status": "verified", "outcome": {"state": "fixed", "evidence": evidence},
                   "variants": [{"kind": "index", "verdict": "win", "scales": [scale]}]}
        indexadd.mark([finding], {})
        assert evidence["index_suggestion"]["at_rows"] == expected


def test_sqlite_unchanged_scan_steps_do_not_disprove_inner_page_savings():
    for cols, ratio, suppress in [(["stamp"], 0.05, False), (["owner"], 0.9, True), (["owner", "stamp"], 0.05, True)]:
        f = _finding("Q-1", "events", ["owner", "stamp"], [(10000, 50, 1, 500, 500)], indexes=[("idx", cols)])
        f["outcome"]["evidence"]["bytes_ratio"] = ratio
        worth.apply([f], table_rows=[{"events": 10000}], plausible={}, settings=settings_of(None), engine="sqlite")
        assert (f["outcome"]["reason"] == "already_indexed") == suppress


def test_interactive_cli_only_exempts_repeatable_application_paths():
    from codecop import rarepath
    def rare(name, loop=True, role="app"):
        return rarepath.of({"origin": {"role": role, "frequency": {"in_loop": loop},
                                       "entry_points": [{"kind": "cli", "name": name}]}})
    assert not rare("search --interactive")
    assert rare("search --interactive", loop=False)
    assert rare("search --interactive", role="script")
    assert rare("cleanup --interactive") and rare("export")
