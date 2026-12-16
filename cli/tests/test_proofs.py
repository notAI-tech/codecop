"""The proof list's shared rules and record contract (proofs/store.py, schemas/proof.schema.json)."""

import json
from pathlib import Path

import re

import pytest

from codecop.proofs import sandbox, store

SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "schemas" / "proof.schema.json").read_text())
D = SCHEMA["$defs"]


def valid(rec: dict) -> None:
    """The record against the schema's required keys, enums, patterns and its claimed/by rule (no validator library here)."""
    part = D[rec["type"]]
    props = {**D["common"]["properties"], **part["properties"]}
    for k in D["common"]["required"] + part["required"]:
        assert k in rec, k
    for k, v in rec.items():
        assert k in props, k
        spec = props[k]
        if "enum" in spec:
            assert v in spec["enum"], (k, v)
        if "pattern" in spec:
            assert re.match(spec["pattern"], v), (k, v)
        if "const" in spec:
            assert v == spec["const"], (k, v)
    for k in D["at"]["required"]:
        assert k in rec["at"]
    if rec["type"] == "proof":
        assert set(rec["evidence"]) <= set(part["properties"]["evidence"]["properties"])
        allowed = part["then"] if rec["basis"] == part["if"]["properties"]["basis"]["const"] else part["else"]
        by = allowed["properties"]["by"]
        assert rec["by"] in (by.get("enum") or [by["const"]])


ITEM = {"id": "q_0123456789ab", "slot": "slot1", "kind": "query", "where": "a.py:3", "must_show": ["reads no more"], "fingerprint": "f1"}
CHANGE = {"commit": "c" * 40, "dirty": False}


def _rec(tmp_path, **kw):
    item = {**ITEM, **kw.pop("item", {})}
    if kw.pop("blocker", False):
        return store.blocker(tmp_path, CHANGE, item, None, "cannot run here", "agent")
    return store.proof(tmp_path, CHANGE, item, "reads no more", **kw)


# what was recorded, the item now -> the row's status, whether it counts as proof, and with require_shown
RULES = [
    ("codecop ran it", dict(basis="shown", by="codecop"), {}, "shown", True, True),
    ("codecop read the lines", dict(basis="read", by="codecop"), {}, "shown", True, True),
    ("an agent's recording is claimed, not shown", dict(basis="claimed", by="agent"), {}, "claimed", True, False),
    ("a person's recording is claimed too", dict(basis="claimed", by="person"), {}, "claimed", True, False),
    ("a trade-off is not shown", dict(basis="shown", by="codecop", outcome="trade_off"), {}, "trade_off", True, True),
    ("a check that does not hold is not proof", dict(basis="shown", by="codecop", outcome="does_not_hold"), {}, "not_shown", False, False),
    ("stale is not proven", dict(basis="shown", by="codecop"), {"fingerprint": "f2"}, "stale", False, False),
    ("a stale claim is stale", dict(basis="claimed", by="agent"), {"fingerprint": "f2"}, "stale", False, False),
    ("an edited statement's old proof is stale, not missing", dict(basis="shown", by="codecop", item={"id": "q_ba9876543210"}), {}, "stale", False, False),
    ("nothing recorded", None, {}, "missing", False, False),
]


@pytest.mark.parametrize("name,record,now,status,counts,counts_strict", RULES, ids=[r[0] for r in RULES])
def test_rules(tmp_path, name, record, now, status, counts, counts_strict):
    recs = [_rec(tmp_path, **dict(record))] if record is not None else []
    for strict, want in ((False, counts), (True, counts_strict)):
        it = store.apply([{**ITEM, **now}], recs, None, require_shown=strict)[0]
        assert it["proof"][0]["status"] == it["status"] == status
        assert it["done"] is want
        # the gate (ci.judge): required, a row without proof fails the check; not required, it is only reported
        from codecop.proofs import ci
        on, off = (ci.judge([it], require=r) for r in (True, False))
        assert on["failed"] is (not want) and off["failed"] is False and off["open"] == on["open"] == (0 if want else 1)
        assert not on["trade_offs"] or status == "trade_off"        # a trade-off is listed by its cost, never among plain proof
        assert (status == "trade_off") == bool(on["trade_offs"]) if want else True
    for r in recs:
        valid(r)


WRITE = {"not_checked": {"reads no more": "a write statement"}}
PROOF, FAILS = dict(basis="shown", by="codecop"), dict(basis="shown", by="codecop", outcome="does_not_hold")
ANSWER = dict(basis="claimed", by="agent", evidence={"answer": {"must_match": "a@b.com", "near_miss": "a@b", "repeat": "a", "timings": "1000: 0.1, 16000: 1.6", "ran": "yes", "result": "as expected",
                                                                 "at": "a.py:3"}}, found="nothing")
