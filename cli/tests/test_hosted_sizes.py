"""A new read's three sizes measured on CodeCop's runner: the request made here (data only), checked and capped where it
runs, the ask posted once and picked up later, the fallback to this machine, and the same words either way. Names are
invented; no console and no container is reached (the console is a fake, the sandbox's measures are given)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codecop import assist_serve, proofs
from codecop.proofs import hostedsizes as HS, rules, sizes as SZ, store

from test_limits import SCHEMA, repo

READ = ("def album_photos(db, album_id):\n    return db.fetch('SELECT p.id FROM album_photo ap JOIN photo p "
        "ON p.id = ap.photo_id WHERE ap.album_id = $1 ORDER BY p.taken_at', album_id)\n")
REQUEST_SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "schemas" / "sizes.schema.json").read_text())


def _root(tmp_path):
    return repo(tmp_path, {"db/schema.sql": SCHEMA, "app/repo.py": "X = 1\n"}, {"app/repo.py": READ})


def _row(root):
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    return q


def _prepared(root, q):
    doc, found, st, config = proofs._list(root, None, None)
    return SZ.prepare(root, q, found, st, config)


def _answer():
    pts = [{"size": n, "rows": {"album_photo": n}, "data": "generated", "runs": 5, "p50_ms": ms, "p95_ms": ms, "rows_returned": 20,
            "plan": "index scan", "read_rows": n // 50, "read_bytes": n * 3, "memory_bytes": 1 << 20, "spilled": 0, "best_ms": ms}
           for n, ms in ((10_000, 2.0), (100_000, 9.0), (1_000_000, 70.0))]
    return {"points": pts, "info": {"engine": "postgres", "version": "16", "server": "16.4", "table": "album_photo",
                                    "sizes_planned": [10_000, 100_000, 1_000_000], "pinned": ["album_id"], "rows_per_group": None,
                                    "values": "", "read_rows": [200, 2000, 20000], "seconds": 12.0, "ran": [10_000, 100_000, 1_000_000]},
            "stopped": "", "scaled": ""}


def _check(value, schema, path="$"):
    """The request against the schema's types, required keys, enums and bounds (a small check: jsonschema is no dependency)."""
    if "const" in schema:
        assert value == schema["const"], path
    if "enum" in schema:
        assert value in schema["enum"], path
    t = schema.get("type")
    kinds = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float)}
    if isinstance(t, str):
        assert isinstance(value, kinds[t]), f"{path}: {type(value).__name__} is not {t}"
    if isinstance(value, dict):
        for k in schema.get("required") or []:
            assert k in value, f"{path}.{k} missing"
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                _check(value[k], sub, f"{path}.{k}")
    if isinstance(value, list):
        assert schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 10 ** 9), path
        for i, x in enumerate(value):
            if "items" in schema:
                _check(x, schema["items"], f"{path}[{i}]")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        assert value >= schema.get("minimum", value) and value <= schema.get("maximum", value), path


class FakeConsole:
    """POST /asks and GET /asks/{id}: the first answers `first`, then each GET answers the next of `then`."""

    def __init__(self, first: dict, then: list[dict] | None = None):
        self.first, self.then, self.posts, self.gets = first, list(then or []), [], []

    def request(self, method, path, body=None, timeout=0):
        if method == "POST":
            self.posts.append(body)
            return {"id": "ask_0123456789ab", **self.first}
        self.gets.append(path)
        return {"id": "ask_0123456789ab", **(self.then.pop(0) if self.then else self.first)}


@pytest.fixture
def console(monkeypatch):
    class Remote:
        server, org, settings = "http://console.test", "acme", {"remote": True}
    monkeypatch.setattr(HS, "_REMOTE", Remote())
    monkeypatch.setattr("codecop.client.load_token", lambda server: "tok")
    holder = {}

    def use(fake):
        holder["c"] = fake
        monkeypatch.setattr(HS, "_api", lambda: (fake, "acme"))
        return fake
    return use


