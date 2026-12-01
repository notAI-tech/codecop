"""Statement families: the rules on weak bases, and the isolation audit (the parts with logic that is easy to break)."""

from codecop.families import isolate, model


def fam(*variants):
    f = model.family({"id": "s1", "file": "a.go", "line": 1, "sql": "SELECT «x» FROM t"})
    for v in variants:
        model.merge(f["variants"], v)
    return f


def test_same_text_keeps_strongest_basis_and_verifies_agent_text():
    a = model.variant("SELECT a FROM t WHERE id = $1", "agent", condition="agent guess")
    b = model.variant("select a from t where id = ?", "evaluated", condition="kind = x")
    f = fam(a)
    assert f["variants"][0]["unverified"] is True
    model.merge(f["variants"], b)
    assert len(f["variants"]) == 1
    v = f["variants"][0]
    assert v["basis"] == "evaluated" and v["bases"] == ["evaluated", "agent"] and v["unverified"] is False
    assert v["condition"] == "kind = x"


def test_part_left_out_never_counts_as_a_fix():
    v = model.variant("SELECT a FROM t WHERE TRUE", "part_left_out")
    v["outcome"] = {"state": "fixed", "reason": "verified"}
    f = fam(v)
    assert model.rollup(f)["state"] == "could_not_be_judged"
    v["outcome"] = {"state": "nothing_to_gain", "reason": "already_cheap_measured"}
    assert model.rollup(f)["state"] == "nothing_to_gain"


def test_agent_win_is_unverified_and_runs_rule():
    seen = model.variant("SELECT a FROM t", "production", production={"hashes": ["h1"], "executions": 90})
    seen["outcome"] = {"state": "nothing_to_gain"}
    rare = model.variant("SELECT a FROM u", "agent")
    rare["outcome"] = {"state": "fixed"}
    f = fam(seen, rare)
    r = model.rollup(f)
    # production saw only the first: 100% of runs judged; the agent's fix is improved but not verified
    assert r["state"] == "improved" and r["verified"] is False
    assert f["coverage"]["covered"] is True


def test_audit_counts_network_and_writes_outside_scratch():
    trace = "\n".join([
        '9 openat(AT_FDCWD, "/work/tmp/x", O_WRONLY|O_CREAT, 0644) = 3',
        '9 openat(AT_FDCWD, "/etc/passwd", O_RDONLY) = 4',
        '9 openat(AT_FDCWD, "/etc/x", O_WRONLY|O_CREAT, 0644) = -1 EROFS (Read-only file system)',
        '9 socket(AF_INET, SOCK_STREAM, IPPROTO_IP) = 3',
        '9 connect(3, {sa_family=AF_INET}, 16) = -1 ENETUNREACH (Network unreachable)',
        '9 execve("/work/prog", ["/work/prog"], 0x0) = 0',
    ])
    a = isolate.parse_trace(trace)
    assert a["network_calls"] == 2
    assert a["writes_outside_scratch"] == 0 and a["write_attempts_outside_scratch"] == 1
    assert a["programs"] == ["/work/prog"]