LEFT = dict(ANSWER, found="left", because="the pattern also matches the near miss")
CHECK_ON = {"kind": "check", "check": "pattern", "_required": ["pattern"]}
CHECK_OFF = {"kind": "check", "check": "pattern", "_required": ["query_figures"]}
# the records (oldest first), the item now -> the row's status and its standing. Only no_proof fails the gate. The server's
# rules test holds the same cases.
STANDING = [
    ("an agent's approval, its user confirmed: approved, never proof", [("approval", dict(by="agent", user_confirmed=True))], {}, "approved", "approved"),
    ("a person's approval", [("approval", dict(by="person"))], {}, "approved", "approved"),
    ("the item changed: the approval is stale and must be given again", [("approval", dict(by="person"))], {"fingerprint": "f2"}, "stale", "no_proof"),
    ("a later proof replaces the approval", [("approval", dict(by="person")), ("proof", PROOF)], {}, "shown", "proven"),
    ("an approval after a check that does not hold stands", [("proof", FAILS), ("approval", dict(by="person"))], {}, "approved", "approved"),
    ("a check that does not hold fails", [("proof", FAILS)], {}, "not_shown", "no_proof"),
    ("what CodeCop cannot prove today: not checked yet", [], WRITE, "not_checked", "not_checked"),
    ("a skip with a reason counts as done, never as proven", [("blocker", {})], WRITE, "blocked", "skipped"),
    ("other code, a list made before the field: not checked yet", [], {"kind": "code"}, "not_checked", "not_checked"),
    ("a skip on what CodeCop can prove counts as done too", [("blocker", {})], {}, "blocked", "skipped"),
    ("a skipped question that is not required counts as done", [("blocker", {})], CHECK_OFF, "blocked", "skipped"),
    ("a skipped Required answer stays open until a person approves it", [("blocker", {})], CHECK_ON, "blocked", "no_proof"),
    ("a blocker a person marked not needed", [("blocker", dict(resolution={"action": "not_needed", "why": "a script"}))], {}, "not_needed", "not_needed"),
    ("nothing recorded on what CodeCop can prove", [], {}, "missing", "no_proof"),
    # Check again (kind check) and a query's figures: compulsory only when their kind is listed (`_compulsory`: the setting)
    ("a Check again ask not compulsory, not answered: never fails", [], CHECK_OFF, "not_checked", "not_checked"),
    ("a compulsory Check again ask not answered fails", [], CHECK_ON, "missing", "no_proof"),
    ("an answered check is Claimed and counts", [("proof", ANSWER)], CHECK_ON, "claimed", "proven"),
    ("CodeCop ran the check again and it holds: Shown", [("proof", ANSWER), ("proof", dict(PROOF, evidence={"rerun": {"must_match": True, "near_miss": False}}))],
     CHECK_ON, "shown", "proven"),
    ("CodeCop ran the check again and it does not hold: fails", [("proof", ANSWER), ("proof", FAILS)], CHECK_ON, "not_shown", "no_proof"),
    ("a compulsory check approved with a reason", [("approval", dict(by="person"))], CHECK_ON, "approved", "approved"),
    ("a compulsory check answered, then the code changed: stale", [("proof", ANSWER)], {**CHECK_ON, "fingerprint": "f2"}, "stale", "no_proof"),
    ("a query's timings not required and not given: asked, never held against the row", [("proof", PROOF)],
     {"must_show": ["reads no more", "figures"], "_required": []}, "shown", "proven"),
    ("a query's figures compulsory and missing: fails", [("proof", PROOF)], {"must_show": ["reads no more", "figures"], "_required": ["query_figures"]},
     "missing", "no_proof"),
    # a problem the agent confirmed (found left) and did not fix: "problem confirmed, not fixed" until it is fixed or approved;
    # it fails the gate only on a compulsory Check again ask
    ("a confirmed problem on an ask not compulsory: listed first, never fails", [("proof", LEFT)], CHECK_OFF, "claimed", "confirmed"),
    ("a confirmed problem on a compulsory ask fails", [("proof", LEFT)], CHECK_ON, "claimed", "confirmed"),
    ("a confirmed problem, then the user's approval to leave it", [("proof", LEFT), ("approval", dict(by="agent", user_confirmed=True))], CHECK_ON,
     "approved", "approved"),
    ("left, not from this change: no user needed", [("proof", dict(ANSWER, found="left", because="not from this change: a.py:9 already had it"))],
     CHECK_ON, "claimed", "proven"),
    ("a confirmed problem, then the code changed: stale, not confirmed", [("proof", LEFT)], {**CHECK_ON, "fingerprint": "f2"}, "stale", "no_proof"),
    ("a confirmed problem on a row with proof: never fails", [("proof", dict(PROOF, found="left", because="reads every row"))], {}, "shown", "confirmed"),
]


