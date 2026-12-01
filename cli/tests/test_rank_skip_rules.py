"""Rejected by rule before the agent is paid: negligible statements on a real catalog and workload. Synthetic data only."""

import json

import pytest
from typer.testing import CliRunner

from codecop import cli, rank
from codecop.realdb import facts as facts_mod
from test_rank_batches import FakeRunner, inventory, site


def pg_site(n: int, table: str, **kw) -> dict:
    return site(n, **{"engine": "postgres", "sql": f"SELECT a FROM {table} WHERE x = {n}", "tables": [table], **kw})


def facts_for(rows: dict[str, tuple[int, int]], load: dict[str, tuple[float, float, int]]) -> facts_mod.Facts:
    """rows: table -> (rows, bytes on disk). load: site id -> (share of all bytes read, bytes per run, runs)."""
    total = 10_000_000_000
    tables = [{"name": t, "schema": "public", "rows": r, "bytes_on_disk": b, "columns": [], "create_sql": f"CREATE TABLE {t} (a int)"}
              for t, (r, b) in rows.items()]
    sites = {sid: {"match": "exact", "shapes": 1, "hashes": [sid], "executions": n, "read_bytes": int(share * total),
                   "share_of_read_bytes": share, "bytes_read_per_run": per_run, "rows_read_per_run": 1.0, "rows_returned_per_run": 1.0,
                   "avg_ms": 1.0, "p95_ms": None, "rows_read_per_row_returned": 1.0}
             for sid, (share, per_run, n) in load.items()}
    return facts_mod.Facts({"connections": {"pg": {"engine": "postgres", "tables": tables}}},
                           {"engines": {"postgres": {"workload": {"read_bytes": total}, "sites": sites, "queries": []}}}, None)


TABLES = {"tiny": (40, 65_536), "big": (5_000_000, 4_000_000_000), "hot": (11_000, 20_000_000)}


def test_negligible_statements_are_skipped_and_heavy_ones_never():
    inv = inventory([pg_site(0, "tiny"), pg_site(1, "big"), pg_site(2, "hot"), pg_site(3, "tiny"), pg_site(4, "big"), pg_site(5, "unknown_t")])
    f = facts_for(TABLES, {
        "s000": (0.002, 3_000_000.0, 100),     # tiny table, negligible in total: small_table
        "s001": (0.001, 40_000.0, 900),        # big table, cheap per run, negligible: already_cheap
        "s002": (0.72, 7_000_000.0, 180_000),  # a small table read so often it is most of the load: to the agent
        "s003": (0.30, 8_192.0, 9_000_000),    # tiny table and cheap per run, a large share in total: to the agent
        "s004": (0.004, 50_000_000.0, 10),     # big table, heavy per run: to the agent
        "s005": (0.0001, 1_000.0, 5),          # a table the catalog does not have, cheap per run: already_cheap
    })
    p = rank.plan(inv, "postgres", depth="all", facts=f, skip_settings=rank.rank_settings(None))
    codes = {r["id"]: r["code"] for r in p.skipped}
    assert codes == {"s000": "small_table", "s001": "already_cheap", "s005": "already_cheap"}
    assert {c["id"] for c in p.items} == {"s002", "s003", "s004"}
    assert all(r["by_rule"] and "skipped by rule" in r["detail"] for r in p.skipped)
    small = next(r for r in p.skipped if r["id"] == "s000")
    assert small["evidence"]["table_rows"] == {"tiny": 40} and small["evidence"]["share_of_read_bytes"] == 0.002
    est = p.estimate()
    assert est["skipped_by_rule"] == 3 and est["skipped_codes"] == {"small_table": 1, "already_cheap": 2}
    assert (est["saved_low_usd"], est["saved_high_usd"]) == (round(3 * rank.COST_PER_QUERY_USD[0], 2), round(3 * rank.COST_PER_QUERY_USD[1], 2))


