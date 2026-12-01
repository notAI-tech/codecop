"""The bench against a workload with the spread per query shape: what broke and what holds it now.

Each test is one defect, for queries whose typical run in the workload returns nothing while reading many wide rows:

  - a ratio to a typical run that returns nothing was infinite, and the fit had no lever for it;
  - the heavy run's fixture kept the typical fixture's key, and on a table that deduplicates on that key
    FINAL kept one of the two;
  - a value pinned on other rows of a deduplicating table's whole sorting key made the fixture's row lose under FINAL;
  - a small configuration table was generated far too large;
  - `codecop profile --refresh-facts` applied no real column sizes, so rows stayed a hundred times narrower than real;
  - a variant on a typical run that returns nothing could never show the same results: it is measured on the heavy run.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from codecop import bench, cli, datagen, fidelity, profile, report
from codecop.engines.base import Measurement

# one query's spread: the median run reads a few granules of wide rows and returns nothing (95% of runs)
EMPTY_MEDIAN = {"rows_read_per_run": 2500.0, "bytes_read_per_run": 400_000_000.0, "rows_returned_per_run": 50.0, "read_bytes": 2e13,
                "executions": 40_000, "aggregate": False, "no_result_share": 0.95, "no_read_share": 0.0,
                "spread": {"rows_read": [2000, 4800, 6400], "bytes_read": [350_000_000, 1_000_000_000, 1_300_000_000],
                           "rows_returned": [0, 0, 2200], "method": "exact", "shapes": 1, "of_executions": 1.0}}
# and one whose median run reads nothing at all (90% of runs)
NOTHING_MEDIAN = {**EMPTY_MEDIAN, "no_read_share": 0.9, "spread": {**EMPTY_MEDIAN["spread"], "rows_read": [0, 0, 7_300_000],
                                                                   "bytes_read": [0, 0, 950_000_000], "rows_returned": [0, 0, 8700]}}


# ---- a target of zero ---------------------------------------------------------------

def test_a_typical_run_that_returns_nothing_is_graded_on_what_it_reads_never_infinite():
    returns_rows = {"ok": True, "read_rows": 90_112, "read_bytes": 6_034_497, "result_rows": 3895}
    fid = fidelity.check(returns_rows, EMPTY_MEDIAN)
    assert fid["ratios"]["rows_returned"] is None, "no ratio to zero"
    assert all(r is None or r != float("inf") for r in fid["ratios"].values())
    assert fid["zero_targets"] == {"rows_returned": {"production": 0, "sandbox": 3895}}
    assert fid["ratios"]["rows_read"] == pytest.approx(45.06, abs=0.01) and fid["grade"] == "off", "graded on the reads, which are far"
    close = {"ok": True, "read_rows": 2400, "read_bytes": 400_000_000, "result_rows": 0}
    fid = fidelity.check(close, EMPTY_MEDIAN)
    assert fid["grade"] == "close" and fid["zero_targets"]["rows_returned"]["sandbox"] == 0
    # the rows returned do not decide the grade either way: returning some beside close reads is still close
    assert fidelity.check({**close, "result_rows": 50}, EMPTY_MEDIAN)["grade"] == "close"
    # a typical run that reads and returns nothing: graded on whether the sandbox did nothing too
    assert fidelity.check({"ok": True, "read_rows": 0, "read_bytes": 0, "result_rows": 0}, NOTHING_MEDIAN)["grade"] == "close"
    read_some = fidelity.check({"ok": True, "read_rows": 139_254, "read_bytes": 9_554_737, "result_rows": 0}, NOTHING_MEDIAN)
    assert read_some["grade"] == "off" and set(read_some["zero_targets"]) == {"rows_read", "bytes_read", "rows_returned"}
    assert all(r is None for r in read_some["ratios"].values())
    # the report says what the sandbox did beside production's nothing
    page = report._fidelity_html({"fidelity": fidelity.check(returns_rows, EMPTY_MEDIAN)})
    assert "none in production" in page and "3.9K in the sandbox" in page and "far more" not in page


def test_the_fit_has_no_infinite_worst_and_does_not_chase_a_zero():
    prof = {"tables": [{"name": "calls", "rows": 2_000_000, "columns": [{"name": "tenant", "kind": "key", "distinct": 30}],
                        "fixtures": [{"id": "Q-001", "share": 0.1, "min_rows": 1000, "values": [{"column": "tenant", "value": "acme"}]}]}]}
    cands = [{"finding": "Q-001", "tables": ["calls"], "params": {"t": "acme"}, "baseline_sql": "SELECT * FROM calls WHERE tenant = {t:String}"}]
    measured = {"Q-001": {"ok": True, "read_rows": 90_112, "read_bytes": 6_034_497, "result_rows": 3895}}
    fixed, changes = fidelity.corrections(cands, measured, {"Q-001": EMPTY_MEDIAN}, prof)
    assert changes == [] and fixed["tables"][0]["fixtures"][0]["share"] == 0.1, "no share is lowered towards an infinite ratio"


def test_a_typical_run_that_returns_nothing_gets_values_no_row_holds():
    prof = {"tables": [{"name": "calls", "rows": 2_000_000, "columns": [], "fixtures": [
        {"id": "Q-001+Q-004", "share": 0.1, "min_rows": 1000, "values": [{"column": "tenant", "value": "109d5dff-00df-46cc-9ab7-bb05c1acb35a"}]}]}]}
    sql = "SELECT * FROM calls WHERE tenant = {t:String} AND ts >= {start:String}"
    cands = [{"finding": "Q-001", "tables": ["calls"], "params": {"t": "109d5dff-00df-46cc-9ab7-bb05c1acb35a", "start": "2026-11-26"}, "baseline_sql": sql},
             {"finding": "Q-004", "tables": ["calls"], "params": {"t": "109d5dff-00df-46cc-9ab7-bb05c1acb35a"}, "baseline_sql": sql},
             {"finding": "Q-009", "tables": ["calls"], "params": {"t": "109d5dff-00df-46cc-9ab7-bb05c1acb35a"}, "baseline_sql": sql}]
    returning = {**EMPTY_MEDIAN, "spread": {**EMPTY_MEDIAN["spread"], "rows_returned": [5, 9, 2200]}}
    out, notes = fidelity.empty_runs(cands, {"Q-001": EMPTY_MEDIAN, "Q-004": NOTHING_MEDIAN, "Q-009": returning}, prof,
                                     {"calls": {"tenant"}})
    assert out["param_overrides"]["Q-001"] == {"t": "109d5dff-00df-46cc-9ab7-bb05c1acb35b"}, "sorts right after, still a uuid"
    assert out["param_overrides"]["Q-004"] == {"t": fidelity.PAST_EVERY_STRING + "109d5dff-00df-46cc-9ab7-bb05c1acb35a"}, \
        "reads nothing in production: a value past every value of the String column"
    assert "Q-009" not in out["param_overrides"], "its median run returns rows: its fixture stays"
    assert fidelity.params_of(cands[0], out)["start"] == "2026-11-26", "a parameter no fixture carries (the window) is kept"
    assert [n["finding"] for n in notes if n["empty"]] == ["Q-001", "Q-004"] and notes[1]["reads"] == "nothing"
    assert "param_overrides" not in prof, "the input is not changed"
    # not a String column (or not known to be one): the successor, which a typed column also takes
    assert fidelity.empty_runs(cands[1:2], {"Q-004": NOTHING_MEDIAN}, prof, None)[0]["param_overrides"]["Q-004"]["t"].endswith("b35b")
    assert fidelity.successor("00000000000000ff") == "0000000000000100" and fidelity.successor("f" * 16) is None
    assert fidelity.successor("acme") == "acme-none" and fidelity.successor("12") is None


# ---- the heavy run's own values -------------------------------------------------------

def test_the_heavy_run_gets_its_own_identifiers_so_a_deduplicating_key_does_not_merge_the_two():
    key = "5d41402abc4b2a76b9719d911017c5925d41402abc4b2a76b9719d911017c592"
    prof = {"tables": [
        {"name": "vouchers", "rows": 6, "columns": [], "fixtures": [{"id": "Q-002", "share": 0.17, "min_rows": 1, "values": [
            {"column": "tenant_id", "value": "acme"}, {"column": "channel", "value": "web"}, {"column": "code_hash", "value": key}]}]},
        {"name": "events", "rows": 30_000_000, "columns": [], "fixtures": [{"id": "Q-002", "share": 0.1, "min_rows": 1000, "values": [
            {"column": "tenant_id", "value": "acme"}, {"column": "code_hash", "value": key}, {"column": "owner_ref", "value": "org-1"}]}]}]}
    cands = [{"finding": "Q-002", "tables": ["vouchers", "events"], "params": {"tenant": "acme"},
              "baseline_sql": "SELECT * FROM events WHERE tenant_id = {tenant:String} AND code_hash IN "
                              "(SELECT code_hash FROM vouchers FINAL WHERE channel = 'web')"}]
    out, extra = fidelity.heavy_runs(cands, {"Q-002": EMPTY_MEDIAN}, prof)
    heavy = {t["name"]: {v["column"]: v["value"] for v in t["fixtures"][1]["values"]} for t in out["tables"]}
    assert heavy["vouchers"]["code_hash"] != key and len(heavy["vouchers"]["code_hash"]) == 64, "a second key of the same shape"
    assert heavy["vouchers"]["code_hash"] == heavy["events"]["code_hash"], "the same in every table: the join still holds"
    assert heavy["events"]["owner_ref"] != "org-1"
    assert heavy["vouchers"]["channel"] == "web", "a value the query names itself is kept"
    assert out["param_overrides"]["Q-002~heavy"] == {"tenant": heavy["vouchers"]["tenant_id"]}, "only parameters become overrides"


def test_a_pinned_value_on_a_deduplicating_tables_whole_key_stays_on_the_fixtures_rows():
    replacing = {"name": "vouchers", "create_sql": "CREATE TABLE vouchers (code_hash String, tenant_id String, revision UInt64) "
                                                   "ENGINE = SharedReplacingMergeTree('/t/{uuid}', '{replica}', revision) ORDER BY code_hash SETTINGS index_granularity = 8192"}
    assert bench.sorting_key(replacing["create_sql"]) == ["code_hash"]
    assert bench.sorting_key("CREATE TABLE t (a Int8) ENGINE = MergeTree ORDER BY (a, toStartOfHour(ts))") == [], "an expression: not a bare key"
    columns = [{"name": "code_hash", "kind": "key", "distinct": 6, "pinned": [{"value": "k1", "share": 0.17}, {"value": "k2", "share": 0.1}]},
               {"name": "tenant_id", "kind": "key", "distinct": 4, "pinned": [{"value": "acme", "share": 0.34}]}]
    fixtures = [{"id": "Q-002", "share": 0.17, "min_rows": 1, "values": [{"column": "code_hash", "value": "k1"}, {"column": "tenant_id", "value": "acme"}]}]
    kept, notes = bench.unique_key_pins(replacing, columns, fixtures)
    assert kept[0]["pinned"] == [{"value": "k2", "share": 0.1}], "k1 is the fixture's row: other rows with it would be its versions"
    assert kept[1]["pinned"] == columns[1]["pinned"], "a column outside the sorting key keeps its pins"
    assert len(notes) == 1 and columns[0]["pinned"][0]["value"] == "k1", "the profile is not changed"
    plain = {**replacing, "create_sql": replacing["create_sql"].replace("SharedReplacingMergeTree('/t/{uuid}', '{replica}', revision)", "MergeTree")}
    assert bench.unique_key_pins(plain, columns, fixtures) == (columns, []), "no deduplication, nothing to keep apart"
    stmt = datagen.insert_statements("vouchers", 6, kept, {"code_hash": "String", "tenant_id": "String"}, batches=1, fixtures=fixtures,
                                     placed=datagen.place_fixtures([{"name": "vouchers", "fixtures": fixtures}]))[0]
    assert "'k2'" in stmt and stmt.count("'k1'") == 2, "k1 only in the fixture's two conditions (its guaranteed and its sliced rows)"


def test_a_small_real_table_is_not_generated_larger_than_it_is():
    assert bench.sandbox_rows(6, 2_000_000, 0.1) == 6 and bench.sandbox_rows(6, 2_000_000, 1.0) == 6
    assert bench.sandbox_rows(5000, 2_000_000, 0.1) == 1000, "a scaled-down table still keeps its floor"
    assert bench.sandbox_rows(57_000_000, 2_000_000, 0.1) == 200_000
    assert bench.sandbox_rows(6, 2_000_000, 0.1, least=3) == 3 and bench.sandbox_rows(50_000, 2_000_000, 0.01, least=2000) == 2000


# ---- variants on both runs -------------------------------------------------------------

class TwoRunSandbox:
    """A sandbox whose typical tenant has no rows and whose heavy tenant has; the variant reads a quarter of the heavy
    run's rows and half the typical run's granules. `same`: whether the variant returns the heavy run's rows."""
    floor_bytes = floor_rows = 0

    def __init__(self, same: bool = True):
        self.same, self.setup = same, False

    def measure(self, sql, params, runs):
        variant = "variant" in sql
        if params["t"] == "nobody":
            rows = 4096 if variant else 8192
            return Measurement(ok=True, read_rows=rows, read_bytes=rows * 100, result_rows=0, result_hash="empty")
        rows = 25_000 if variant else 100_000
        return Measurement(ok=True, read_rows=rows, read_bytes=rows * 100, result_rows=900,
                           result_hash="heavy" if not variant or self.same else "other")

    def result_hash(self, sql, params):
        return "heavy" if params["t"] != "nobody" else "empty"

    def apply_setup(self, statements):
        self.setup = True
        return []

    def undo_setup(self, statements):
        self.setup = False

    def storage_bytes(self, tables, setup_sql):
        return 0