@pytest.mark.parametrize("name,records,now,status,standing", STANDING, ids=[r[0] for r in STANDING])
def test_standing_and_the_gate(tmp_path, name, records, now, status, standing):
    from codecop.proofs import ci
    recs = []
    for kind, kw in records:
        if kind == "approval":
            recs.append(store.approval(tmp_path, CHANGE, ITEM, None, "the table is tiny", **kw))
        elif kind == "blocker":
            recs.append({**store.blocker(tmp_path, CHANGE, ITEM, None, "cannot run here", "agent"), **kw})
        else:
            recs.append(store.proof(tmp_path, CHANGE, ITEM, "reads no more", **kw))
    for r in recs:
        valid(r)
    recs = [c for c in (ci.clean(r, own=r["by"] == "codecop") for r in recs) if c is not None]     # as they reach a pull-request job
    assert len(recs) == len(records)
    now = dict(now)
    comp = now.pop("_required", None)
    item = {**ITEM, **now}
    if comp is not None:
        store.apply_required([item], comp)
    it = store.apply([item], recs, None)[0]
    counted = store.rules.COUNTED[standing]
    assert (it["status"], it["counted"]) == (status, counted) and it["done"] is (standing == "proven" or (standing == "confirmed" and status in ("claimed", "shown")))
    assert (it["words"] == store.rules.SKIPPED) == (standing == "skipped") == bool(it.get("skipped"))
    fails = standing == "no_proof" or (standing == "confirmed" and bool(item.get("required")))
    assert store.fails(it) is fails is it["fails"]
    on, off = (ci.judge([it], require=r) for r in (True, False))
    assert on["failed"] is fails and off["failed"] is False
    assert [on["done"], on["approved"], on["open"], on["optional"]] == [int(counted == k) for k in ("done", "approved", "open", "optional")]
    assert len(on["rows"]) == on["open"] and sum(r["fails"] for r in on["rows"]) == int(fails)
    if standing == "confirmed":
        assert it["words"] == store.CONFIRMED and any(store.CONFIRMED in x for x in ci.section(on))


def test_an_agent_approves_only_with_its_users_word(tmp_path):
    from codecop.proofs import ci
    for bad in (dict(by="agent"), dict(by="agent", user_confirmed=False), dict(by="codecop", user_confirmed=True)):
        with pytest.raises(ValueError):
            store.approval(tmp_path, CHANGE, ITEM, None, "fine", **bad)
    with pytest.raises(ValueError):
        store.approval(tmp_path, CHANGE, ITEM, None, " ", by="person")
    ok = store.approval(tmp_path, CHANGE, ITEM, None, "fine", by="agent", user_confirmed=True)
    assert ci.clean(ok) is not None and ci.clean({**ok, "user_confirmed": False}) is None
    assert ci.clean({**ok, "by": "codecop"}) is None and ci.clean({**ok, "by": "codecop"}, own=True) is None


def test_a_claim_cannot_be_recorded_as_codecops(tmp_path):
    for bad in (dict(basis="shown", by="agent"), dict(basis="claimed", by="codecop"), dict(basis="read", by="person")):
        with pytest.raises(ValueError):
            _rec(tmp_path, **bad)
    with pytest.raises(AssertionError):
        valid({**_rec(tmp_path, basis="claimed", by="agent"), "by": "codecop"})
    # proof that arrives with a change (ci.clean): the same rule, and no path of the machine that made it is kept
    from codecop.proofs import ci
    rec = _rec(tmp_path, basis="claimed", by="agent", evidence={"file": {"path": "/home/someone/shot.png", "sha256": "a" * 64, "bytes": 3, "stored": "/x/y"}})
    assert ci.clean({**rec, "by": "codecop"}) is None and ci.clean({**rec, "basis": "shown"}) is None
    kept = ci.clean(rec)
    assert kept["evidence"]["file"] == {"path": "shot.png", "sha256": "a" * 64, "bytes": 3}
    valid(kept)
    # a line that says CodeCop showed it is taken only from CodeCop's own file (what the console stored from a job),
    # never from what came with the change; and that file holds nothing but CodeCop's own
    shown = _rec(tmp_path, basis="shown", by="codecop")
    assert ci.clean(shown) is None and ci.clean(shown, own=True)["by"] == "codecop" and ci.clean(rec, own=True) is None


# the measured insert cost of a change's index -> shown only inside the rule and away from its limit
INSERT = [({"within": True, "near_limit": False, "time_ratio": 1.1}, "verified_better", "holds"),
          ({"within": True, "near_limit": True, "time_ratio": 1.4}, "verified_better", "trade_off"),
          ({"within": False, "near_limit": True, "time_ratio": 1.55}, "could_not_be_judged", "trade_off"),
          ({"within": True, "near_limit": False, "time_ratio": 1.1}, "trade_off", "trade_off")]


@pytest.mark.parametrize("ic,verdict,outcome", INSERT)
def test_insert_cost_near_or_over_the_limit_is_a_trade_off(ic, verdict, outcome):
    assert sandbox.insert_row("insert cost", {"measured": True, **ic}, {"state": verdict}, {}).get("outcome", "holds") == outcome