# ---- the request ---------------------------------------------------------------------------------------------------------

def test_the_request_is_data_only_and_follows_its_schema(tmp_path):
    root = _root(tmp_path)
    q = _row(root)
    req = _prepared(root, q)
    _check(req, REQUEST_SCHEMA)
    assert req["engine"] == "postgres" and req["table"] == "album_photo" and len(req["sizes"]) == 3
    assert {d["name"].split(".")[-1] for d in req["definitions"]} >= {"album_photo", "photo"}
    text = json.dumps(req)
    assert "def album_photos" not in text and str(root) not in text      # no code of the repository, no local path
    assert SZ.clean_request(req) == SZ.clean_request(json.loads(text))


@pytest.mark.parametrize("change, why", [
    (lambda r: r.update(engine="mysql"), "engine"),
    (lambda r: r.update(sizes=[10, 20, 30, 40, 50, 60]), "sizes"),
    (lambda r: r.update(sizes=["10"]), "sizes"),
    (lambda r: r.update(table="nothere"), "table"),
    (lambda r: r["definitions"][0].update(name="x; DROP"), "definitions"),
    (lambda r: r.update(version="16 && rm"), "version"),
    (lambda r: r["statement"].update(sql=""), "statement"),
    (lambda r: r["statement"].update(params={"bad name": 1}), "params"),
    (lambda r: r.update(list_len=0), "list_len"),
    (lambda r: r.update(schema_version=2), "schema_version"),
    (lambda r: r["profile"].update(tables="x"), "profile"),
])
def test_a_request_that_is_not_one_is_refused_before_anything_runs(tmp_path, change, why):
    root = _root(tmp_path)
    req = _prepared(root, _row(root))
    change(req)
    with pytest.raises(SZ.Cannot, match=why):
        SZ.clean_request(req)


def test_the_bounds_are_capped_by_the_runners_settings(tmp_path):
    root = _root(tmp_path)
    req = _prepared(root, _row(root))
    req["settings"].update(sizes_max_rows=10 ** 9, sizes_max_s=99999, sizes_max_gb=-1)
    got = SZ.clean_request(req, {"sizes_max_rows": 50_000, "sizes_max_s": 120, "sizes_max_gb": 2})
    assert got["settings"]["sizes_max_rows"] == 50_000 and got["settings"]["sizes_max_s"] == 120 and got["settings"]["sizes_max_gb"] == 2.0
    assert "extra" not in SZ.clean_request({**req, "extra": "x"})


# ---- local and hosted read alike ----------------------------------------------------------------------------------------

def test_local_and_runner_runs_of_the_same_measures_read_in_the_same_words(tmp_path, monkeypatch, console):
    root = _root(tmp_path)
    q = _row(root)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    monkeypatch.setattr(SZ, "measure", lambda req, log=None, caps=None: _answer())
    local = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    console(FakeConsole({"state": "done", "final": True, "record": {"status": "done", "answer": _answer()}}))
    hosted = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    (a,), (b,) = local["recorded"], hosted["recorded"]
    assert a["result"] == b["result"] and a["outcome"] == b["outcome"] and a["basis"] == b["basis"] == "shown" and b["by"] == "codecop"
    assert a["evidence"]["limit"] == b["evidence"]["limit"]
    assert b["evidence"]["run"]["where"] == "runner" and "where" not in a["evidence"]["run"]
    assert HS.ON_RUNNER in hosted["answer"] and HS.ON_RUNNER not in local["answer"]
    assert hosted["item"]["words"] == local["item"]["words"]


# ---- pending, no second post, picked up ------------------------------------------------------------------------------------