def two_run_candidate():
    return {"finding": "Q-001", "tables": ["calls"], "params": {"t": "nobody"}, "baseline_sql": "SELECT * FROM calls WHERE t = {t:String}",
            "variants": [{"kind": "ordering_key", "sql": "SELECT * FROM variant WHERE t = {t:String}", "setup_sql": ["CREATE TABLE variant AS calls"],
                          "same_results": True}]}


def test_a_variant_whose_typical_run_returns_nothing_is_verified_on_the_heavy_run():
    heavy = {"params": {"t": "acme-heavy"}, "production": {"rows_read_per_run": 6400, "bytes_read_per_run": 1e9, "rows_returned_per_run": 2200, "basis": "p99"}}
    record = bench.bench_candidate(TwoRunSandbox(), two_run_candidate(), 1, lambda m: None, production=EMPTY_MEDIAN, heavy=heavy)
    v = record["variants"][0]
    assert record["variants_on"] == "typical and heavy run"
    assert v["verdict"] == "win" and v["results_match"] is True and v["compared"].startswith("on the heavy run")
    assert v["typical"]["verdict"] == "win" and "50% of the rows" in v["typical"]["reason"]
    assert v["heavy"]["verdict"] == "win" and "25% of the rows" in v["heavy"]["reason"]
    assert "typical run: reads 50%" in v["reason"] and "heavy run: reads 25%" in v["reason"]
    assert record["fidelity"]["ratios"]["rows_returned"] is None and record["fidelity"]["heavy"]["built"]
    # the heavy run shows other rows: rejected, whatever the typical run read
    rejected = bench.bench_candidate(TwoRunSandbox(same=False), two_run_candidate(), 1, lambda m: None, production=EMPTY_MEDIAN, heavy=heavy)
    assert rejected["variants"][0]["verdict"] == "rejected" and rejected["variants"][0]["results_match"] is False
    # without a heavy run the typical run alone can not show sameness, as before
    alone = bench.bench_candidate(TwoRunSandbox(), two_run_candidate(), 1, lambda m: None, production=EMPTY_MEDIAN)
    assert alone["variants"][0]["verdict"] == "mixed" and "returned no rows" in alone["variants"][0]["reason"] and "heavy" not in alone["variants"][0]