def test_records_live_in_the_state_dir_and_a_recording_is_hashed(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    gif = tmp_path / "a.gif"
    gif.write_bytes(b"GIF89a....")
    ev = store.attach(repo, gif, 1000, [".gif"])
    rec = store.proof(repo, CHANGE, ITEM, "reads no more", basis="claimed", by="agent", evidence={"file": ev})
    valid(rec)
    assert list(repo.iterdir()) == [] and str(tmp_path / "state") in ev["stored"] and store.load(repo) == [rec]
    with pytest.raises(ValueError):
        store.attach(repo, gif, 5, [".gif"])            # over the size setting
    with pytest.raises(ValueError):
        store.attach(repo, gif, 1000, [".png"])         # not a recording type


def test_a_new_call_to_an_unchanged_statement_is_a_row_at_the_call_site(tmp_path, monkeypatch):
    """The contract of a row reached through a new call (proofs/reach.py): where = the call site, the statement's place in
    detail.reached, its own state, counted apart in coverage; a call that only moved is not one; what cannot be followed
    is counted with the reason; the row's fingerprint follows the calling function."""
    import subprocess
    from codecop import proofs
    from codecop.proofs import reach
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)  # noqa: E731
    (repo / "app" / "__init__.py").write_text("")
    (repo / "app" / "schema.sql").write_text("CREATE TABLE events (id bigint PRIMARY KEY, sent_at timestamptz);\n")
    (repo / "app" / "store.py").write_text(
        "def unsent(cur, n):\n    cur.execute(\"SELECT id FROM events WHERE sent_at IS NULL ORDER BY id LIMIT %s\", (n,))\n    return cur.fetchall()\n\n\n"
        "def count(cur):\n    cur.execute(\"SELECT count(*) FROM events\")\n    return cur.fetchone()\n")
    (repo / "app" / "relay.py").write_text("from app.store import count\n\n\ndef size(cur):\n    return count(cur)\n\n\ndef run(cur):\n    return 0\n")
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    (repo / "app" / "relay.py").write_text(
        "from app.store import count, unsent\nfrom app.gen.client import push\n\n\ndef size(cur):\n    if cur:\n        return count(cur)\n\n\n"
        "def run(cur):\n    rows = unsent(cur, 10)\n    push(rows)\n    return len(rows)\n")
    # outside a loop: listed when the changed function calls the reading function itself (is this read needed here?)
    doc = proofs.what_to_prove(repo, "HEAD")
    got = [it for it in doc["items"] if it["kind"] == "query"]
    assert [(it["where"], it["change"], it["must_show"], it["detail"]["reached"]["statement_at"]) for it in got] == \
        [("app/relay.py:11", "new call", reach.QUERY_REACHED, "app/store.py:2")]        # `count` only moved: no row
    cov = doc["coverage"]["reached"]
    assert (cov["rows"], cov["queries"], cov["not_resolved"]) == (1, 1, {reach.WHY_FILE: 1})
    assert "1 reached through new calls" in doc["coverage"]["line"]
    # behind a helper (two calls down) it is a count, unless the caller is marked hot
    now = (repo / "app" / "relay.py").read_text()
    (repo / "app" / "relay.py").write_text("from app.store import count\n\n\ndef size(cur):\n    return count(cur)\n\n\ndef run(cur):\n    return 0\n")
    (repo / "app" / "store.py").write_text((repo / "app" / "store.py").read_text() + "\n\ndef batch(cur):\n    return unsent(cur, 10)\n")
    git("add", "-A")
    git("commit", "-q", "-m", "a helper")
    (repo / "app" / "relay.py").write_text(now.replace("from app.store import count, unsent", "from app.store import count, batch")
                                           .replace("rows = unsent(cur, 10)", "rows = batch(cur)"))
    doc = proofs.what_to_prove(repo, "HEAD")
    assert not [it for it in doc["items"] if it["kind"] == "query"] and doc["coverage"]["reached"]["not_listed"] == 1
    (repo / "codecop.toml").write_text('[heat.entries]\n"app/relay.py:run" = "hot"\n')
    hot = [it for it in proofs.what_to_prove(repo, "HEAD")["items"] if it["kind"] == "query"]
    assert len(hot) == 1 and hot[0]["why_listed"].startswith("the calling function is marked hot")
    (repo / "codecop.toml").unlink()
    (repo / "app" / "relay.py").write_text(
        "from app.store import count, unsent\nfrom app.gen.client import push\n\n\ndef size(cur):\n    if cur:\n        return count(cur)\n\n\n"
        "def run(cur):\n    rows = unsent(cur, 10)\n    push(rows)\n    return len(rows)\n")
    (repo / "app" / "relay.py").write_text((repo / "app" / "relay.py").read_text().replace("return len(rows)", "return len(rows) + 0"))
    again = [it for it in proofs.what_to_prove(repo, "HEAD")["items"] if it["kind"] == "query"]
    assert again[0]["id"] == got[0]["id"] and again[0]["fingerprint"] != got[0]["fingerprint"]


