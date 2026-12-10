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


from codecop import bench, datagen
from codecop.engines.base import Measurement

# one query's spread: the median run reads a few granules of wide rows and returns nothing (95% of runs)
EMPTY_MEDIAN = {"rows_read_per_run": 2500.0, "bytes_read_per_run": 400_000_000.0, "rows_returned_per_run": 50.0, "read_bytes": 2e13,
                "executions": 40_000, "aggregate": False, "no_result_share": 0.95, "no_read_share": 0.0,
                "spread": {"rows_read": [2000, 4800, 6400], "bytes_read": [350_000_000, 1_000_000_000, 1_300_000_000],
                           "rows_returned": [0, 0, 2200], "method": "exact", "shapes": 1, "of_executions": 1.0}}
# and one whose median run reads nothing at all (90% of runs)


# ---- a target of zero ---------------------------------------------------------------


# ---- the heavy run's own values -------------------------------------------------------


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
    # less read on the heavy run alone is no gain on the typical run: not a win
    assert bench.combined_verdict(same, win)[0] == "no_change" and bench.combined_verdict(win, same)[0] == "win"
    assert bench.combined_verdict(slower, win)[0] == "mixed" and bench.combined_verdict(slower, same)[0] == "slower"
    assert bench.combined_verdict(slower, slower)[0] == "slower" and bench.combined_verdict(same, same)[0] == "no_change"
    assert bench.combined_verdict(mixed, win)[0] == "mixed"
    assert bench.combined_verdict(win, ("rejected", "results differ")) == ("rejected", "heavy run: results differ")
    assert bench.combined_verdict(("failed", "setup failed"), win) == ("failed", "typical run: setup failed")
    # measured again while one tenant owns most rows (tenantcurve.py): a gain there alone is a label, never a win
    from codecop.winrules import large_tenant_label, LARGE_TENANT_ONLY, LARGE_TENANT_SLOWER
    assert [large_tenant_label(t, h) for t, h in (("no_change", "win"), ("win", "slower"), ("win", "win"), ("mixed", "win"), ("no_change", "no_change"))] \
        == [LARGE_TENANT_ONLY, LARGE_TENANT_SLOWER, "", "", ""]
    # a write that changed no row compared no row: never a win
    from codecop.winrules import variant_check
    assert [(variant_check("UPDATE t SET a = 1 WHERE b = 2", {"verdict": "win", "reason": "reads 1%", "changed_rows": n}) or ("win",))[0]
            for n in (0, 1)] == ["mixed", "win"]


# ---- the real sizes reach an existing profile ----------------------------------------------