def test_the_verdicts_of_two_runs_combine():
    win, same, slower, mixed = ("win", "reads 25%"), ("no_change", "reads 100%"), ("slower", "reads 300%"), ("mixed", "by design")
    assert bench.combined_verdict(win, None) == win
    assert bench.combined_verdict(same, win)[0] == "win" and bench.combined_verdict(win, same)[0] == "win"
    assert bench.combined_verdict(slower, win)[0] == "mixed" and bench.combined_verdict(slower, same)[0] == "slower"
    assert bench.combined_verdict(slower, slower)[0] == "slower" and bench.combined_verdict(same, same)[0] == "no_change"
    assert bench.combined_verdict(mixed, win)[0] == "mixed"
    assert bench.combined_verdict(win, ("rejected", "results differ")) == ("rejected", "heavy run: results differ")
    assert bench.combined_verdict(("failed", "setup failed"), win) == ("failed", "typical run: setup failed")


# ---- the real sizes reach an existing profile ----------------------------------------------

def test_refresh_facts_gives_an_old_profile_the_real_widths_and_an_expression_time_column_its_age(tmp_path):
    from test_partition_spread import pulled
    facts = pulled(tmp_path)
    # a profile from before sizes were applied: the payload at the agent's guessed length, the time column an expression
    prof = {"engine": "clickhouse", "tables": [{"name": "calls", "rows": 1300, "rows_basis": "", "rows_confidence": "high", "fixtures": [], "columns": [
        {"name": "tenant", "kind": "key", "distinct": 30, "source": "", "confidence": "low"},
        {"name": "ts", "kind": "expr", "sql": "now() - toIntervalSecond(number % 86400)", "source": "", "confidence": "low"},
        {"name": "payload", "kind": "text", "avg_len": 400, "source": "", "confidence": "low"}]}]}
    (tmp_path / "profile.json").write_text(json.dumps(prof))
    done = CliRunner().invoke(cli.app, ["profile", str(tmp_path), "--out", str(tmp_path), "--refresh-facts"], env={"COLUMNS": "250"})
    assert done.exit_code == 0, done.output
    assert "1 text column(s) now have the real catalog's mean size" in done.output and "1 column(s) now follow the real width" in done.output
    saved = json.loads((tmp_path / "profile.json").read_text())["tables"][0]
    payload = next(c for c in saved["columns"] if c["name"] == "payload")
    assert payload["mean_bytes"] == 6.9 and payload["size_estimate"]["mean_bytes"] == 400, "the real mean, the guess kept beside it"
    assert payload["width_by_age"]["column"] == "ts", "generated by the age the expression gives the row"
    assert saved["columns"][:2] == prof["tables"][0]["columns"][:2], "a key and the time column are left as they were"
    # running it again changes nothing more
    again = CliRunner().invoke(cli.app, ["profile", str(tmp_path), "--out", str(tmp_path), "--refresh-facts"], env={"COLUMNS": "250"})
    assert "text column(s) now have" not in again.output and json.loads((tmp_path / "profile.json").read_text())["tables"][0] == saved
    # the generator reads the age of the row from the expression column of a date type
    types = {"tenant": "String", "ts": "DateTime", "payload": "String"}
    stmt = datagen.insert_statements("calls", 1000, saved["columns"], types, batches=1)[0]
    assert "dateDiff('month', toDateTime(`ts`), now())" in stmt
    assert "dateDiff" not in datagen.insert_statements("calls", 1000, saved["columns"], {**types, "ts": "UInt32"}, batches=1)[0], \
        "an expression that is not of a date type is no age"

    class Wide:
        def column_sizes(self, engine, name):
            return {"response_content": {"mean_bytes": 36_000.0, "compress_ratio": 3.8, "type": "String"},
                    "tenant": {"mean_bytes": 30.0, "type": "String"}}

    table = {"name": "calls", "columns": [{"name": "tenant", "kind": "key", "distinct": 30}]}
    assert profile.apply_real_sizes(table, "clickhouse", Wide(), text_only=True) == [{"column": "response_content", "mean_bytes": 36_000.0, "added": True}]
    added = table["columns"][1]
    assert added["filler"] and added["kind"] == "text" and added["compress_ratio"] == 3.8 and "mean_bytes" not in table["columns"][0]
    assert profile.apply_real_sizes(table, "clickhouse", Wide(), text_only=True) == [] and len(table["columns"]) == 2, "never added twice"