def test_a_push_sends_no_code_and_no_local_path():
    """`codecop prove push`: the body holds each item's place and fingerprint and the records; never the statement text or
    code an item carries (`detail`), never a path of this machine."""
    from codecop.proofs import push
    item = {**ITEM, "file": "a.py", "line": 3, "symbol": "f", "what": "f: reads orders", "change": "edited",
            "detail": {"sql": "SELECT secret_column FROM orders", "ddl": "CREATE INDEX secret_idx ON orders (x)"},
            "proof": [{"state": "reads no more", "status": "shown", "record": "prf_000000000001", "evidence": {"ask_path": "/home/me/x"}, "result": "0.4x"}],
            "status": "shown", "done": True}
    doc = {"change": {"commit": "c" * 40, "base_ref": "main", "base": "b" * 40, "dirty": False, "files": [{"path": "a.py"}]}, "items": [item],
           "coverage": {"files": {"changed": 1, "read": 1}, "notes": [], "line": "x"}}
    recs = [{"type": "proof", "id": "prf_000000000001", "item": ITEM["id"], "slot": "slot1", "state": "reads no more", "basis": "claimed", "by": "agent",
             "evidence": {"ask_path": "/home/me/.state/asks/a.json", "file": {"path": "/home/me/rec/a.gif", "sha256": "0" * 64, "bytes": 3, "stored": "/home/me/.state/a.gif"},
                          "lines": [{"file": "a.py", "line": 3, "text": "rows = q.all()", "sha": "ab"}]}},
            {"type": "proof", "id": "prf_000000000002", "item": "q_ffffffffffff", "slot": "another change", "state": "x", "evidence": {}}]
    body, files = push.payload(doc, recs, repo="acme/shop", branch="b", pr_number=None)
    sent = json.dumps(body)
    assert "secret" not in sent and "/home/me" not in sent and "detail" not in sent
    assert [r["id"] for r in body["records"]] == ["prf_000000000001"], "only the records of the listed items"
    assert body["records"][0]["evidence"]["file"] == {"path": "a.gif", "sha256": "0" * 64, "bytes": 3}
    assert body["records"][0]["evidence"]["lines"][0]["text"] == "rows = q.all()", "the cited line is already in the record"
    assert set(files) == {"0" * 64}


# ---- what a screen row must show, from its changed lines; one row per changed component ---------------------------------

def test_a_screen_row_asks_the_states_its_changed_lines_touch_most():
    from codecop.kinds.ui import states
    el = {"tag": "Button", "open_text": "<Button onClick={onRetry}>", "kind": "leaf"}
    comp = "const q = useQuery(); return <ul>{rows.map(r => <li>{r}</li>)}<Button onClick={onRetry}>Retry</Button></ul>"
    # nothing of the row changed but the label: only `works`; what the component could show is a hint, never asked
    must, also = states.required(el, {}, comp, 3, changed="<Button>Save all</Button>")
    assert must == ["works"] and {"loading", "error", "empty", "long text"} <= set(also)
    # an error branch and a loading branch: both asked, the one touched most first
    changed = "{counts === 'loading' ? <Skeleton /> : null}\n{counts === 'error' && <Text>Counts could not be loaded.</Text>}\n<Button onClick={() => q.refetch()}>Retry</Button>"
    must, also = states.required(el, {}, comp, 3, own="<Button onClick={onRetry}>Retry</Button>", changed=changed)
    assert must == ["works", "error", "loading"] and "empty" not in must
    # a task that adds an empty state, an error and a search text shown back: empty is asked (it was not before)
    changed = "\n".join(["const failed = query.isError && !data;", "{failed && <Alert role=\"alert\">Could not load</Alert>}",
                         "{!query.isPending && !failed && items.length === 0 && (", "<Empty title={filtered ? 'No matches' : 'Nothing to browse'}",
                         "description={`No entities match ${search.trim()}`} />"])
    must, _ = states.required(el, {}, comp, 3, changed=changed)
    assert must[0] == "works" and {"empty", "error"} <= set(must) and len(must) <= 4, must
    # a picker: keys and focus, the empty text, a trigger that shows the picked values (long text)
    changed = "\n".join(["<Combobox", "browseWhenEmpty", "emptyText={`No ${copy.label} has packages`}", "onOpenChange={setOpen}",
                         "aria-expanded={open}", "title={values.join(', ') || undefined}", "{triggerLabel(field, values)}",
                         "<span className=\"truncate\">{label}</span>"])
    must, _ = states.required(el, {}, comp, 3, changed=changed)
    assert set(must) == {"works", "keyboard", "empty", "long text"}, must
    # a new condition on a permission or a flag: the screen without it is a state; the cap holds (works + 3)
    must, _ = states.required(el, {}, comp, 3, changed="{canEdit && <Button>Edit</Button>}\n{useFlag('new-billing') && <Plan/>}")
    assert must == ["works", "canEdit off", "new-billing off"], must
    many = "\n".join(["{isLoading && <Spinner/>}", "{error && <Alert/>}", "{rows.length === 0 && <Empty/>}", "onKeyDown={move}", "<p className=\"truncate\">{name}</p>"])
    assert len(states.required(el, {}, comp, 3, changed=many)[0]) == 4