def test_floors_are_settings_and_zero_turns_a_rule_off():
    inv = inventory([pg_site(0, "tiny"), pg_site(1, "big")])
    f = facts_for(TABLES, {"s000": (0.002, 3_000_000.0, 100), "s001": (0.001, 40_000.0, 900)})
    off = rank.rank_settings({"skip_by_rule": False})
    assert not rank.plan(inv, "postgres", depth="all", facts=f, skip_settings=off).skipped
    no_small = rank.rank_settings({"small_table_max_share": 0})
    assert {r["id"] for r in rank.plan(inv, "postgres", depth="all", facts=f, skip_settings=no_small).skipped} == {"s001"}
    strict = rank.rank_settings({"cheap_max_bytes_per_run": 10_000, "small_table_max_rows": 10})
    assert not rank.plan(inv, "postgres", depth="all", facts=f, skip_settings=strict).skipped
    with pytest.raises(ValueError):
        rank.rank_settings({"cheap_max_share": -1})
    with pytest.raises(ValueError):
        rank.rank_settings({"skip_by_rule": "yes"})


def test_without_a_real_workload_or_for_assembled_sql_nothing_is_skipped():
    inv = inventory([pg_site(0, "tiny"), pg_site(1, "tiny", sql="SELECT a FROM tiny WHERE «cond»", resolution="template")])
    assert not rank.plan(inv, "postgres", depth="all", skip_settings=rank.rank_settings(None)).skipped
    f = facts_for(TABLES, {"s001": (0.0001, 1_000.0, 5)})
    p = rank.plan(inv, "postgres", depth="all", facts=f, skip_settings=rank.rank_settings(None))
    assert not p.skipped        # s000 has no measured load, s001 is SQL assembled at run time (codecop observe's)


def test_top_depth_gives_the_places_to_the_next_queries():
    inv = inventory([pg_site(n, "tiny") for n in range(4)])
    f = facts_for(TABLES, {"s000": (0.002, 3_000_000.0, 100), "s001": (0.001, 3_000.0, 100)})
    p = rank.plan(inv, "postgres", depth="top", shortlist_size=2, facts=f, skip_settings=rank.rank_settings(None))
    assert len(p.items) == 2 and not {"s000", "s001"} & {c["id"] for c in p.items}
    est = p.estimate()
    assert est["refilled"] and est["skipped_by_rule"] == 2 and est["saved_low_usd"] == 0.0 and est["skipped_cost_low_usd"] > 0


def test_rank_json_lists_rejections_by_rule_and_the_report_says_who_decided(tmp_path):
    inv = inventory([pg_site(0, "tiny"), pg_site(1, "big"), pg_site(2, "hot")])
    f = facts_for(TABLES, {"s000": (0.002, 3_000_000.0, 100), "s001": (0.001, 40_000.0, 900), "s002": (0.72, 7_000_000.0, 180_000)})
    p = rank.plan(inv, "postgres", depth="all", facts=f, skip_settings=rank.rank_settings(None))
    runner = FakeRunner()
    out = rank.run_plan(inv, tmp_path, runner, p, engine_version="17", out_dir=tmp_path, facts=f)
    assert "### s000" not in runner.prompts[0] and "### s002" in runner.prompts[0]
    by_rule = {r["id"]: r for r in out["rejected"] if r.get("by_rule")}
    assert set(by_rule) == {"s000", "s001"} and out["skipped_by_rule"]["skipped_by_rule"] == 2
    rejected = [{"id": r["id"], "code": r["code"], "detail": r["detail"], "by_rule": True, "rule_evidence": r["evidence"]} for r in by_rule.values()]
    from codecop import blockers
    for r in rejected:
        r["outcome"] = blockers.rejection_outcome(r, None, blockers.settings_of(None))
    assert all(r["outcome"]["state"] == "nothing_to_gain" for r in rejected)



def test_dry_run_prints_the_skip_and_the_estimate(tmp_path, monkeypatch):
    inv = inventory([pg_site(0, "tiny"), pg_site(1, "big"), pg_site(2, "hot")])
    out = tmp_path / ".codecop"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps(inv))
    f = facts_for(TABLES, {"s000": (0.002, 3_000_000.0, 100), "s001": (0.001, 40_000.0, 900), "s002": (0.72, 7_000_000.0, 180_000)})
    monkeypatch.setattr(cli, "_facts", lambda out_dir, engine: f)
    res = CliRunner().invoke(cli.app, ["rank", str(tmp_path), "--engine", "postgres", "--engine-version", "17", "--depth", "all",
                                       "--dry-run", "--no-classify-areas"])
    assert res.exit_code == 0, res.output
    text = " ".join(res.output.split())
    assert "Skipped by rule" in text and "2 queries (1 already cheap, 1 small table)" in text and "Est. saved at API rates $0.06 to $0.12" in text
    assert "1 distinct queries" in text and "blocked" not in text.lower()
