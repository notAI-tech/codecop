"""ClickHouse locality (realdb/locality.py): the four statements counted on production, the advisor's states from them,
the sandbox's scaled granules and `codecop apply --trial`. No database: a fake reader stands in for the server."""

from __future__ import annotations

import pytest

from codecop import advisor_ch
from codecop.apply import trial as trial_mod
from codecop.engines.clickhouse import scaled_granularity, with_merge_settings
from codecop.realdb import Refused, pull_settings
from codecop.realdb import locality as L
from codecop.writecost import settings_of as _wc

WC = _wc(None)

COLS = [{"name": n, "type": t} for n, t in (("tenant_id", "String"), ("ts", "DateTime"), ("user_id", "UInt32"), ("trace_id", "String"),
                                            ("status", "UInt16"), ("latency_ms", "UInt32"), ("body", "String"))]
TABLE = {"database": "prod", "name": "events", "engine": "MergeTree", "partition_key": "toYYYYMM(ts)", "sorting_key": "tenant_id, ts",
         "create_sql": "CREATE TABLE prod.events (...) ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant_id, ts)",
         "rows": 4_000_000, "parts": 4, "partitions": 2, "columns": COLS,
         "partition_parts": {"ids": ["202611", "202610"], "parts": [2, 2], "rows": [2_000_000, 2_000_000], "marks": [246, 246],
                             "last_modified": [1_764_460_800, 1_761_955_200]}}
CATALOG = {"connections": {"clickhouse": {"engine": "clickhouse", "version": "26.6.8.7", "tables": [TABLE]}}}


def _plan(*stmts):
    return {"table": "events", "statements": [{"ref": f"query_log:{i}", "weight": w, "filters": f, "measured": {}} for i, (w, f) in enumerate(stmts)]}


def _sugg(i, kind, ed, refs, measurable=False):
    return {"id": f"TS-{i:03d}", "fingerprint": f"fp{i}", "kind": kind, "table": "events", "ddl": ["ALTER TABLE events ADD ..."],
            "serves": [{"statement": r, "weight": 100 - i} for r in refs], "read_gain": {"load_share": 0.5},
            "engine_detail": {**ed, "measurable": measurable}}


EQ = [{"column": "tenant_id", "op": "eq"}, {"column": "user_id", "op": "eq"}, {"column": "ts", "op": "range"}]
DOC = {"tables": [_plan((900, EQ), (800, [{"column": "trace_id", "op": "eq"}]), (700, [{"column": "tenant_id", "op": "eq"}, {"column": "latency_ms", "op": "range"}]),
                        (600, [{"column": "body", "op": "like_infix"}]))],
       "table_suggestions": [
           _sugg(1, "skip_index", {"column": "user_id", "expr": "user_id", "type": "bloom_filter(0.01)", "operators": ["eq"], "granularities": [1, 4]}, ["query_log:0"]),
           _sugg(2, "skip_index", {"column": "trace_id", "expr": "trace_id", "type": "bloom_filter(0.01)", "operators": ["eq"]}, ["query_log:1"]),
           _sugg(3, "skip_index", {"column": "latency_ms", "expr": "latency_ms", "type": "minmax", "operators": ["range"]}, ["query_log:2"]),
           _sugg(4, "skip_index", {"column": "body", "expr": "body", "type": "ngrambf_v1(3, 10240, 3, 0)", "operators": ["like_infix"]}, ["query_log:3"]),
           _sugg(5, "projection", {"order_by": ["tenant_id", "user_id", "ts"]}, ["query_log:0"]),
           _sugg(6, "projection", {"order_by": ["tenant_id", "latency_ms"]}, ["query_log:2"]),
           _sugg(7, "skip_index", {"column": "ts", "expr": "ts", "type": "minmax", "operators": ["range"]}, ["query_log:0"], measurable=True),
           _sugg(8, "skip_index", {"column": "status", "expr": "status", "type": "set(100)", "operators": ["eq"]}, ["query_log:0"]),
       ]}