def _git_repo(tmp_path, monkeypatch, files: dict):
    import subprocess
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)  # noqa: E731
    for k, v in files.items():
        (repo / k).parent.mkdir(parents=True, exist_ok=True)
        (repo / k).write_text(v)
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    return repo


PANEL = """import React from 'react';

export function Panel({ items, onSave, onClose }) {
  return (
    <div>
      <button className="primary large" onClick={onClose} type="button">Close the panel</button>
      <button className="secondary" onClick={onSave} type="button">Save</button>
    </div>
  );
}
"""


def test_one_row_per_changed_component_and_a_moved_element_is_not_listed(tmp_path, monkeypatch):
    from codecop import proofs
    repo = _git_repo(tmp_path, monkeypatch, {"web/Panel.tsx": PANEL})
    # the close button moves below the save button (unchanged text); save gets a new handler and a new label; a new button
    (repo / "web/Panel.tsx").write_text(PANEL.replace(
        """      <button className="primary large" onClick={onClose} type="button">Close the panel</button>
      <button className="secondary" onClick={onSave} type="button">Save</button>""",
        """      <button className="secondary" onClick={() => onSave(items)} type="button">Save all</button>
      <button className="link" onClick={() => onSave([])} type="button">Clear</button>
      <button className="primary large" onClick={onClose} type="button">Close the panel</button>"""))
    doc = proofs.what_to_prove(repo, "HEAD")
    rows = [it for it in doc["items"] if it["kind"] == "screen"]
    assert len(rows) == 1 and rows[0]["symbol"] == "Panel", [it["what"] for it in rows]
    labels = [e["label"] for e in rows[0]["detail"]["elements"]]
    assert "Close the panel" not in labels and len(labels) == 2, labels
    assert any("moved or re-indented" in n for n in doc["coverage"]["notes"])
    assert rows[0]["slot"] != rows[0]["id"] and rows[0]["must_show"][0] == "works"


def test_hints_say_the_database_only_when_a_target_can_reach_a_statement_and_name_a_state_once():
    from codecop import proofs
    found = {"ctx": {"reach": {"not_resolved": {"receiver type not known": 2}, "not_resolved_db": 0},
                     "also": [("A", ["dark mode", "loading"]), ("B", ["dark mode", "loading"]), ("C", ["dark mode"])]}}
    got = proofs.hints(found, [], {"max_hints": 3})
    assert not any("database" in h for h in got) and "check what they call" in got[0]
    assert got[1] == "screen states not asked: dark mode (A, B, C); loading (A, B)"
    found["ctx"]["reach"]["not_resolved_db"] = 1
    got = proofs.hints(found, [], {"max_hints": 3})
    assert "1 new call CodeCop could not trace (receiver type not known): check what it reaches in the database" == got[0] and "check what it calls" in got[1]


# ---- the store: a sibling's records, a blocker of another base, what the agent says ------------------------------------

def test_a_siblings_record_never_reads_as_an_older_record_of_this_row(tmp_path):
    a = {**ITEM, "id": "s_aaaaaaaaaaaa", "kind": "screen", "must_show": ["works"]}
    b = {**ITEM, "id": "s_bbbbbbbbbbbb", "kind": "screen", "must_show": ["works"]}       # the same slot (the old screen rows had one)
    rec = store.proof(tmp_path, CHANGE, a, "works", basis="claimed", by="agent")
    alone = store.apply([dict(b)], [rec], None)[0]
    assert alone["status"] == "stale", "applied to one row, a sibling's record looks like an older one of its place"
    both = store.apply([dict(a), dict(b)], [rec], None)
    assert [it["status"] for it in both] == ["claimed", "missing"], "run.py applies to every row of the list at once"


def test_a_blocker_lapses_when_the_base_commit_changes(tmp_path):
    rec = store.blocker(tmp_path, {**CHANGE, "base": "b" * 40}, ITEM, None, "cannot run here", "agent")
    valid(rec)
    assert rec["at"]["base"] == "b" * 40
    same = store.apply([dict(ITEM)], [rec], None, base="b" * 40)[0]
    other = store.apply([dict(ITEM)], [rec], None, base="a" * 40)[0]
    assert same["status"] == "blocked" and other["status"] == "stale" and other["proof"][0]["why"] == store.LAPSED
    old = {**rec, "at": {k: v for k, v in rec["at"].items() if k != "base"}}
    assert store.apply([dict(ITEM)], [old], None, base="a" * 40)[0]["status"] == "blocked", "a record made before the field never lapses"


