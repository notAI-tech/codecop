"""Call patterns: loops, repeats and polls as candidates with evidence (codecop/patterns.py). Each kind with a positive and a
negative case, the measured side with a pulled workload, the identity, and where the result lands (file, report, hand-off,
bundle, schema)."""

import json
from pathlib import Path


from codecop import client, patterns as P, patterns_view as V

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