class FakeReader:
    """Answers like the server: parts, then each statement; refuses statement ids in `refuse`."""

    def __init__(self, refuse=(), dry_run=False):
        self.sent, self.refuse, self.dry_run, self.extra_settings = [], set(refuse), dry_run, {}

    def run_statement(self, st, params):
        self.sent.append((st, params, dict(self.extra_settings)))
        if self.dry_run:
            return []
        if st.id == "ch.locality.parts":
            return [{"part": f"p{i}", "partition_id": "202611", "rows": 1_000_000, "marks": 123, "max_t": 1000 - i, "modified": 1000 - i} for i in range(4)]
        if st.id == "ch.locality.cost":
            return [{"query_id": q, "cpu_us": 1_500_000, "memory": 10, "read_rows": 3, "ms": 1} for q in params["ids"]]
        if st.id in self.refuse:
            raise Refused("Code: 497. Not enough privileges (ACCESS_DENIED)")
        return [{"granules": 10, "probes": 2, "key_granules": [5, 5], "index_granules": [1, 1], "set_granules": [5, 5],
                 "needed_granules": [1, 1], "present_granules": [5, 5], "new_granules": [1, 1], "parts": 4, "parts_in_scope": 4}]


def test_run_keeps_inside_its_budgets_and_a_refusal_is_not_judged(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    s = pull_settings({"db_pull": {"locality_max_statements": 3, "locality_rows_per_statement": 2_500_000}})
    reader = FakeReader(refuse={"ch.locality.skip_range"})
    doc = L.run(reader, DOC, CATALOG, s)
    status = {r["suggestion"]: r["status"] for r in doc["results"]}
    assert sum(1 for v in status.values() if v in ("answered", "refused")) == 3
    assert "over_budget" in status.values()
    refused = next(r for r in doc["results"] if r["status"] == "refused")
    assert refused["reason"] == "the server refused it (ACCESS_DENIED)"
    sent = [(st, p, x) for st, p, x in reader.sent if st.id.startswith("ch.locality.skip") or st.id == "ch.locality.key_order"]
    assert all(len(p["parts"]) == 2 and x["query_id"].startswith("codecop-locality-") for _, p, x in sent)     # 2 x 1 M rows fit 2.5 M
    # the cap: every pass of the statement over 2 M rows of parts, the draws' re-reads, a margin; never the 30 M default
    assert all(2_000_000 * len(L.SCANS[st.id]) < st.limits.rows_to_read <= 2_000_000 * (len(L.SCANS[st.id]) + 1) * 1.1 + L.ROWS_SLACK
               and st.limits.threads == 2 for st, _, _ in sent)
    answered = [r for r in doc["results"] if r["status"] == "answered"]
    assert all(r["cost"]["cpu_s_server"] == 1.5 and "query_id_local" not in r["cost"] for r in answered)
    assert doc["spent"]["cpu_s_server"] == 1.5 * len(answered)
    # a CPU budget stops the plan too (wall time x threads, or the server's own figure)
    dry = L.run(FakeReader(dry_run=True), DOC, CATALOG, pull_settings({"db_pull": {"locality_cpu_seconds_total": 1}}))
    assert [r["status"] for r in dry["results"]].count("planned") == 1 and dry["dry_run"]


def _prod(ratio, floor, **more):
    return {"status": "answered", "ratio": ratio, "floor": floor, "spread": {"draws": [ratio]}, "probes": 63, **more}


def _ic(ratio):
    return {"measured": True, "insert_time_ratio": ratio, "storage_ratio": 1.01, "parts_ratio": 1.0}


@pytest.mark.parametrize("prod, rec, state, reason", [
    (_prod(0.95, 0.97), None, "nothing_to_gain", "production_floor"),
    (_prod(0.95, 0.5), None, "blocked", "no_variant_reads_less"),
    (_prod(0.1, 0.05), {"statements": [], "insert_cost": _ic(1.05)}, "blocked", "measured_on_production"),
    (_prod(0.1, 0.05), {"statements": [], "insert_cost": _ic(3.0)}, "blocked", "fix_costs_inserts"),
    (_prod(0.1, 0.05), {"statements": []}, "not_judged", "insert_cost_not_measured"),
    (_prod(0.1, 0.05), None, "not_judged", "bench_not_run"),
])
def test_a_skip_index_counted_on_production_is_judged_but_never_fixed_by_itself(prod, rec, state, reason):
    s = _sugg(1, "skip_index", {"column": "user_id", "type": "bloom_filter(0.01)", "production": prod}, ["q"])
    s["serves"][0]["finding"] = "AB-001"
    out = advisor_ch.judge(s, rec, advisor_ch.settings_of(None), WC)
    assert (out["state"], out["reason"]) == (state, reason)
    assert out["state"] != "fixed"
    assert out["evidence"]["basis"] == "production_simulation"
    if reason == "measured_on_production":
        assert out["words"] == "Read side measured on production (simulated), insert side verified"
        assert advisor_ch.VERDICT_OF[reason] == "measured_on_production"


def _key_rec(marks_after, bytes_after=90):
    return {"granularity": {"index_granularity": 82, "rows_per_mark_real": 8192, "share": 0.01, "floor_hit": False},
            "insert_cost": _ic(1.05),
            "statements": [{"finding": "AB-1", "serves": True, "weight": 1, "verdict": "no_change", "results_match": True, "engine_used": True,
                            "typical": {"before": {"read_bytes": 100, "selected_marks": 100},
                                        "after": {"read_bytes": bytes_after, "selected_marks": marks_after, "ok": True}}}]}


def test_sandbox_granules_are_scaled_to_production_and_a_copy_keeps_them():
    got = scaled_granularity("CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a", 8192, 0.01)
    assert got["index_granularity"] == 82 and got["index_granularity_bytes"] == 104858 and not got["floor_hit"]
    assert scaled_granularity("x", 8192, 0.001)["index_granularity"] == 64          # the floor
    assert scaled_granularity("x", 8192, 1.0) is None
    sql = with_merge_settings("CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a SETTINGS index_granularity = 8192, x = 1",
                              {"index_granularity": 82, "index_granularity_bytes": 1024})
    assert "index_granularity = 82" in sql and "index_granularity_bytes = 1024," in sql and "x = 1" in sql
    assert with_merge_settings("CREATE TABLE t AS s ENGINE = MergeTree ORDER BY b", {"index_granularity": 82}).endswith("SETTINGS index_granularity = 82")


def test_the_trial_is_text_with_add_materialize_in_one_partition_compare_and_drop():
    s = _sugg(1, "skip_index", {"index": "codecop_adv_user_id_bloom_filter", "expr": "user_id", "type": "bloom_filter(0.01)",
                                "granularities": [1], "setup_s_sandbox": 2.0}, ["shape:123"])
    s["serves"][0]["sql_from"] = "query_log"
    s["outcome"] = {"reason": "measured_on_production"}
    s["size"] = {"bytes_sandbox": 1_000_000, "table_bytes_sandbox": 10_000_000}
    TABLE["bytes_on_disk"] = 400_000_000
    t = trial_mod.plan(s, {"table_suggestions": [s]}, CATALOG)
    text = trial_mod.text(t)
    assert "ADD INDEX codecop_adv_user_id_bloom_filter user_id TYPE bloom_filter(0.01) GRANULARITY 1;" in text
    assert "MATERIALIZE INDEX codecop_adv_user_id_bloom_filter IN PARTITION ID '202610'" in text       # the closed partition
    assert "--trial-compare TS-001" in text and "-- ALTER TABLE prod.events DROP INDEX" in text
    assert t["estimate"]["seconds"] == 40.0 and t["hashes"] == ["123"]
    assert trial_mod.chosen({"table_suggestions": [s]}, []) == [s]


# ---- caps that hold on every type and size ----------------------------------------------------------------------------


def _table(name, rows, db="prod"):
    return {**TABLE, "name": name, "database": db, "rows": rows,
            "create_sql": TABLE["create_sql"].replace("prod.events", f"{db}.{name}")}


def _many(n_big=6, per_table=40):
    """A table set of more than 200 candidates: big tables with light and heavy load, small tables whose statements
    carry a join's whole load (a run can spend its statements there)."""
    tables, plans, suggs, i = [], [], [], 0
    sizes = [("tiny", 6, 10 ** 12), ("t130", 130, 10 ** 12)] + [(f"big{k}", 4_000_000 * (k + 1), 10 ** 9 * (k + 1)) for k in range(n_big)]
    for name, rows, load in sizes:
        tables.append(_table(name, rows))
        stmts = []
        for j in range(per_table // 2):
            stmts.append({"ref": f"{name}:{j}", "weight": load // (j + 1), "measured": {},
                          "filters": [{"column": "tenant_id", "op": "eq"}, {"column": "user_id" if j % 2 else "trace_id", "op": "eq"}]})
        plans.append({"table": name, "statements": stmts})
        for j in range(per_table // 2):
            col = "user_id" if j % 2 else "trace_id"
            i += 1
            suggs.append({"id": f"TS-{i:03d}", "fingerprint": f"fp-{name}-{j}-i", "kind": "skip_index", "table": name, "ddl": [f"ADD INDEX i{j}"],
                          "serves": [{"statement": f"{name}:{j}", "weight": load // (j + 1)}], "read_gain": {"load_share": 1.0},
                          "engine_detail": {"column": col, "expr": col, "type": "bloom_filter(0.01)", "operators": ["eq"],
                                            "granularities": [1 + j], "measurable": False}})
            i += 1
            suggs.append({"id": f"TS-{i:03d}", "fingerprint": f"fp-{name}-{j}-p", "kind": "projection", "table": name, "ddl": [f"ADD PROJECTION p{j}"],
                          "serves": [{"statement": f"{name}:{j}", "weight": load // (j + 1)}], "read_gain": {"load_share": 1.0},
                          "engine_detail": {"order_by": ["tenant_id", col, f"c{j}"]}})
    return {"tables": plans, "table_suggestions": suggs}, {"connections": {"c": {"engine": "clickhouse", "version": "26.6.8.7", "tables": tables}}}


def test_the_budget_goes_to_the_most_valuable_candidates_and_small_tables_cost_no_statement(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    doc, cat = _many()
    assert len(doc["table_suggestions"]) >= 200
    reader = FakeReader()
    out = L.run(reader, doc, cat, pull_settings({"db_pull": {"locality_max_statements": 24}}))
    sent = [st.id for st, _, _ in reader.sent if st.id not in ("ch.locality.parts", "ch.locality.cost")]
    assert len(sent) == 24
    small = [r for r in out["results"] if r["table"] in ("tiny", "t130")]
    assert len(small) == 80 and all(r["status"] == "nothing_to_gain" and "locality_min_table_rows" in r["reason"] for r in small)
    assert not any(p["table"] in ("tiny", "t130") for st, p, _ in reader.sent if st.id == "ch.locality.parts")
    answered = [r for r in out["results"] if r["status"] == "answered" and not r.get("shared_with")]
    skipped = [r for r in out["results"] if r["status"] == "over_budget"]
    # value = load of the statements served x table rows: every one answered is worth at least every one not sent
    rows = {t["name"]: t["rows"] for t in cat["connections"]["c"]["tables"]}
    value = {s["id"]: sum(sv["weight"] for sv in s["serves"]) * rows[s["table"]] for s in doc["table_suggestions"]}
    assert len(answered) == 24 and skipped
    assert min(value[r["suggestion"]] for r in answered) >= max(value[r["suggestion"]] for r in skipped)
    assert answered[0]["table"] == "big5"
    assert L.DEFAULTS["locality_max_statements"] == 200 and L.DEFAULTS["locality_min_table_rows"] == 4 * 8192


def test_ids_stay_across_a_re_advise_and_every_production_result_joins_its_suggestion(monkeypatch, tmp_path):
    import copy
    import json
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    pulled = L.run(FakeReader(), DOC, CATALOG, pull_settings(None))
    (tmp_path / L.FILE).write_text(json.dumps(pulled))
    first = copy.deepcopy(DOC["table_suggestions"])
    reg = advisor_ch.keep_ids(first, None)
    assert [s["id"] for s in first] == [s["id"] for s in DOC["table_suggestions"]]
    # a later pull: more statements, so new candidates rank first and the old ones' positions move
    later = [_sugg(20 + k, "skip_index", {"column": "status", "expr": "status", "type": f"set({10 + k})", "operators": ["eq"]}, ["query_log:0"])
             for k in range(3)] + copy.deepcopy(DOC["table_suggestions"])
    # one projection's DDL changed after its pinned prefix: a new fingerprint, the same count
    proj = next(s for s in later if s["id"] == "TS-005")
    proj["fingerprint"], proj["engine_detail"]["order_by"] = "fp5-v2", ["tenant_id", "user_id", "latency_ms"]
    for s in later:
        s["id"] = None
    advisor_ch.keep_ids(later, {"table_suggestions": first, "id_registry": reg})
    ids = {s["fingerprint"]: s["id"] for s in later}
    assert all(ids[s["fingerprint"]] == s["id"] for s in first if s["fingerprint"] != "fp5")      # unchanged: same id
    assert sorted(ids[f"fp{20 + k}"] for k in range(3)) == ["TS-009", "TS-010", "TS-011"] and ids["fp5-v2"] == "TS-012"
    facts = type("F", (), {"out_dir": tmp_path, "catalog": CATALOG})()
    advisor_ch.attach_production(later, facts, advisor_ch.settings_of(None), DOC["tables"])
    counted = {r["fingerprint"] for r in pulled["results"]}
    joined = {s["fingerprint"] for s in later if s["engine_detail"].get("production")}
    assert counted - {"fp5"} <= joined and "fp5-v2" in joined
    assert next(s for s in later if s["fingerprint"] == "fp5-v2")["engine_detail"]["production"]["joined_by"] == "count_key"


def _exact(ratio):
    return _prod(ratio, None, granule_basis="exact (the server's own granule numbers)")


def test_exact_production_counts_carry_the_read_side_when_the_sandbox_only_proved_the_same_rows():
    """Measured locally (8 M rows, a projection on (tenant_id, user_id)): the true ratio x0.075, the exact count x0.070; a sandbox
    at 1% agrees (x0.063), at 0.1% with its granules at the floor x0.32, with 20 parts as well x0.86. Production's exact count carries the read side; never fixed by itself."""
    cfg = advisor_ch.settings_of(None)
    rec = _key_rec(95)                                     # sandbox marks x0.95: no gain on generated data at the floor
    rec["granularity"]["floor_hit"] = True
    rec["statements"][0]["engine_used"] = True
    s = _sugg(5, "projection", {"order_by": ["tenant_id", "user_id"], "production": _exact(0.086)}, ["q"])
    out = advisor_ch.judge(s, rec, cfg, WC)
    assert (out["state"], out["reason"]) == ("blocked", "measured_on_production")
    ev = out["evidence"]
    assert ev["basis"] == "production_counts_sandbox_rows" and ev["sandbox_ratio"] == 0.95 and ev["production_ratio"] == 0.086
    assert "same_rows" in ev["verified_where"] and "sandbox_granularity_floor" in ev["why_they_may_differ"]
    # the same rows not shown on the sandbox: nothing to stand on
    rec["statements"][0]["results_match"] = None
    assert advisor_ch.judge(s, rec, cfg, WC)["reason"] == "production_counts_disagree"
    # an estimate (a server before 25.8, wide rows) is not exact: not judged, as before
    s["engine_detail"]["production"] = {**_exact(0.086), "estimate": True}
    rec["statements"][0]["results_match"] = True
    assert advisor_ch.judge(s, rec, cfg, WC)["reason"] == "production_counts_disagree"
    # both read less, by different amounts: the sandbox's verified win stands, production's size beside it
    s2 = _sugg(5, "ordering_key", {"new_key": ["tenant_id", "user_id"], "production": _exact(0.086)}, ["q"])
    out = advisor_ch.judge(s2, _key_rec(60), cfg, WC)
    assert (out["state"], out["reason"]) == ("fixed", "verified") and out["evidence"]["production_ratio"] == 0.086
    # production's exact count says no gain where the sandbox saw one: not a win
    s2["engine_detail"]["production"] = _exact(0.97)
    assert advisor_ch.judge(s2, _key_rec(6), cfg, WC)["reason"] == "no_variant_reads_less"
    # a table too small for any index: nothing to gain, said without a statement
    s3 = _sugg(9, "skip_index", {"column": "user_id", "type": "bloom_filter(0.01)", "production": {"status": "nothing_to_gain", "reason": "6 rows"}}, ["q"])
    assert (advisor_ch.judge(s3, None, cfg, WC)["state"], advisor_ch.judge(s3, None, cfg, WC)["reason"]) == ("nothing_to_gain", "table_too_small")