def test_found_and_because_are_what_the_agent_says_never_proof(tmp_path):
    from codecop.proofs import ci
    for bad in (dict(found="maybe", because="x"), dict(found="fixed"), dict(found="left", because="  "), dict(found=None, because="why")):
        with pytest.raises(ValueError):
            store.found_of(bad["found"], bad.get("because"))
    assert store.found_of("nothing", None) == {"found": "nothing"}
    with pytest.raises(ValueError):
        store.found_of("not useful", "x")       # not worth doing is a skip, not a finding
    item = {**ITEM, "asked_fingerprint": "f1"}
    fixed = store.said(tmp_path, CHANGE, item, "reads no more", "fixed", "the filter had no index", "agent")
    useless = store.said(tmp_path, CHANGE, item, "dark mode", "nothing", "no theme in this product", "agent")
    for r in (fixed, useless):
        valid(r)
        assert ci.clean(r) == {k: v for k, v in r.items() if k != "schema_version"} | {"schema_version": 1}
    with pytest.raises(ValueError):
        store.said(tmp_path, CHANGE, item, None, "fixed", "x", "codecop")
    it = store.apply([dict(ITEM)], [fixed, useless], None)[0]
    assert it["status"] == "missing" and it["counted"] == "open", "a say alone is never proof"
    said = {x["state"]: x for x in it["said"]}
    assert said["reads no more"]["asked"] and not said["dark mode"]["asked"], "a hint state is the agent's own"
    assert said["reads no more"]["flag"] == store.FIXED_UNCHANGED, "the item has the fingerprint it had when CodeCop asked"
    assert said["reads no more"]["words"] == "Agent says: fixed — the filter had no index"
    moved = store.apply([{**ITEM, "fingerprint": "f2"}], [fixed], None)[0]
    assert "flag" not in moved["said"][0], "the code changed since the ask: no flag"
    c = store.counts([it])
    assert {k: c["agent"][k] for k in ("asked", "nothing", "fixed", "left", "own", "fixed_unchanged", "said")} == \
        {"asked": 1, "nothing": 1, "fixed": 0, "left": 0, "own": 1, "fixed_unchanged": 1, "said": 2}
    assert store.agent_line(c) == "1 says fixed, but the code did not change", "a flagged fixed is never counted as fixed"
    # a say on a proof: the record still proves, the words ride along
    claim = store.proof(tmp_path, CHANGE, ITEM, "reads no more", basis="claimed", by="agent", found="nothing")
    valid(claim)
    it = store.apply([dict(ITEM)], [fixed, claim], None)[0]
    assert it["status"] == "claimed" and it["said"][0]["found"] == "nothing"


def test_a_fixed_screen_row_with_recordings_says_what_was_fixed_in_the_comment(tmp_path):
    from codecop.proofs import ci
    screen = {"id": "s_0123456789ab", "slot": "slot2", "kind": "screen", "where": "Panel.tsx:88", "what": "Panel: <Button> \"Retry\"",
              "must_show": ["works", "loading"], "fingerprint": "f1", "asked_fingerprint": "f0"}
    recs = [store.proof(tmp_path, CHANGE, screen, "works", basis="claimed", by="agent", found="nothing"),
            store.proof(tmp_path, CHANGE, screen, "loading", basis="claimed", by="agent", found="fixed", because="Retry was never disabled")]
    it = store.apply([dict(screen)], recs, None)[0]
    s = ci.judge([it])
    assert s["done"] == 1 and not s["rows"] and [p["problem"] for p in s["problems"]] == ["fixed"]
    why = s["problems"][0]["why"]
    assert "nothing was recorded" not in why and "Retry was never disabled" in why
    assert any("Retry was never disabled" in line for line in ci.section(s))


def test_the_agent_records_what_it_found_on_a_row_and_on_its_own(tmp_path, monkeypatch):
    from codecop import proofs
    from codecop.proofs import ci, push, run
    src = "def total(xs):\n    return sum(xs)\n\n\ndef unrelated(x):\n    return x * 2\n"
    repo = _git_repo(tmp_path, monkeypatch, {"app/__init__.py": "", "app/calc.py": src})
    (repo / "app/calc.py").write_text(src.replace("return sum(xs)", "return sum(x for x in xs if x)"))
    doc = proofs.what_to_prove(repo, "HEAD", all=True)
    row = next(it for it in doc["items"] if it["symbol"] == "total")
    with pytest.raises(run.ProveError):
        proofs.prove(repo, "app/calc.py:unrelated", base="HEAD", skip="x")        # not listed: only what was found goes there
    got = proofs.prove(repo, row["id"], "works", base="HEAD", found="fixed", because="dropped falsy values", head=None)
    assert got["recorded"][0]["type"] == "said" and store.FIXED_UNCHANGED in got["answer"]
    own = proofs.prove(repo, "app/calc.py:unrelated", None, base="HEAD", found="left", because="doubles a None")
    assert own["item"]["id"] == proofs.items.item_id("code", "app/calc.py", "unrelated", 1) and "Found on its own" in own["answer"]
    doc = proofs.what_to_prove(repo, "HEAD")
    assert [x["found"] for x in doc["own"]] == ["fixed", "left"] or [x["found"] for x in doc["own"]] == ["left", "fixed"]
    assert "1 problem fixed · 1 left" in doc["coverage"]["line"]
    # the push sends them (the item is not listed), and what reaches a pull-request job keeps them
    body, _ = push.payload(doc, store.load(repo), repo="o/r", branch="b", pr_number=None)
    sent = [r for r in body["records"] if r["type"] == "said"]
    assert len(sent) == 2 and all(r["at"]["base"] == doc["change"]["base"] for r in sent)
    kept = [ci.clean(json.loads(json.dumps(r))) for r in sent]
    assert all(k is not None and k["found"] and k["because"] for k in kept)
    s = ci.judge(doc["items"], own=doc["own"])
    assert s["agent"]["left_own"] == 1 and s["strip"]["own"] == 2, "what the agent found on its own is counted, never a row"