def test_a_slow_runner_leaves_the_row_pending_and_the_next_call_picks_the_answer_up(tmp_path, monkeypatch, console):
    root = _root(tmp_path)
    q = _row(root)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    ran_here = []
    monkeypatch.setattr(SZ, "run", lambda *a, **k: ran_here.append(1))
    fake = console(FakeConsole({"state": "sent", "final": False, "record": None},
                               then=[{"state": "running", "final": False, "record": {"status": "running"}}]))
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    assert not got["recorded"] and got["cannot"][0].get("pending") and HS.PENDING in got["answer"]
    assert "not proven here" not in got["answer"]
    (entry,) = HS.pending(root).values()
    assert entry["ask"] == "ask_0123456789ab" and entry["item"] == q["id"]
    again = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)        # still running: read again, never posted twice
    assert len(fake.posts) == 1 and len(fake.gets) == 1 and again["cannot"][0].get("pending")
    fake.then = [{"state": "done", "final": True, "record": {"status": "done", "answer": _answer()}}]
    doc = proofs.what_to_prove(root)                                       # what_to_prove picks it up
    row = next(it for it in doc["items"] if it["id"] == q["id"])
    recs = [r for r in store.load(root) if r.get("type") == "proof" and r["item"] == q["id"]]
    assert len(recs) == 1 and recs[0]["by"] == "codecop" and recs[0]["evidence"]["run"]["where"] == "runner"
    fig = next(p for p in row["proof"] if p["state"] == rules.FIGURES_STATE)
    assert fig["basis"] == "shown" and fig["by"] == "codecop" and not HS.pending(root) and not ran_here
    assert len(fake.posts) == 1


def test_a_changed_row_drops_its_old_pending_ask(tmp_path, monkeypatch, console):
    root = _root(tmp_path)
    q = _row(root)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    fake = console(FakeConsole({"state": "queued", "final": False, "record": None}))
    proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    entries = HS.pending(root)
    (key,) = entries
    entries["other"] = dict(entries.pop(key), fingerprint="old")
    HS._save(root, entries)
    proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    assert len(fake.posts) == 2 and list(HS.pending(root)) == [key]


# ---- fallback ------------------------------------------------------------------------------------------------------------

def test_no_runner_falls_back_to_this_machine_and_says_so(tmp_path, monkeypatch, console):
    from codecop import client
    root = _root(tmp_path)
    q = _row(root)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    monkeypatch.setattr(SZ, "measure", lambda req, log=None, caps=None: _answer())

    class Refusing:
        def request(self, *a, **k):
            raise client.ApiError(503, "no_runner", "No CodeCop runner is online to measure it.")
    console(Refusing())
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    (rec,) = got["recorded"]
    assert "where" not in rec["evidence"]["run"]
    assert "Measured on this machine: CodeCop's runner could not take it (no CodeCop runner is online)." in got["answer"]


def test_no_runner_and_no_container_runtime_reads_not_measured_with_both_reasons(tmp_path, monkeypatch, console):
    from codecop import client
    root = _root(tmp_path)
    q = _row(root)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])

    def no_runtime(*a, **k):
        raise SZ.Cannot("No container runtime is running. Install and start Docker or Podman")
    monkeypatch.setattr(SZ, "run", no_runtime)

    class Refusing:
        def request(self, *a, **k):
            raise client.ApiError(0, "unreachable", "Cannot reach http://console.test")
    console(Refusing())
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    (c,) = got["cannot"]
    assert c["why"] == ("CodeCop could not run the sizes itself: CodeCop's runner could not take it (the console cannot be reached), "
                        "and on this machine: No container runtime is running. Install and start Docker or Podman")


def test_what_the_runners_sandbox_says_about_the_statement_is_the_answer_not_a_fallback(tmp_path, monkeypatch, console):
    root = _root(tmp_path)
    q = _row(root)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    monkeypatch.setattr(SZ, "run", lambda *a, **k: pytest.fail("ran here"))
    console(FakeConsole({"state": "failed", "final": True, "reason": "x",
                         "record": {"status": "failed", "cannot": "the sandbox's server refused the statement: syntax error"}}))
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    assert got["cannot"][0]["why"] == "CodeCop could not run the sizes itself: the sandbox's server refused the statement: syntax error"


