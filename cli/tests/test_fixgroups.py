"""Findings that share one fix (fixgroups.py): the key and the counts the report and the pull-request comment show."""

from __future__ import annotations

from codecop import fixgroups


def _f(n: int, setup: str, *, file: str, line: int = 10, status: str = "verified", outcome: dict | None = None,
       kind: str = "index") -> dict:
    return {"finding": f"Q-{n:03d}", "id": f"s{n}", "status": status, "site": {"file": file, "line": line},
            "tables": ["member"], "variants": [{"kind": kind, "verdict": "win" if status == "verified" else "no_change",
                                                "setup_sql": [setup], "sql": "SELECT 1"}],
            **({"outcome": outcome} if outcome else {})}


def test_same_index_is_one_fix_and_trade_offs_never_count():
    member = "CREATE INDEX {} ON member (organization_id, user_id)"
    findings = [_f(i, member.format(f"ix_{i}"), file=f"a{i}.ts") for i in range(4)]
    findings.append(_f(9, member.format("ix_dup"), file="a0.ts"))                 # same call site again
    findings.append(_f(10, member.format("ix_t"), file="t.ts", outcome={"reason": "fix_costs_inserts"}))
    findings.append(_f(11, "CREATE INDEX ix_s ON sites (site_id)", file="s.ts"))
    findings.append(_f(12, "CREATE INDEX ix_p ON member (organization_id, user_id) WHERE deleted_at IS NULL", file="p.ts"))
    findings.append(_f(13, "CREATE UNIQUE INDEX ix_u ON member (organization_id, user_id)", file="u.ts"))
    findings.append(_f(14, member.format("ix_x"), file="x.ts", status="unverified"))
    s = fixgroups.summary(findings, "postgres")
    assert (s["fixes"], s["call_sites"], s["findings"]) == (4, 7, 8)
    [shared] = s["shared"]
    assert len(shared["sites"]) == 4 and shared["text"].startswith("CREATE INDEX ix_0 ON member")
    assert fixgroups.words(s["fixes"], s["call_sites"]) == "4 fixes · 7 call sites"


def test_layout_and_rewrite_keys():
    a = fixgroups.fix_of(_f(1, "ALTER TABLE e ADD INDEX ix_a uid TYPE bloom_filter GRANULARITY 4", file="a", kind="skip_index"), "clickhouse")
    b = fixgroups.fix_of(_f(2, "ALTER TABLE e ADD INDEX zz uid TYPE bloom_filter GRANULARITY 4", file="b", kind="skip_index"), "clickhouse")
    assert a["key"] == b["key"]
    r = {"status": "verified", "variants": [{"kind": "rewrite", "verdict": "win", "sql": "SELECT a\n  FROM t"}]}
    assert fixgroups.fix_of(r)["key"] == fixgroups.fix_of({**r, "variants": [{**r["variants"][0], "sql": "SELECT a FROM t"}]})["key"]


def test_reads_verified_with_the_insert_side_not_measured_is_not_a_verified_fix():
    from codecop import cicmd, report
    member = "CREATE INDEX {} ON member (organization_id, user_id)"
    unmeasured = {"state": "not_judged", "reason": "insert_cost_not_measured"}
    findings = [_f(1, member.format("qopt_member_org_user"), file="a.ts", outcome={"state": "fixed", "reason": "verified"}),
                _f(2, member.format("codecop_member_org_user_idx"), file="b.ts"),
                _f(3, member.format("ix_3"), file="c.ts", outcome=unmeasured)]
    assert [fixgroups.proof_state(f) for f in findings] == ["proven", "proven", "write_cost_unknown"]
    s = fixgroups.summary(findings, "postgres")
    # an old-name and a new-name index are one fix; the unmeasured one is not a proven call site
    assert (s["fixes"], s["call_sites"], s["findings"]) == (1, 2, 2)
    assert report.status_label(findings[2]) == "Reads less, write cost not measured"
    assert report.status_label(findings[0]) == report.STATUS_LABEL["verified"]
    rows = [cicmd._row(f, "postgres") for f in findings]
    assert cicmd.verified_fixes([{"new": rows, "worse": []}]) == 1
    assert cicmd.verified_sites([{"new": rows, "worse": []}]) == 2
    assert "1 verified fix · 2 call sites" in cicmd.headline([{"new": rows, "worse": []}])