def test_untracked_scratch_files_are_not_part_of_the_change(tmp_path, monkeypatch):
    from codecop.proofs import change as CH
    repo = _git_repo(tmp_path, monkeypatch, {"app.py": "x = 1\n"})
    for rel in ("selfcheck_ui.mjs", "web/Panel.harness.tsx", "test-results/run.json", "app/new.py"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("y = 2\n")
    from codecop.proofs import DEFAULTS
    got = CH.read(repo, "HEAD", scratch=DEFAULTS["scratch_globs"])
    assert [f["path"] for f in got["files"]] == ["app/new.py"] and len(got["scratch"]) == 3


def test_local_pr_details_are_bounded_and_distinguish_claims_from_shown():
    from codecop.proofs import brief
    item = {"kind": "screen", "where": "web/Panel.tsx:18", "proof": [
        {"state": "empty", "status": "claimed", "by": "agent", "evidence": {"file": {"path": "/private/recording"}}},
        {"state": "works", "status": "shown", "by": "codecop", "result": "private result"},
        {"state": "error", "status": "blocked", "reason": "private reason"}]}
    malicious = {"kind": "screen", "where": "/private/source", "proof": [
        {"state": "x\n</details>@someone", "status": "stale"}]}
    text = brief.local_details([item, malicious])
    assert "web/Panel.tsx:18" in text and "Claimed | the agent" in text and "Shown | CodeCop" in text
    assert "Blocker recorded" in text and "Stale" in text
    assert "private" not in text and "@someone" not in text and text.count("</details>") == 1
    assert "10 more states omitted" in brief.local_details([item] * 20)
    assert not brief.local_details([])


def test_local_review_keeps_agent_reports_separate_and_counts_items_once():
    from codecop.proofs import brief
    fail = {"by": "codecop", "status": "not_shown", "basis": "sandbox"}
    items = [
        {"id": "screen", "proof": [fail, fail], "said": [{"found": "fixed"}]},
        {"id": "query", "proof": [{"by": "codecop", "status": "shown"}]},
        {"id": "claim", "proof": [{"by": "agent", "status": "not_shown", "basis": "claimed"}]},
        {"id": "old", "proof": [{"by": "codecop", "status": "stale"}],
         "said": [{"found": "fixed", "flag": "unchanged"}]},
    ]
    report = brief.local_review(items, [{"item": "x", "found": "fixed"}] * 2 + [{"item": "screen", "found": "fixed"}])
    solo = brief.local_details([], [{"record": "one", "found": "fixed"}, {"item": "two", "found": "left"}])
    assert "Agent reports · 1 fixed · 1 open" in solo
    assert "CodeCop checked 2 items" in report and "1 verified problem open" in report
    assert "Agent reports · 1 fixed · 1 open" in report
    assert not brief.local_review([{"proof": [{"by": "agent", "status": "claimed"}]}])


@pytest.mark.parametrize("capture", ["valid", "blank", "missing", "corrupt"])
def test_screen_proof_uses_the_failing_element_capture(tmp_path, monkeypatch, capture):
    from codecop.proofs import run
    from codecop.uirender import blank, run as renderer

    monkeypatch.setattr(store, "_ready", lambda root: tmp_path)
    monkeypatch.setattr(renderer, "render", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(blank, "stats", lambda path: None if path.name == "corrupt.png" else
                        {"top_share": 1, "colours": 1 if path.name == "blank.png" else 100})
    folder = tmp_path / "render/ui/render/home"
    folder.mkdir(parents=True)
    (folder / "desktop.png").write_bytes(b"desktop")
    if capture != "missing":
        (folder / f"{capture}.png").write_bytes(b"phone")

    def shot(name):
        return {"kind": "screenshot", "path": f"ui/render/home/{name}.png"}

    problem = {"check": "covered", "width": 390, "theme": "dark", "artifacts": [shot(capture)]}
    doc = {"asked": [{"id": "button", "state": "problem", "key": "save"}],
           "variants": [{"loaded": True, "width": 1280, "page_shot": shot("desktop")}],
           "elements": [{"key": "save", "problems": [problem]}]}
    (folder / "result.json").write_text(json.dumps(doc))
    got = run._render(tmp_path, {"id": "button", "file": "home.jsx"}, {},
                      {"targets": [{"component": "home.jsx", "id": "home"}]}, {})
    if capture == "valid":
        assert got["outcome"] == "does_not_hold"
        assert "390 px, dark" in got["result"]
        assert Path(got["evidence"]["file"]["stored"]).read_bytes() == b"phone"
    else:
        assert "cannot" in got and "evidence" not in got