def test_local_by_setting_or_not_signed_in(tmp_path, monkeypatch):
    class Remote:
        server, org, settings = "http://console.test", "acme", {"remote": True}
    monkeypatch.setattr(HS, "_REMOTE", Remote())
    monkeypatch.setattr("codecop.client.load_token", lambda server: "tok")
    assert HS.where({}) == "hosted" and HS.where({"sizes_where": "hosted"}) == "hosted"
    assert HS.where({"sizes_where": "local"}) == "local"
    monkeypatch.setattr("codecop.client.load_token", lambda server: None)
    assert HS.where({}) == "local"
    monkeypatch.setattr(HS, "_REMOTE", None)
    assert HS.where({}) == "local"
    assert proofs.settings_of({"prove": {"sizes_where": "local"}})["sizes_where"] == "local"


# ---- the runner's side: `codecop assist serve --sizes` ---------------------------------------------------------------------

def test_the_sizes_inbox_measures_each_ask_and_says_why_it_could_not(tmp_path, monkeypatch):
    out = tmp_path / "out"
    inbox = out / "assist" / "inbox"
    inbox.mkdir(parents=True)
    seen = []

    def measure(req, log=None, caps=None):
        seen.append(caps)
        if req.get("table") == "bad":
            raise SZ.Cannot("the sandbox's server refused the statement: syntax error")
        return _answer()
    monkeypatch.setattr(SZ, "measure", measure)
    (inbox / "ask_000000000001.json").write_text(json.dumps({"id": "ask_000000000001", "kind": "sizes", "inputs": {"request": {"table": "t"}}}))
    (inbox / "ask_000000000002.json").write_text(json.dumps({"id": "ask_000000000002", "kind": "sizes", "inputs": {"request": {"table": "bad"}}}))
    (inbox / "ask_000000000003.json").write_text(json.dumps({"id": "ask_000000000003", "kind": "check", "inputs": {}}))
    caps = {"sizes_max_rows": 1000, "idle_s": 60}
    for p in sorted(inbox.glob("*.json")):
        assist_serve.take_sizes(out, p, caps)
    from codecop import assist
    one, two = assist.load(out, "ask_000000000001"), assist.load(out, "ask_000000000002")
    assert one["status"] == "done" and one["kind"] == "sizes" and one["answer"]["points"][0]["size"] == 10_000
    assert two["status"] == "failed" and two["cannot"].startswith("the sandbox's server refused")
    assert (inbox / "bad" / "ask_000000000003.json").exists() and seen == [caps, caps]


def test_the_sizes_inbox_ends_when_idle(tmp_path, monkeypatch):
    monkeypatch.setattr(assist_serve, "sizes_caps", lambda: {"idle_s": 0.3})
    assert assist_serve.serve_sizes(tmp_path / "out") == 0
    state = json.loads((tmp_path / "out" / "assist" / "sandbox.json").read_text())
    assert state["state"] == "stopped" and state["stopped_reason"] == "idle"


def test_an_ask_no_runner_took_is_cancelled_after_a_while_and_the_sizes_run_here(tmp_path, monkeypatch, console):
    root = _root(tmp_path)
    q = _row(root)
    monkeypatch.setattr("codecop.proofs.sandbox.prove_query", lambda *a, **k: [])
    monkeypatch.setattr(SZ, "measure", lambda req, log=None, caps=None: _answer())
    fake = console(FakeConsole({"state": "queued", "final": False, "record": None}))
    first = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    assert first["cannot"][0].get("pending")
    entries = HS.pending(root)
    for e in entries.values():
        e["posted"] = "2026-01-01T00:00:00Z"
    HS._save(root, entries)
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    assert got["recorded"] and "CodeCop's runner could not take it (no runner took it within 2 minutes)" in got["answer"]
    assert any(b == {} for b in fake.posts[1:]) and not HS.pending(root)
