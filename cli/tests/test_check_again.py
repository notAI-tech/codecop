"""Check again (proofs/again.py, proofs/refine.py): the candidates CodeCop's readers raise on a change, the picker's strict
reading of the agent's answer, its fallback and cache, the answer forms, the query figures and their two flags, the
required gate. Small invented repositories; nothing of them is run."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codecop import proofs
from codecop.proofs import again as AG, change as CH, ci, items as IT, refine as RF, run as RUN, store


def repo(tmp: Path, base: dict, change: dict) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)

    def write(files):
        for p, t in files.items():
            f = tmp / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(t)

    def git(*a):
        subprocess.run(["git", "-C", str(tmp), *a], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    write(base)
    git("add", "-A")
    git("-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "base")
    write(change)
    return tmp


def checks(doc: dict) -> list[dict]:
    return [it for it in doc["items"] if it["kind"] == "check"]


# ---- raising, per kind ------------------------------------------------------------------------------------------------

def test_a_blocking_call_two_calls_down_from_an_async_function(tmp_path):
    root = repo(tmp_path, {"app/store.py": "import json\n\ndef read_blob(path):\n    with open(path) as fh:\n        return fh.read()\n\n"
                                           "def load_doc(path):\n    return json.loads(read_blob(path))\n",
                           "app/api.py": "async def handler(req):\n    return {}\n"},
                {"app/api.py": "from app.store import load_doc\n\nasync def handler(req):\n    doc = load_doc(req.path)\n    return doc\n"})
    got = checks(proofs.what_to_prove(root))
    assert [(c["check"], c["where"]) for c in got] == [("event_loop", "app/api.py:4")]
    assert "2 calls down" in got[0]["what"] and got[0]["detail"]["source"] == AG.SOURCE_RULE
    assert list(got[0]["detail"]["form"]) == ["largest_input", "time_at_that_size_ms", "off_the_loop", "how", "ran", "at"]


def test_the_reverse_a_changed_sync_function_an_unchanged_async_caller_reaches(tmp_path):
    root = repo(tmp_path, {"app/conv.py": "def convert(text):\n    return text.upper()\n",
                           "app/api.py": "from app.conv import convert\n\nasync def handler(req):\n    return convert(req.body)\n"},
                {"app/conv.py": "def convert(path):\n    with open(path) as fh:\n        return fh.read().upper()\n"})
    got = checks(proofs.what_to_prove(root))
    assert [(c["check"], c["where"]) for c in got] == [("event_loop", "app/api.py:4")]     # asked where the loop is stalled


def test_an_awaited_call_or_one_handed_to_a_thread_is_not_asked(tmp_path):
    root = repo(tmp_path, {"app/store.py": "def read_blob(path):\n    with open(path) as fh:\n        return fh.read()\n",
                           "app/api.py": "async def handler(req):\n    return {}\n"},
                {"app/api.py": "import asyncio\nfrom app.store import read_blob\n\nasync def handler(req):\n"
                               "    return await asyncio.to_thread(read_blob, req.path)\n"})
    assert checks(proofs.what_to_prove(root)) == []


def test_a_js_and_a_rust_async_function(tmp_path):
    js = repo(tmp_path / "js", {"src/util.js": "export function readAll(p) {\n  return fs.readFileSync(p, 'utf8');\n}\n"
                                               "export function parse(p) {\n  return readAll(p).split('\\n');\n}\n",
                                "src/api.js": "export async function handle(req) {\n  return {ok: true};\n}\n"},
              {"src/api.js": "import { parse } from './util.js';\nexport async function handle(req) {\n  const rows = parse(req.path);\n  return rows;\n}\n"})
    assert [(c["check"], c["where"]) for c in checks(proofs.what_to_prove(js))] == [("event_loop", "src/api.js:3")]
    rs = repo(tmp_path / "rs", {"src/lib.rs": "pub async fn handle(b: &[u8]) -> usize { 0 }\n"},
              {"src/lib.rs": "pub fn score(b: &[u8]) -> usize {\n    let s = std::fs::read_to_string(\"x\").unwrap();\n    s.len() + b.len()\n}\n\n"
                             "pub async fn handle(b: &[u8]) -> usize {\n    score(b)\n}\n"})
    assert [(c["check"], c["where"]) for c in checks(proofs.what_to_prove(rs))] == [("event_loop", "src/lib.rs:7")]


def test_an_async_test_helper_in_a_rust_test_module_is_not_asked(tmp_path):
    # a #[cfg(test)] mod tests inside a source file runs only under cargo test: the same call there is no question
    score = "pub fn score(b: &[u8]) -> usize {\n    let s = std::fs::read_to_string(\"x\").unwrap();\n    s.len() + b.len()\n}\n\n"
    rs = repo(tmp_path, {"src/lib.rs": "pub fn keep() {}\n"},
              {"src/lib.rs": score + "#[cfg(test)]\nmod tests {\n    use super::*;\n\n    async fn run(b: &[u8]) -> usize {\n"
                             "        score(b)\n    }\n}\n"})
    assert checks(proofs.what_to_prove(rs)) == []


def test_a_pattern_whose_literal_is_on_the_next_line(tmp_path):
    root = repo(tmp_path, {"app/p.py": "X = 1\n"}, {"app/p.py": "import re\n\nTOKEN = re.compile(\n    r\"(\\w+)+@(\\w+)+\\.com\"\n)\n"})
    got = checks(proofs.what_to_prove(root))
    assert [c["check"] for c in got] == ["pattern"]
    assert got[0]["detail"]["pattern"]["text"] == r"(\w+)+@(\w+)+\.com" and got[0]["detail"]["pattern"]["shape"]


def test_a_call_that_reaches_a_query_in_a_loop_through_the_graph(tmp_path):
    root = repo(tmp_path, {"app/repo.py": "def load(db, i):\n    return read_row(db, i)\n\ndef read_row(db, i):\n"
                                          "    return db.execute('SELECT name FROM users WHERE id = %s', (i,)).fetchone()\n",
                           "app/job.py": "def run(db, ids):\n    return []\n"},
                {"app/job.py": "from app.repo import load\n\ndef run(db, ids):\n    out = []\n    for i in ids:\n        out.append(load(db, i))\n    return out\n"})
    st = proofs.settings_of({})
    ch = CH.read(root, None, None, "", ())
    found = IT.discover(root, ch, st, {})
    assert any(it["kind"] == "loop" for it in found["items"])       # the list's own loop row asks this one: no check again
    assert AG.candidates(root, ch, found, st, [])["candidates"] == []
    found["items"] = [it for it in found["items"] if it["kind"] != "loop"]
    got = AG.candidates(root, ch, found, st, [])["candidates"]
    assert [(c["check"], c["where"]) for c in got] == [("per_item", "app/job.py:6")] and "runs a query (app/repo.py:5" in got[0]["ask"]


def test_a_request_two_calls_down_in_a_loop(tmp_path):
    root = repo(tmp_path, {"app/client.py": "import httpx\n\ndef fetch_one(i):\n    return post_it(i)\n\ndef post_it(i):\n"
                                            "    return httpx.post('/x', json={'i': i}, timeout=5)\n",
                           "app/job.py": "def run(ids):\n    return []\n"},
                {"app/job.py": "from app.client import fetch_one\n\ndef run(ids):\n    out = []\n    for i in ids:\n        out.append(fetch_one(i))\n    return out\n"})
    got = checks(proofs.what_to_prove(root))
    assert [(c["check"], c["where"]) for c in got] == [("per_item", "app/job.py:6")]


def test_repeated_calls_have_distinct_stable_check_ids_and_slots(tmp_path):
    path = "app/ping.py"
    header = "import requests\n\ndef ping(url):\n"
    call = "    requests.get(url)\n"

    def identities(name, source):
        root = repo(tmp_path / name, {path: "X = 1\n"}, {path: source})
        calls = [c for c in checks(proofs.what_to_prove(root)) if c["check"] == "timeout"]
        return [(c["id"], c["slot"]) for c in calls]

    original = identities("repeated", header + call * 4)
    assert len(original) == len({i for i, _ in original}) == len({s for _, s in original}) == 4
    assert identities("shifted", "\n\n" + header + call * 4) == original
    assert identities("single", header + call) == original[:1]


def test_legacy_candidate_cache_is_invalidated_for_repeat_checks(tmp_path, monkeypatch):
    root = repo(tmp_path, {"app/ping.py": "X = 1\n"}, {"app/ping.py": "X = 2\n"})
    change = {"base": "HEAD"}
    with monkeypatch.context() as old:
        old.setattr(RF, "RAISE_VERSION", 9)
        key = RF.change_key(root, change)
        RF.cands_save(root, key, {"candidates": [{"id": "k_old"}] * 2})
        assert RF.cands_cached(root, key)
    assert RF.cands_cached(root, RF.change_key(root, change)) is None


def test_an_outbound_call_without_a_limit_and_per_call_limits_without_a_deadline(tmp_path):
    root = repo(tmp_path, {"app/w.py": "async def step(c):\n    return 1\n", "app/ping.py": "X = 1\n"},
                {"app/w.py": "async def step(c):\n    a = await c.post('/a', timeout=10)\n    b = await c.post('/b', timeout=10)\n    return a, b\n",
                 "app/ping.py": "import requests\n\ndef ping(url):\n    return requests.get(url)\n"})
    got = {(c["check"], c["where"]) for c in checks(proofs.what_to_prove(root))}
    assert got == {("timeout", "app/ping.py:4"), ("timeout", "app/w.py:2")}


def test_rust_declarations_type_paths_and_a_client_built_with_a_limit_ask_no_time_limit(tmp_path):
    # a real pull request check asked four "no time limit" questions on a Rust worker, none real: the trait's and the impl's
    # `fn fetch(` declarations, `reqwest::StatusCode::NOT_FOUND =>` in a match, and `client.get` on a client whose builder
    # sets `.timeout(..)` in another function of the file
    src = ("use std::time::Duration;\n\npub trait ListSource {\n    fn fetch(&self, tenant: &str) -> Fut;\n}\n\n"
           "pub struct Endpoint {\n    client: reqwest::Client,\n}\n\nimpl Endpoint {\n    pub fn new() -> Self {\n"
           "        Self { client: reqwest::Client::builder().timeout(Duration::from_secs(5)).build().unwrap() }\n    }\n}\n\n"
           "async fn fetch_list(client: reqwest::Client, url: String) -> Result<u16, String> {\n    let a = 1;\n    let b = 2;\n"
           "    let c = 3;\n    let d = 4;\n    let e = 5;\n    let f = 6;\n    let g = 7;\n"
           "    let response = client.get(&url).send().await.map_err(|e| e.to_string())?;\n"
           "    match response.status() {\n        reqwest::StatusCode::NOT_FOUND => return Ok(404),\n        _ => {}\n    }\n"
           "    Ok(a + b + c + d + e + f + g)\n}\n\nimpl ListSource for Endpoint {\n    fn fetch(&self, tenant: &str) -> Fut {\n"
           "        Box::pin(fetch_list(self.client.clone(), tenant.to_string()))\n    }\n}\n")
    root = repo(tmp_path, {"src/lists.rs": "pub struct Endpoint;\n"}, {"src/lists.rs": src})
    got = [(c["check"], c["where"]) for c in checks(proofs.what_to_prove(root)) if c["check"] == "timeout"]
    assert got == [], got
    root2 = repo(tmp_path / "b", {"src/ping.rs": "pub fn x() {}\n"},
                 {"src/ping.rs": "pub async fn ping(url: &str) -> u16 {\n    reqwest::get(url).await.unwrap().status().as_u16()\n}\n"})
    assert [(c["check"], c["where"]) for c in checks(proofs.what_to_prove(root2))] == [("timeout", "src/ping.rs:2")]


def test_two_sends_through_a_helper_with_its_own_limit_and_no_deadline(tmp_path):
    root = repo(tmp_path, {"app/t.py": "def title(c, x):\n    return x\n"},
                {"app/t.py": "def send(c, x, timeout):\n    return c.chat.completions.create(model='m', messages=x, timeout=timeout)\n\n"
                             "def title(c, x):\n    try:\n        return send(c, x, 3)\n    except Exception:\n        return send(c, x, 3)\n"})
    got = [(c["check"], c["where"]) for c in checks(proofs.what_to_prove(root))]
    assert ("timeout", "app/t.py:6") in got


def test_moved_code_scores_lower_and_tests_are_never_asked(tmp_path):
    root = repo(tmp_path, {"tests/test_x.py": "def test_a():\n    pass\n"},
                {"tests/test_x.py": "import requests\n\ndef test_a():\n    requests.get('http://x')\n"})
    assert checks(proofs.what_to_prove(root)) == []


# ---- the picker ---------------------------------------------------------------------------------------------------------

CANDS = [{"id": f"k_{i:012x}", "check": "timeout", "file": "a.py", "line": i, "where": f"a.py:{i}", "symbol": "f", "ask": f"ask {i}",
          "why": "w", "cost": "c", "evidence": "", "score": 9 - i, "tier": 0, "fingerprint": f"fp{i}", "slot": f"s{i}", "rank": i} for i in range(1, 8)]


def test_the_agent_s_answer_is_read_strictly():
    out = {"asks": [{"cid": "k_000000000003", "where": "a.py:30", "ask": "Is the limit 10 s at a.py:30?"},
                    {"cid": "k_000000000003", "ask": "twice"},                          # the same id again: ignored
                    {"cid": "k_ffffffffffff", "ask": "an ask it made up"},              # not a candidate: ignored
                    {"cid": "k_000000000002", "where": "other.py:4", "ask": "a timeout moved"},    # another file: the candidate's own place
                    {"cid": "k_000000000001", "ask": ""}],                              # no words: ignored
           "dropped": [{"cid": "k_000000000004", "because": "the client sets it"}, {"cid": "nope", "because": "x"}]}
    rows, dropped = RF.validate(out, CANDS, 5)
    assert [(r["id"], r["where"], r["source"]) for r in rows] == [("k_000000000003", "a.py:30", AG.SOURCE_AGENT),
                                                                  ("k_000000000002", "a.py:2", AG.SOURCE_AGENT)]
    assert rows[0]["rule_ask"] == "ask 3" and dropped == [{"cid": "k_000000000004", "because": "the client sets it"}]
    assert RF.validate({"asks": [{"cid": c["id"], "ask": "x timeout"} for c in CANDS]}, CANDS, 5)[0].__len__() == 5     # at most check_again_max
    assert RF.validate("not json", CANDS, 5) is None and RF.validate({"rows": []}, CANDS, 5) is None


class FakeRunner:
    repo_only = False

    def __init__(self, output=None, error=None, cost=0.21, secs=18.0):
        self.output, self.error, self.cost, self.secs, self.calls = output, error, cost, secs, 0

    def available(self):
        return True

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        from codecop.agent import AgentResult
        self.calls += 1
        assert "MAY NOT add" in prompt.replace("may NOT add", "MAY NOT add") and max_budget_usd <= 2.0
        assert self.repo_only is True, "the pick reads only inside the repository"
        if self.error:
            raise self.error
        return AgentResult(output=self.output, cost_usd=self.cost, duration_s=self.secs, model="m")


def _change(tmp_path) -> dict:
    root = repo(tmp_path, {"a.py": "x = 1\n"}, {"a.py": "x = 2\n"})
    return root, CH.read(root, None, None, "", ())


def test_the_pick_is_stable_for_the_change(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    root, ch = _change(tmp_path)
    st = dict(proofs.settings_of({}), check_again_max=2)
    fake = FakeRunner({"asks": [{"cid": "k_000000000005", "where": "a.py:5", "ask": "Is the time limit at a.py:5 10 s?"}], "dropped": [
        {"cid": "k_000000000001", "because": "the client sets it"}]})
    got = RF.pick(root, ch, CANDS, st, runner=fake)
    assert (got["picked_by"], [r["id"] for r in got["rows"]], got["cost_usd"], fake.calls) == ("agent", ["k_000000000005"], 0.21, 1)
    assert "notice" not in got          # no ceremony: the cost is one quiet line
    assert RF.words(got) == "Picked by your agent · $0.21"
    again = RF.pick(root, ch, CANDS, st, runner=fake)
    assert again["cached"] and fake.calls == 1 and again["rows"][0]["ask"] == "Is the time limit at a.py:5 10 s?"
    # an edit: one candidate's words change (the same id), one disappears, a new one appears. The shown ask keeps its words;
    # the dropped one never comes back; only the new candidate goes to the agent, for the one free slot
    new = dict(CANDS[0], id="k_00000000000a", ask="ask 10", fingerprint="fp10")
    moved = [new] + [c for c in CANDS[1:] if c["id"] != "k_000000000002"]
    fake.output = {"asks": [{"cid": "k_00000000000a", "ask": "Does the call at a.py:1 wait without a limit?"}], "dropped": []}
    second = RF.pick(root, ch, moved, st, runner=fake)
    assert fake.calls == 2 and [r["id"] for r in second["rows"]] == ["k_000000000005", "k_00000000000a"]
    assert second["rows"][0]["ask"] == "Is the time limit at a.py:5 10 s?" and second["cost_usd"] == 0.42 and second["picks"] == 2
    # the shown ask is no longer raised: it stays answerable (gone), and frees a slot; new possible questions appeared, so
    # the agent picks again (at most agent_pick_max_passes passes a change, then CodeCop's order)
    third_c = [c for c in moved if c["id"] != "k_000000000005"] + [dict(CANDS[0], id="k_00000000000b", ask="ask 11", fingerprint="fp11", score=9)]
    fake.output = {"asks": [{"cid": "k_00000000000b", "ask": "Is there a time limit on the call at a.py:1?"}], "dropped": []}
    third = RF.pick(root, ch, third_c, st, runner=fake)
    assert fake.calls == 3 and [(r["id"], bool(r.get("gone"))) for r in third["rows"]] == [
        ("k_000000000005", True), ("k_00000000000a", False), ("k_00000000000b", False)]
    assert third["rows"][2]["ask"] == "Is there a time limit on the call at a.py:1?" and third["cost_usd"] == 0.63, "the change's picks add up"
    # past agent_pick_max_passes, new possible questions go in CodeCop's order
    fourth = RF.pick(root, ch, third_c + [dict(CANDS[0], id="k_00000000000d", score=9)], dict(st, check_again_max=3, agent_pick_max_passes=3),
                     runner=fake)
    assert fake.calls == 3 and "3 picks a change" in fourth["fallback"] and fourth["rows"][-1]["id"] == "k_00000000000d"
    # prove never starts the agent and adds nothing while it is on
    assert [r["id"] for r in RF.pick(root, ch, third_c + [dict(CANDS[0], id="k_00000000000c")], st, allow_agent=False, runner=fake)["rows"]] == [
        "k_000000000005", "k_00000000000a", "k_00000000000b", "k_00000000000d"]


def test_the_picker_keeps_what_codecop_s_analysis_found_and_the_ask_s_kind():
    kept = dict(CANDS[6], check="pattern", kept="CodeCop's regex analysis found a nested quantifier", ask="Name one text it must match")
    cands = CANDS[:6] + [kept]
    out = {"asks": [{"cid": "k_000000000001", "ask": "Is the limit 10 s at a.py:1?"},
                    {"cid": "k_000000000007", "ask": "Does this regex run on the event loop for 1 MB bodies?"}],      # another subject
           "dropped": [{"cid": "k_000000000007", "because": "does a few linear regex scans"}]}
    rows, dropped = RF.validate(out, cands, 5)
    assert [(r["id"], r["ask"]) for r in rows] == [("k_000000000007", "Name one text it must match"), ("k_000000000001", "Is the limit 10 s at a.py:1?")]
    assert dropped == []            # a candidate kept by rule is never dropped
    rows, _ = RF.validate({"asks": [{"cid": "k_000000000001", "ask": "Is the limit 10 s?"}], "dropped": []}, cands, 1)
    assert [(r["id"], r["source"]) for r in rows] == [("k_000000000007", AG.SOURCE_RULE)]     # it takes the slot over an unverified one


@pytest.mark.parametrize("fake", [FakeRunner(error=RuntimeError("timed out")), FakeRunner({"asks": "nope"})], ids=["fails", "unreadable"])
def test_a_failed_pick_falls_back_to_codecop_s_order_and_says_so(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    root, ch = _change(tmp_path)
    got = RF.pick(root, ch, CANDS, proofs.settings_of({}), runner=fake)
    assert got["picked_by"] == "rule" and "CodeCop's own order" in got["fallback"]
    assert [r["id"] for r in got["rows"]] == [c["id"] for c in AG.pick_mechanical(CANDS, 5)]
    assert "Picked by CodeCop's rules (your agent's pick did not finish" in RF.words(got)
    RF.pick(root, ch, CANDS, proofs.settings_of({}), runner=fake)
    assert fake.calls == 1          # the failed pick is cached too: no second spend on the same list


def test_the_default_follows_whether_an_agent_is_installed(monkeypatch):
    monkeypatch.delenv("CODECOP_PROVE_REFINE")
    from codecop import agent
    monkeypatch.setattr(agent.ClaudeRunner, "available", lambda self: False)
    assert RF.mode_of({"agent_pick": ""})[0] == "off"
    monkeypatch.setattr(agent.ClaudeRunner, "available", lambda self: True)
    assert RF.mode_of({"agent_pick": ""})[0] == "agent" and RF.mode_of({"agent_pick": False})[0] == "off"
    assert RF.mode_of(proofs.settings_of({"prove": {"agent_pick": False}}))[0] == "off"


def test_the_mechanical_order():
    picked = AG.pick_mechanical(CANDS, 5)
    assert [c["score"] for c in picked] == [8, 7, 6, 5]           # nothing under 5; at most two of a kind before the rest
    mixed = [dict(c, check=k) for c, k in zip(CANDS, ["timeout", "timeout", "timeout", "pattern", "per_item", "pattern", "pattern"])]
    assert [c["id"][-1] for c in AG.pick_mechanical(mixed, 3, 0)] == ["1", "2", "4"]


# ---- the answer form and the figures --------------------------------------------------------------------------------------

def test_an_answer_is_checked_against_its_form():
    ok = AG.answer_of("per_item", {"items_at_most": 500, "calls_per_item": "1 query", "batched": "no: one per id", "ran": True, "at": "a.py:9"})
    assert ok == {"items_at_most": 500, "calls_per_item": "1 query", "batched": "no", "ran": "yes", "at": "a.py:9"}
    for bad, words in ((dict(ok, extra="x"), "not fields of this question's answer: extra; its fields are: items_at_most"),
                       ({k: v for k, v in ok.items() if k != "ran"}, "missing fields: ran"), (dict(ok, batched="maybe"), "`batched` is yes or no"),
                       (dict(ok, at="somewhere"), "`at` is file:line")):
        with pytest.raises(ValueError, match=words.replace("(", r"\(")):
            AG.answer_of("per_item", bad)


def _size(n, p50, p95=None, plan="Index Scan using orders_user_idx", **more):
    return {"size": n, "rows": {"orders": n}, "data": "generated", "runs": 20, "p50_ms": p50, "p95_ms": p95 if p95 is not None else p50 * 1.5,
            "rows_returned": 10, "result_bytes": 900, "temp_bytes": 0, "plan": plan, **more}


FIG = {"grows": "as named", "statement": "prepared", "command": "pytest tests/test_orders.py -k slow",
       "sizes": [_size(1_000, 4), _size(10_000, 40), _size(100_000, 400)]}


def test_figures_are_checked_and_flagged():
    got = AG.figures_of(FIG)
    s0 = FIG["sizes"][0]
    for bad, words in ((dict(FIG, sizes=[dict(s0, p95_ms=1)] + FIG["sizes"][1:]), "p95_ms is at least"),
                       (dict(FIG, sizes=[dict(s0, data="prod")] + FIG["sizes"][1:]), "data is one of"),
                       (dict(FIG, sizes=[dict(s0, plan="not obtained")] + FIG["sizes"][1:]), "plan"),
                       (dict(FIG, speed=1), "not fields of a query's answer: speed"),
                       (dict(FIG, sizes=[{k: v for k, v in s0.items() if k != "runs"}] + FIG["sizes"][1:]), "missing runs"),
                       (dict(FIG, sizes=[dict(s0, p95_ms=40)] + FIG["sizes"][1:]), "is noisy: its p95 is 10.0× its p50"),
                       (dict(FIG, sizes=FIG["sizes"][::-1]), "grow strictly"), (dict(FIG, sizes=FIG["sizes"][:2]), "measure three sizes"),
                       (dict(FIG, statement="sometimes"), "prepared .* or literal")):
        with pytest.raises(ValueError, match=words):
            AG.figures_of(bad)
    with pytest.raises(ValueError, match="orders has 100 rows counted, fewer than the size 1,000"):
        AG.figures_of(dict(FIG, sizes=[dict(s0, rows={"orders": 100})] + FIG["sizes"][1:]), {"table": "orders", "counts": "rows"})
    assert AG.figures_of(dict(FIG, sizes=[dict(s0, plan="not obtained: no database on this machine")] + FIG["sizes"][1:]))["sizes"][0]["plan"].startswith("not obtained")
    cross = AG.figures_cross(got, {"rows_read": 90_000, "table_rows": 100_000, "rows_returned": 10}, {"orders": (2_000_000, "stated size")})
    assert cross["flags"] == ["the plan says an index, but the sandbox read 90% of the table's rows", "orders: tested on 100,000 rows; the stated size is 2,000,000"]
    line = AG.figures_words(got, cross)
    assert line.startswith("Agent measured 3 sizes [claimed]: `this query`: holds up to about 250,000 rows (1,000 / 10,000 / 100,000 → 4.0 / 40.0 / 400 ms;")
    assert "· CodeCop ran it again: read 90,000 of 100,000 generated rows, returned 10 [sandbox]" in line
    assert AG.figures_cross(got, {"rows_read": 30, "table_rows": 1_000_000}, {"orders": (200_000, "stated size")})["flags"] == []


def test_a_pattern_answer_is_run_again_where_codecop_can(tmp_path):
    info = {"text": r"^[a-z]+@[a-z]+\.com$", "engine": "python", "flags": "", "mode": "search"}
    assert AG.rerun_pattern(info, "bob@ex.com", "bob@ex.org")["ok"] is True
    assert AG.rerun_pattern(info, "bob@ex.com", "bob@ex.com")["words"] == "it also matches the near miss"
    assert AG.rerun_pattern({**info, "engine": "node", "flags": "i"}, "BOB@EX.COM", "x")["ok"] is True
    assert AG.rerun_pattern({**info, "engine": "go"}, "a", "b") is None                    # not run here: the agent's word stands
    assert AG.rerun_pattern({**info, "engine": "node", "text": r"\p{L}+"}, "a", "b") is None


# ---- prove and the gate ---------------------------------------------------------------------------------------------------

LONG = {"repeat": "b", "timings": "1000: 0.01, 16000: 0.2"}        # the long near miss of a Pattern answer


def _pattern_repo(tmp_path) -> Path:
    return repo(tmp_path, {"app/p.py": "X = 1\n"}, {"app/p.py": "import re\n\nTOKEN = re.compile(r\"^[a-z]+@[a-z]+\\.com$\")\n"})


def test_prove_an_answer_then_the_gate(tmp_path, monkeypatch):
    root = _pattern_repo(tmp_path)
    (root / "codecop.toml").write_text('[prove]\nrequired = ["pattern"]\n')
    subprocess.run(["git", "-C", str(root), "add", "codecop.toml"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "toml"], check=True)
    doc = proofs.what_to_prove(root)
    (k,) = checks(doc)
    assert k["required"] and k["counted"] == "open" and k["words"] == "No proof yet"
    assert ci.judge(doc["items"], require=True)["failed"] and ci.judge(doc["items"], require=False)["failed"] is False
    with pytest.raises(RUN.ProveError, match="say what the question led to"):
        proofs.prove(root, k["id"], answer={"must_match": "a@b.com", "near_miss": "a@b.org", **LONG, "ran": "yes", "result": "ok", "at": "app/p.py:3"})
    got = proofs.prove(root, k["id"], answer={"must_match": "a@b.com", "near_miss": "a@b.org", **LONG, "ran": "yes", "result": "ok", "at": "app/p.py:3"},
                       found="nothing")
    assert [r["by"] for r in got["recorded"]] == ["agent", "codecop"] and got["item"]["proof"][0]["words"] == "Shown"
    doc = proofs.what_to_prove(root)
    s = ci.judge(doc["items"], require=True)
    assert not s["failed"] and s["strip"]["asked"] == s["strip"]["answered"] == 1 and s["open"] == 0
    assert any("Asked 1 · Answered 1 · Problems found 0" in x for x in ci.section(s))


def test_a_question_not_required_never_fails_the_gate(tmp_path):
    root = _pattern_repo(tmp_path)
    doc = proofs.what_to_prove(root)
    (k,) = checks(doc)
    assert not k["required"] and k["counted"] == "optional" and k["optional"] and k["words"] == "No proof yet"
    assert not ci.judge(doc["items"], require=True)["failed"]
    with pytest.raises(RUN.ProveError, match="has no answer form"):
        proofs.prove(root, "app/p.py:TOKEN", answer={}, found="nothing")
    with pytest.raises(RUN.ProveError, match="not fields of this question's answer"):
        proofs.prove(root, k["id"], answer={"must": 1}, found="nothing")


def test_a_new_read_is_answered_with_its_timings(tmp_path):
    root = repo(tmp_path, {"app/q.py": "def a(db):\n    return 1\n"},
                {"app/q.py": "def a(db):\n    return db.execute('SELECT id, name FROM users WHERE email = %s', ('x',)).fetchall()\n"})
    doc = proofs.what_to_prove(root)
    (q,) = [it for it in doc["items"] if it["kind"] == "query"]
    assert q["must_show"] == ["reads no more", IT.FIGURES]
    assert q["detail"]["limit"]["grows"] == "rows in users" and q["detail"]["limit"]["sizes"] == [10_000, 100_000, 1_000_000]
    fig = {**FIG, "sizes": [dict(s, rows={"users": s["size"]}) for s in FIG["sizes"]]}
    got = proofs.prove(root, q["id"], answer=fig)
    assert got["recorded"][0]["basis"] == "claimed" and "Agent measured 3 sizes [claimed]: `a`: holds up to about" in got["answer"]
    assert "Expected: not recorded, so no verdict" in got["answer"] and got["recorded"][0]["evidence"]["limit"]["verdict"] == "open"
    again = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"][0]
    assert again["figures"]["figures"]["sizes"][0]["p50_ms"] == 4 and next(p for p in again["proof"] if p["state"] == "figures")["status"] == "claimed"


def test_the_push_carries_check_rows(tmp_path):
    from codecop.proofs import push
    root = _pattern_repo(tmp_path)
    doc = proofs.what_to_prove(root)
    body, _ = push.payload(doc, store.load(root), repo="o/r", branch="b", pr_number=None)
    (k,) = [it for it in body["list"]["items"] if it["kind"] == "check"]
    assert k["check"] == "pattern" and list(k["ask"]["form"]) == list(AG.FORMS["pattern"]) and k["ask"]["source"] == AG.SOURCE_RULE
    assert "detail" not in k and body["list"]["check_again"]["picked_by"] == "rule"
    json.dumps(body)


# ---- the end-to-end findings: what an agent hit with the built feature ------------------------------------------------

def test_at_and_where_set_take_what_agents_write_and_echo_a_refusal(tmp_path):
    root = repo(tmp_path, {"src/a.py": "x = 1\n" * 500}, {})
    ok = {"limit": "10", "where_set": "src/a.py:256,264,468.", "on_expiry": "an error", "ran": "no", "at": "see src/a.py:3-9,"}
    assert AG.answer_of("timeout", ok, root)["where_set"] == "src/a.py:256,264,468."
    assert AG.answer_of("timeout", dict(ok, at="repo-name/src/a.py:12 (read)"), root)       # an agent's own prefix folder
    (root / "pkg/db").mkdir(parents=True)
    (root / "pkg/db/x.py").write_text("y = 1\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    assert AG.in_repo(root, "db/x.py") and not AG.in_repo(root, "lib/x.py")      # leading folders left out
    ran = dict(ok, ran="yes", at="/tmp/scratch/checks/probe_timeout.py (outside the repository)")    # what was run may be anywhere
    assert AG.answer_of("timeout", ran, root)["at"].startswith("/tmp/scratch")
    for bad, words in ((dict(ok, at="src/a.py request_json"), "got 'src/a.py request_json'; for example `src/app.py:42`"),
                       (dict(ok, where_set="/tmp/x.py:3"), "the paths given are not files of this repository"),
                       (dict(ok, ran="yes", at="e.g. 1.5 times faster"), "path of the script you ran")):
        with pytest.raises(ValueError, match=words.replace("(", r"\(").replace(".", r"\.")):
            AG.answer_of("timeout", bad, root)
    assert AG.cites("a.py:3-9, b.ts:4,7;") == [("a.py", "3-9"), ("b.ts", "4,7")]


def test_a_pattern_answer_is_run_only_on_test_strings_of_the_pattern_s_own_question(tmp_path):
    root = _pattern_repo(tmp_path)
    (k,) = checks(proofs.what_to_prove(root))
    prose = {"must_match": "a long string, e.g. 'a' repeated 50,000 times", "near_miss": "x", "repeat": "x", "timings": "not timed: nothing runs here", "ran": "no", "result": "-", "at": "app/p.py:3"}
    got = proofs.prove(root, k["id"], answer=prose, found="nothing")
    assert [r["by"] for r in got["recorded"]] == ["agent"] and "CodeCop did not run your two texts" in got["answer"]
    # ... but it still times the pattern itself, and says so beside the answer (the row stays the agent's word)
    assert "CodeCop timed it on a near miss of growing length" in got["answer"] and "It stays your word." in got["answer"]
    assert "CodeCop timed it" in got["recorded"][0]["evidence"]["cross"]["codecop"]
    assert got["item"]["words"] == "Claimed"
    plain = dict(prose, must_match="bob@ex.com", near_miss="bob@ex.org", repeat="b")
    got = proofs.prove(root, k["id"], answer=plain, found="nothing")
    assert "Shown: CodeCop ran it again on your two texts" in got["answer"]
    assert AG.test_string("Bearer abc.def") and not AG.test_string("line one\nline two") and not AG.test_string("x" * 400)


def test_found_left_asks_for_a_fix_or_the_user_s_approval(tmp_path):
    root = _pattern_repo(tmp_path)
    (k,) = checks(proofs.what_to_prove(root))
    ans = {"must_match": "bob@ex.com", "near_miss": "bob@ex.org", **LONG, "ran": "yes", "result": "ok", "at": "app/p.py:3"}
    got = proofs.prove(root, k["id"], answer=ans, found="left", because="it also accepts uppercase")
    assert got["answer"].startswith("You confirmed a problem. Fix it, or ask your user")
    doc = proofs.what_to_prove(root)
    (k,) = checks(doc)
    assert doc["items"][0]["id"] == k["id"] and k["counted"] == "open" and k["words"] == "Problem confirmed, not fixed"
    assert not ci.judge(doc["items"], require=True)["failed"]           # not required: helpful, never a new failure
    assert "0 problems fixed · 1 left" in doc["coverage"]["line"]
    # not from this change: only with lines the change did not touch
    with pytest.raises(RUN.ProveError, match="a line this change touched"):
        proofs.prove(root, k["id"], answer=ans, found="left", because="not from this change: app/p.py:3")
    with pytest.raises(RUN.ProveError, match="needs the lines where the problem is"):
        proofs.prove(root, k["id"], answer=ans, found="left", because="not from this change")
    with pytest.raises(RUN.ProveError, match="Next: answer the question as it is .*Do not answer found: nothing"):     # what to do next
        proofs.prove(root, k["id"], answer=ans, found="left", because="not from this change: app/p.py:3")
    with pytest.raises(RUN.ProveError, match="a line this change touched"):      # a bare file name is found too (a real run wrote one)
        proofs.prove(root, k["id"], answer=ans, found="left", because="not from this change: p.py:3")
    # the user said it may stay: approved
    proofs.prove(root, k["id"], approved="the user accepts uppercase", user_confirmed=True, found="left", because="the user accepts it")
    (k,) = checks(proofs.what_to_prove(root))
    assert k["counted"] == "approved" and k["words"] == "Approved"


def test_an_ask_whose_code_was_fixed_stays_answerable(tmp_path):
    root = _pattern_repo(tmp_path)
    (k,) = checks(proofs.what_to_prove(root))
    (root / "app/p.py").write_text("X = 1\n")       # the agent fixed it: the pattern is gone, so the candidate is no longer raised
    doc = proofs.what_to_prove(root)
    (g,) = checks(doc)
    assert g["id"] == k["id"] and g.get("gone") and g["change"] == store.GONE and not g["required"]
    ans = {"must_match": "bob@ex.com", "near_miss": "bob@ex.org", "repeat": "b", "timings": "not timed: the pattern is gone", "ran": "no", "result": "removed", "at": "app/p.py:1"}
    got = proofs.prove(root, k["id"], answer=ans, found="fixed", because="the pattern was too loose; removed")
    assert not any(x.get("flag") for x in got["item"]["said"])       # no longer raised counts as changed: never "code unchanged"
    assert store.agent_counts(checks(proofs.what_to_prove(root)))["fixed"] == 1


def test_said_fixed_resolves_the_qualified_symbol_and_never_flags_when_ambiguous(tmp_path):
    root = repo(tmp_path, {"a.py": "class A:\n    def tokenize(self):\n        return 1\n\nclass B:\n    def tokenize(self):\n        return 2\n"},
                {"a.py": "class A:\n    def tokenize(self):\n        return 1\n\nclass B:\n    def tokenize(self):\n        return 3\n"})
    got = proofs.prove(root, "a.py:tokenize", found="fixed", because="the wrong token")
    assert not any(x.get("flag") for x in got["item"]["said"])           # two functions of that name: not flagged
    got = proofs.prove(root, "a.py:A.tokenize", found="fixed", because="the wrong token")
    assert got["item"]["said"][0].get("flag") == store.FIXED_UNCHANGED      # A.tokenize did not change: flagged


def test_a_timeout_is_asked_only_for_a_new_send_or_a_new_retry_loop(tmp_path):
    same = repo(tmp_path / "same", {"app/w.py": "async def step(c, x):\n    a = await c.post('/a', timeout=10)\n    b = await c.post('/b', timeout=10)\n    return a, b\n"},
                {"app/w.py": "async def step(c, x):\n    a = await c.post('/a', json=x, timeout=10)\n    b = await c.post('/b', timeout=10)\n    return a, b\n"})
    assert checks(proofs.what_to_prove(same)) == []      # an edit that follows the unchanged calls: no new send, no new loop
    loop = repo(tmp_path / "loop", {"app/w.py": "async def step(c):\n    return await c.post('/a', timeout=10)\n"},
                {"app/w.py": "async def step(c):\n    for attempt in range(5):\n        try:\n            return await c.post('/a', json={'n': attempt}, timeout=10)\n"
                             "        except Exception:\n            pass\n"})
    assert [c["check"] for c in checks(proofs.what_to_prove(loop))] == ["timeout"]      # a new retry loop


def test_the_answer_reaches_the_agent_in_the_structured_result(tmp_path):
    from codecop import prooflist
    root = _pattern_repo(tmp_path)
    doc = prooflist.what_to_prove(root)
    (k,) = doc["questions"]["rows"]
    assert k["answer_with"].startswith('prove {"item": "' + k["id"]) and '"must_match"' in k["answer_with"]
    assert "skip" in doc["how_to_answer"] and "fix it" in doc["how_to_answer"] and k["optional"] and k["words"] == "No proof yet"
    assert "standing" not in json.dumps(doc) and "compulsory" not in json.dumps(doc)


def test_context_and_inbox_with_no_scan_and_no_server_answer_plainly(tmp_path):
    from types import SimpleNamespace
    from codecop import mcptools
    root = _pattern_repo(tmp_path)
    (root / ".codecop-learnings").mkdir()
    server = SimpleNamespace(stage=None, remote=None, root=root, settings={}, client="test")
    got = mcptools.call(server, "context", {"files": ["app/p.py"]})
    text = got["content"][0]["text"]
    assert got["isError"] is False and text.startswith("No scan of this repository yet") and "what_to_prove and prove work without a scan" in text
    got = mcptools.call(server, "inbox", {})
    assert got["isError"] is False and "nothing waiting (no scan of this repository yet, and not connected" in got["content"][0]["text"]


def test_context_with_no_scan_reads_the_notes_the_agent_wrote(tmp_path, monkeypatch):
    """`note` writes into CodeCop's state dir: a later `context` reads them there (it read the checkout's folder only, so
    an expected value the agent recorded was never shown back), names only the files and tables that have notes, and
    says when the required answers are CodeCop's default rather than codecop.toml's."""
    from types import SimpleNamespace
    from codecop import mcptools
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = _pattern_repo(tmp_path)
    server = SimpleNamespace(stage=None, remote=None, root=root, settings={}, client="test")
    got = mcptools.call(server, "note", {"kind": "expect", "item": "activity", "item_kind": "table", "path": "app/p.py",
                                         "expected": ["activity rows: up to 500,000"], "source": "user"})
    assert got["isError"] is False, got
    text = mcptools.call(server, "context", {"files": ["app/p.py", "app/other.py"], "tables": ["activity", "album"]})["content"][0]["text"]
    assert "Notes about app/p.py:" in text and "Notes about table activity:" in text and "500,000" in text
    assert "app/other.py" not in text and "table album" not in text and "newest first" not in text and ".codecop-learnings" not in text
    assert "Required answers here: A new query's timings (CodeCop's default: no codecop.toml sets [prove] required)." in text
    text = mcptools.call(server, "context", {"files": ["app/other.py"]})["content"][0]["text"]
    assert "No notes yet for these files or tables." in text


def test_connected_to_a_console_with_no_scan_the_proof_tools_stay_on_this_checkout(tmp_path, monkeypatch):
    """Connected to a console that holds no project for this repository (a real run): `prove {item, agent_name}` went to
    the server ("No repository is connected") and the row was never proven here; `context` answered only "No project in
    this organisation yet", without the checkout's notes or when to call what_to_prove; `note` went only to the server,
    so what_to_prove never saw the expected values."""
    from types import SimpleNamespace
    from codecop import mcptools
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = _pattern_repo(tmp_path)
    sent = []

    class Remote:
        message, settings = "", {}

        def state(self):
            return "ok"

        def tools(self):
            props = {"agent_name": {}, "pr_number": {}, "project": {}, "org": {}}
            return [{"name": n, "inputSchema": {"properties": props}} for n in mcptools.TOOLS]

        def call(self, name, args, agent):
            sent.append((name, dict(args)))
            return {"content": [{"type": "text", "text": "No project in this organisation yet.\nInbox: nothing waiting."}], "isError": False}

    server = SimpleNamespace(stage=None, remote=Remote(), root=root, settings={}, client="test", sync=None)
    (k,) = checks(proofs.what_to_prove(root))
    got = mcptools.call(server, "prove", {"item": k["id"], "skip": "not this change", "agent_name": "Claude Code"})
    assert not got["isError"] and not sent, got
    assert checks(proofs.what_to_prove(root))[0]["words"] == "Skipped"
    mcptools.call(server, "prove", {"item": k["id"], "pr_number": 7})
    assert sent[-1][0] == "prove", "a pull request's row is the server's"
    got = mcptools.call(server, "note", {"kind": "expect", "item": "activity", "item_kind": "table", "path": "app/p.py",
                                         "expected": ["activity rows: up to 500,000"], "source": "user"})
    assert not got["isError"] and sent[-1][0] == "note" and "Also on the console." in got["content"][0]["text"]
    text = mcptools.call(server, "context", {"files": ["app/p.py"]})["content"][0]["text"]
    assert "500,000" in text and "Next: call what_to_prove" in text and "no CodeCop server is connected" not in text
    assert text.index("Notes about app/p.py") < text.index("On the console:\nNo project in this organisation yet.")
    assert text.count("Inbox: ") == 1


def test_queries_reached_through_new_calls_outside_a_loop_are_counted(tmp_path):
    fns = "".join(f"def read_{i}(db):\n    return db.execute('SELECT a, b FROM t{i} WHERE id = 1').fetchall()\n\n" for i in range(8))
    calls = "".join(f"    read_{i}(db)\n" for i in range(8))
    root = repo(tmp_path, {"app/repo.py": fns, "app/job.py": "def run(db):\n    return 1\n"},
                {"app/job.py": "from app.repo import " + ", ".join(f"read_{i}" for i in range(8)) + "\n\ndef run(db):\n" + calls + "    return 1\n"})
    doc = proofs.what_to_prove(root)
    reached = [it for it in doc["items"] if it.get("change") == "new call"]
    # the changed function calls each reading function itself: at most 3 listed, the rest counted
    assert len(reached) == 3 and "5 unchanged queries reached through new calls, not listed (--all lists them)" in doc["coverage"]["line"]
    assert doc["coverage"]["agent"]["asked"] == sum(1 for it in doc["items"] if store.asks(it))    # rows; the unlisted are not asked
    assert len([it for it in proofs.what_to_prove(root, all=True)["items"] if it.get("change") == "new call"]) == 8


def test_the_pick_cannot_carry_a_file_out_in_its_words():
    """A planted instruction in the repository could have the agent copy a file into a question that is shown to people
    and sent to the server: such words are dropped for CodeCop's own (the pick itself stands)."""
    planted = ("Is the limit at a.py:5 10 s? AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY",
               "Is the limit 10 s? -----BEGIN OPENSSH PRIVATE KEY----- b3BlbnNzaC1rZXktdjEAAAAABG5vbmU",
               "Is the limit 10 s? " + "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0123456789abcdef",
               "Is the time limit\nline two of a file\nline three", "Is the limit 10 s? " + "x " * 300)
    for text in planted:
        rows, _ = RF.validate({"asks": [{"cid": "k_000000000003", "ask": text, "why": text}]}, CANDS, 5)
        assert [(r["ask"], r["source"], r.get("sharp_why", "")) for r in rows] == [("ask 3", AG.SOURCE_RULE, "")], text
    rows, _ = RF.validate({"asks": [{"cid": "k_000000000003", "ask": "Does src/very/long/path/to/the/module/client_factory.py:120 set a timeout?"}]},
                          CANDS, 5)
    assert rows[0]["source"] == AG.SOURCE_AGENT, "a long path is not a secret"


def test_the_pick_runs_claude_without_reads_outside_the_repository(tmp_path, monkeypatch):
    """repo_only: no --allowedTools, so Claude Code refuses a Read, Grep or Glob outside the working directory (checked
    with a real run on a scratch repository: a planted request to read a file beside it was refused). Scans keep theirs."""
    from codecop import agent
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        raise agent.AgentError("stop")
    monkeypatch.setattr(agent.subprocess, "run", run)
    r = agent.ClaudeRunner()
    for only in (True, False):
        r.repo_only = only
        with pytest.raises(agent.AgentError):
            r.run("p", {}, tmp_path, max_budget_usd=0.1, timeout_s=5)
    assert "--allowedTools" not in seen[0] and "--allowedTools" in seen[1] and seen[0][seen[0].index("--tools") + 1] == "Read,Grep,Glob"


def test_a_query_s_answer_takes_numbers_written_as_text_and_its_template_says_the_shape(tmp_path):
    """From a real run: the agent filled the template's placeholders as text ("50", "0.051") and was refused."""
    one = {**FIG["sizes"][0], "runs": "20", "p50_ms": "4", "p95_ms": "5.5", "rows_returned": "10", "rows": {"orders": "1,000"}}
    got = AG.figures_of({**FIG, "sizes": [one] + FIG["sizes"][1:]})["sizes"][0]
    assert (got["runs"], got["p95_ms"], got["rows"]) == (20, 5.5, {"orders": 1000})
    from codecop import prooflist
    tpl = json.loads(prooflist.answer_with({"id": "q_1", "kind": "query", "detail": {"limit": {"sizes": [3, 30, 300]}}}).removeprefix("prove "))["answer"]
    assert [s["size"] for s in tpl["sizes"]] == [3, 30, 300] and tpl["sizes"][0]["rows"] == {"<table>": 0} and tpl["sizes"][0]["runs"] == 5


# ---- the pull-request check picks too --------------------------------------------------------------------------------

def _committed_pattern_repo(tmp_path) -> Path:
    root = _pattern_repo(tmp_path)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "change"], check=True)
    return root


def test_the_pull_request_check_picks_with_the_model_set_up_for_the_job(tmp_path, monkeypatch):
    monkeypatch.delenv("CODECOP_PROVE_REFINE")
    root = _committed_pattern_repo(tmp_path / "r")
    out = tmp_path / "out"
    # no model set up: CodeCop's own order, nothing asked, nothing spent, and the comment says who picked
    doc = ci.run(root, out, "HEAD~1", "HEAD", run_missing=False, runner=FakeRunner(error=AssertionError("no model may be asked")))
    s = doc["summary"]
    assert s["picked"]["by"] == "rule" and s["ran"]["agent_calls"] == 0 and s["ran"]["spent_usd"] == 0.0
    assert s["picked"]["words"] == "Picked by CodeCop's rules (no model is set up for this check)"
    assert not any("Picked by" in x for x in ci.section(s)), "who picked is on the change page; the comment stays short"
    # a model is set up (the runner says so): the same strict pass, capped by the job, never by the repository's codecop.toml
    (k,) = checks(doc["list"])
    (root / "codecop.toml").write_text("[prove]\nagent_pick = false\nagent_pick_max_usd = 50\n")
    monkeypatch.setenv("CODECOP_PROOF_PICK", "model")
    fake = FakeRunner({"asks": [{"cid": k["id"], "where": k["where"], "ask": "Does the pattern at app/p.py:3 match a near miss such as a@b.org?"}]}, cost=0.12)
    out2 = tmp_path / "out2"
    doc = ci.run(root, out2, "HEAD~1", "HEAD", run_missing=False, runner=fake)
    s = doc["summary"]
    assert fake.calls == 1 and s["picked"] == {"by": "model", "words": "Picked by CodeCop's model · $0.12", "asked": 1, "of": 1, "cost_usd": 0.12}
    assert s["ran"]["agent_calls"] == 1 and s["ran"]["spent_usd"] == 0.12
    assert checks(doc["list"])[0]["what"].startswith("Does the pattern at app/p.py:3") and doc["list"]["check_again"]["picked_by"] == "model"
    assert not any("Picked by" in x for x in ci.section(s))
    assert json.loads((out2 / "proofs" / "refine" / "agent_ledger.json").read_text())      # the spend is in a ledger of the out dir, like the scan's
    # the next job of the same base asks nothing again and spends nothing
    again = ci.run(root, out2, "HEAD~1", "HEAD", run_missing=False, runner=fake)["summary"]
    assert fake.calls == 1 and again["ran"]["spent_usd"] == 0.0 and again["picked"]["by"] == "model"
    # a pass that fails: CodeCop's own order, said
    out3 = tmp_path / "out3"
    failed = ci.run(root, out3, "HEAD~1", "HEAD", run_missing=False, runner=FakeRunner(error=RuntimeError("timed out")))["summary"]
    assert failed["picked"]["by"] == "rule" and "CodeCop's model's pick did not finish" in failed["picked"]["words"]


def test_a_pick_that_came_with_the_change_is_used_and_no_model_is_asked(tmp_path, monkeypatch):
    monkeypatch.delenv("CODECOP_PROVE_REFINE")
    monkeypatch.setenv("CODECOP_PROOF_PICK", "model")
    root = _committed_pattern_repo(tmp_path / "r")
    ch = CH.read(root, "HEAD~1", "HEAD", "", ())
    never = FakeRunner(error=AssertionError("no model may be asked"))
    first = ci.run(root, tmp_path / "o0", "HEAD~1", "HEAD", run_missing=False, runner=FakeRunner({"asks": []}))
    k = first["list"]["check_again"]
    cand = json.loads((tmp_path / "o0" / "proofs" / RF.CACHE).read_text())["raised"]["doc"]["candidates"][0]

    def run_with(pick, name):
        out = tmp_path / name
        (out / "proofs").mkdir(parents=True)
        (out / "proofs" / ci.PICK).write_text(json.dumps(pick))
        return ci.run(root, out, "HEAD~1", "HEAD", run_missing=False, runner=never)
    rows = [{"id": cand["id"], "what": "Does the pattern at app/p.py:3 match a@b.org, a near miss?", "where": cand["where"], "source": AG.SOURCE_AGENT, "why": "the dot"}]
    doc = run_with({"base": ch["base"], "head": ch["commit"], "rows": rows}, "o1")
    (row,) = checks(doc["list"])
    assert row["what"] == rows[0]["what"] and row["detail"]["source"] == AG.SOURCE_AGENT
    assert doc["summary"]["picked"]["words"] == "Picked by your agent (its pick came with the change)" and doc["summary"]["ran"]["spent_usd"] == 0.0
    # what came is read as strictly as a pass's answer: words that carry a file's content keep CodeCop's own, an id CodeCop
    # does not raise here is not a row
    bad = [{**rows[0], "what": "x" * 60 + " pattern near miss?"}, {"id": "k_ffffffffffff", "what": "made up", "where": "a.py:1", "source": AG.SOURCE_AGENT}]
    doc = run_with({"base": ch["base"], "head": ch["commit"], "rows": bad}, "o2")
    (row,) = checks(doc["list"])
    assert row["what"] == cand["ask"] and row["detail"]["source"] == AG.SOURCE_RULE
    # a pick of another head or base, or of a dirty tree, is not this change's
    assert RF.from_pushed({"base": ch["base"], "head": "0" * 40, "rows": rows}, [cand], ch, 5) is None
    assert RF.from_pushed({"base": "0" * 40, "head": ch["commit"], "rows": rows}, [cand], ch, 5) is None
    assert RF.from_pushed({"base": ch["base"], "head": ch["commit"], "rows": rows}, [cand], {**ch, "dirty": True}, 5) is None
    assert k["picked_by"] == "model" and k["rows"] == []        # the first job's model asked nothing of this change
    # an agent that dropped every question: that pick stands too, and the question it dropped is not asked again
    doc = run_with({"base": ch["base"], "head": ch["commit"], "rows": []}, "o3")
    assert checks(doc["list"]) == [] and doc["summary"]["picked"]["words"] == "Picked by your agent (its pick came with the change)"


# ---- CodeCop runs an answered question itself where it can ---------------------------------------------------------------

SLOW = r"^(?:[a-z0-9]+-)*(?:token|cookie)(?:-[a-z0-9]+)*:"


def test_codecop_times_a_pattern_on_near_misses_of_growing_length(tmp_path):
    info = {"text": SLOW, "engine": "python", "flags": "", "mode": "search"}
    fams = AG.near_miss_families(info)
    assert {"prefix": "", "pump": "token-", "suffix": "!"} in fams        # a word of the pattern its own repeat can take
    got = AG.time_pattern(info, fams)
    assert got["slow"] and "`token-` repeated, then `!`" in got["words"] and "grows faster than the length" in got["words"]
    fine = AG.time_pattern({**info, "text": r"^[a-z]+@[a-z]+\.com$"}, AG.near_miss_families({**info, "text": r"^[a-z]+@[a-z]+\.com$"}))
    assert fine["slow"] is False and "in step with the length" in fine["words"]
    assert AG.time_pattern(info, []) is None and "unavailable" in AG.time_pattern({**info, "engine": "cobol"}, fams)
    # the agent's two texts pass and it measured "linear": CodeCop's own timing disagrees, and the row says so
    root = repo(tmp_path, {"app/p.py": "X = 1\n"}, {"app/p.py": f"import re\n\nHEAD = re.compile(r\"{SLOW}\")\n"})
    (k,) = checks(proofs.what_to_prove(root))
    got = proofs.prove(root, k["id"], answer={"must_match": "x-token:", "near_miss": "x-tokens:", "repeat": "x-", "timings": "1000: 0.06, 16000: 0.9", "ran": "yes", "result": "linear, 0.06 s per MB",
                                               "at": "app/p.py:3"}, found="nothing")
    assert [r["by"] for r in got["recorded"]] == ["agent", "codecop"] and got["recorded"][1]["outcome"] == "does_not_hold"
    assert got["item"]["words"] == "Problem found" and got["recorded"][1]["evidence"]["rerun"] == {"must_match": True, "near_miss": False, "slow": True}
    assert "Problem found: CodeCop timed it on a near miss of growing length (`token-` repeated, then `!`)" in got["answer"]


def test_a_question_codecop_cannot_run_stays_claimed_and_says_why(tmp_path):
    root = repo(tmp_path, {"app/c.py": "import httpx\n\ndef get(url):\n    return 1\n"},
                {"app/c.py": "import httpx\n\ndef get(url):\n    return httpx.get(url)\n", "app/conf.py": "CLIENT = dict(timeout=30)\nA = 1\nB = 2\nNAME = 'x'\n"})
    (k,) = [c for c in checks(proofs.what_to_prove(root)) if c["check"] == "timeout"]
    ans = {"limit": 30, "where_set": "app/conf.py:1", "on_expiry": "an error", "ran": "no", "at": "app/c.py:4"}
    got = proofs.prove(root, k["id"], answer=ans, found="nothing")
    assert [r["by"] for r in got["recorded"]] == ["agent"] and got["item"]["words"] == "Claimed"
    assert "CodeCop read app/conf.py:1: a time limit is named there (`CLIENT = dict(timeout=30)`)" in got["answer"]
    got = proofs.prove(root, k["id"], answer={**ans, "where_set": "app/conf.py:4"}, found="nothing")
    assert "CodeCop read app/conf.py:4: no time limit is named on those lines. It stays your word." in got["answer"] and got["item"]["words"] == "Claimed"
    assert AG.own_run(root, {"check": "event_loop"}, {})["outcome"] is None and "did not time this itself" in AG.own_run(root, {"check": "event_loop"}, {})["result"]
    assert "It stays the agent's word." in AG.own_run(root, {"check": "per_item"}, {})["result"]


def test_the_pull_request_check_runs_a_pattern_answer_that_came_with_the_change(tmp_path):
    root = repo(tmp_path / "r", {"app/p.py": "X = 1\n"}, {"app/p.py": f"import re\n\nHEAD = re.compile(r\"{SLOW}\")\n"})
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "change"], check=True)
    first = ci.run(root, tmp_path / "o1", "HEAD~1", "HEAD", run_missing=False)
    (k,) = checks(first["list"])
    came = {"schema_version": 1, "type": "proof", "id": "prf_0000000000aa", "item": k["id"], "slot": k["slot"], "kind": "check", "where": k["where"],
            "state": "answer", "basis": "claimed", "by": "agent", "outcome": "holds", "found": "nothing", "result": "ok",
            "evidence": {"answer": {"must_match": "x-token:", "near_miss": "x-tokens:", "repeat": "x-", "timings": "1000: 0.06, 16000: 0.9", "ran": "yes", "result": "linear", "at": "app/p.py:3"}},
            "at": {"commit": first["head"], "dirty": False, "fingerprint": k["fingerprint"]}, "when": "2026-12-12T10:00:00Z"}
    f = tmp_path / "came.jsonl"
    f.write_text(json.dumps(came) + "\n")
    doc = ci.run(root, tmp_path / "o2", "HEAD~1", "HEAD", came=f)
    (k,) = checks(doc["list"])
    assert k["words"] == "Problem found" and len(doc["ran"]) == 1 and "CodeCop timed it" in k["proof"][0]["result"]
    assert doc["summary"]["strip"]["problems"] == 1


def test_a_skip_with_a_reason_counts_as_done_unless_the_answer_is_required(tmp_path):
    root = _pattern_repo(tmp_path)
    (k,) = checks(proofs.what_to_prove(root))
    got = proofs.prove(root, k["id"], skip="the pattern is only a test fixture")
    assert "reads Skipped with your reason and counts as done, never as proven" in got["answer"]
    doc = proofs.what_to_prove(root)
    (k,) = checks(doc)
    assert (k["words"], k["counted"], k["done"], k["skipped"], k["fails"]) == ("Skipped", "done", False, "the pattern is only a test fixture", False)
    assert doc["strip"]["skipped"] == 1 and "Skipped 1" in doc["strip"]["line"] and "1 of 1 done (1 skipped)" in doc["coverage"]["line"]
    assert not ci.judge(doc["items"], require=True)["failed"]
    # the same skip on a Required answer does not close it: open until a person approves it
    (root / "codecop.toml").write_text('[prove]\nrequired = ["pattern"]\n')
    doc = proofs.what_to_prove(root)
    (k,) = checks(doc)
    assert (k["words"], k["counted"], k["fails"]) == ("Blocker recorded", "open", True) and "skipped" not in k
    assert ci.judge(doc["items"], require=True)["failed"]
    got = proofs.prove(root, k["id"], skip="still a fixture")
    assert "This is a Required answer here, so the skip does not close it" in got["answer"]


def test_a_pattern_answer_needs_the_long_near_miss_timed_at_two_lengths(tmp_path):
    base = {"must_match": "a@b.com", "near_miss": "a@b.org", "ran": "yes", "result": "ok", "at": "app/p.py:3"}
    ok = AG.answer_of("pattern", {**base, "repeat": "b", "timings": "1,000: 0.4 ms, 16000: 110"})
    assert store.rules.timings_of(ok["timings"]) == [(1000, 0.4), (16000, 110.0)]
    assert AG.answer_of("pattern", {**base, "repeat": "b", "timings": "7001: 0.6, 28001: 2.4"})       # 4 times, the end mark counted
    for bad, want in (({"repeat": "zz", "timings": "1000: 1, 8000: 9"}, "near_miss does not contain"),
                      ({"repeat": "b", "timings": "fast"}, "timed at two lengths"),
                      ({"repeat": "b", "timings": "1000: 1, 2000: 2"}, "only when the length grows"),
                      ({"repeat": "b", "timings": "not timed: no time"}, "goes with ran: no"),
                      ({"timings": "1000: 1, 8000: 9"}, "missing fields: repeat")):
        with pytest.raises(ValueError, match=want):
            AG.answer_of("pattern", {**base, **bad})
    assert AG.answer_of("pattern", {**base, "ran": "no", "repeat": "b", "timings": "not timed: nothing can run here"})
    # the question says so, and CodeCop times the agent's own long near miss first
    root = repo(tmp_path, {"app/p.py": "X = 1\n"}, {"app/p.py": f"import re\n\nHEAD = re.compile(r\"{SLOW}\")\n"})
    (k,) = checks(proofs.what_to_prove(root))
    assert "make the near miss long by repeating one part of it, and time it at two lengths" in k["what"]
    assert "CodeCop timed it on a near miss of growing length" in k["what"] and k["detail"]["pattern"]["slow"] is True
    got = proofs.prove(root, k["id"], answer={"must_match": "x-token:", "near_miss": "a-b-c!", "repeat": "a-", "timings": "1000: 0.1, 16000: 1.5",
                                               "ran": "yes", "result": "linear", "at": "app/p.py:3"}, found="nothing")
    assert got["item"]["words"] == "Problem found" and "The answer's timings: 0.1 ms at 1,000 characters, 1.5 ms at 16,000." in got["answer"]


def test_the_three_patterns_of_a_file_are_the_ones_most_likely_to_be_slow(tmp_path):
    assert AG.shape_rank(r"^(a+)+$", "python")[0] == 3 and AG.shape_rank(r"^(?:[a-z]+-)*(?:x|y)(?:-[a-z]+)*:", "python")[0] >= 1
    assert AG.shape_rank(r"^[a-z]+@[a-z]+\.com$", "python") == (0, "")
    plain = "".join(f"P{i} = re.compile(r\"^k{i}=[a-z]+$\")\n" for i in range(4))
    root = repo(tmp_path, {"app/p.py": "X = 1\n"}, {"app/p.py": "import re\n\n" + plain + f"LAST = re.compile(r\"{SLOW}\")\n"})
    got = AG.candidates(root, CH.read(root, None, None, "", ()), IT.discover(root, CH.read(root, None, None, "", ()), proofs.settings_of({}), {}),
                        proofs.settings_of({}))
    pats = [c for c in got["candidates"] if c["check"] == "pattern"]
    assert len(pats) == 3 and max(pats, key=lambda c: c["score"])["line"] == 7 and "kept" in max(pats, key=lambda c: c["score"])


def test_a_new_query_s_timings_are_asked_whether_or_not_they_are_required(tmp_path):
    root = repo(tmp_path, {"app/q.py": "def a(db):\n    return 1\n"},
                {"app/q.py": "def a(db):\n    return db.execute('SELECT id, name FROM users WHERE email = %s', ('x',)).fetchall()\n",
                 "codecop.toml": "[prove]\nrequired = []\n"})
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    fig = next(p for p in q["proof"] if p["state"] == IT.FIGURES)
    assert q["must_show"] == ["reads no more", IT.FIGURES] and fig["status"] == "not_checked" and fig["why"].startswith("asked, not required here")
    assert not ci.judge([q], require=True)["rows"] or not any(IT.FIGURES in r["states"] for r in ci.judge([q], require=True)["rows"])
    got = proofs.prove(root, q["id"], answer=FIG)        # answerable all the same
    assert got["recorded"][0]["basis"] == "claimed"


def test_a_fixed_pattern_is_not_judged_by_its_old_text(tmp_path):
    # a real run: the agent rewrote a slow pattern, answered found: fixed, and was told "Problem found" from the old text
    root = repo(tmp_path, {"app/p.py": "X = 1\n"}, {"app/p.py": f"import re\n\nHEAD = re.compile(r\"{SLOW}\")\n"})
    (k,) = checks(proofs.what_to_prove(root))
    (root / "app/p.py").write_text("import re\n\nHEAD = re.compile(r\"^[a-z0-9-]+:\")\n")
    got = proofs.prove(root, k["id"], answer={"must_match": "x-token:", "near_miss": "x-token", "repeat": "x-", "timings": "1000: 0.01, 16000: 0.1",
                                               "ran": "yes", "result": "linear after the fix", "at": "app/p.py:3"}, found="fixed", because="the repeats rescanned")
    assert [r["by"] for r in got["recorded"]] == ["agent"] and got["item"]["words"] == "Claimed"
    assert "the pattern it asked about is no longer in the code" in got["answer"]
    rows = checks(proofs.what_to_prove(root))
    new = [r for r in rows if not r.get("gone")]
    assert len(new) == 1 and "CodeCop timed it" not in new[0]["what"]       # the new pattern is asked about, and is not slow


# ---- Filters: raised only by the read-only pass ---------------------------------------------------------------------------

FILTER_BASE = {"app/orders.py": "def list_orders(db, params):\n    return db.execute('SELECT id FROM orders').fetchall()\n"}
FILTER_CHANGE = {"app/orders.py": ("def list_orders(db, params):\n"
                                   "    status = params.get('status')\n"
                                   "    search = params.get('search')\n"
                                   "    limit = int(params.get('limit') or 50)\n"
                                   "    rows = db.execute('SELECT id FROM orders WHERE status = %s LIMIT %s', (status, limit)).fetchall()\n"
                                   "    return rows\n")}


class PassRunner:
    """A runner that answers the pick and the filter pass by their prompts."""
    repo_only = False

    def __init__(self, filters=None, cost=0.25):
        self.filters, self.cost, self.prompts = filters, cost, []

    def available(self):
        return True

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        from codecop.agent import AgentResult
        assert self.repo_only is True
        self.prompts.append(prompt)
        if "filters that do not work" in prompt:
            return AgentResult(output=self.filters, cost_usd=self.cost, duration_s=19.0, model="m")
        return AgentResult(output={"asks": []}, cost_usd=0.1, duration_s=5.0, model="m")


def test_a_filters_answer_is_checked(tmp_path):
    ok = {"filter": "search", "compared_at": "app/orders.py:5", "compares": "orders.status", "value": "pen", "rows_without": 40, "rows_with": 3,
          "result": "as intended", "found": "the search narrows the rows"}
    assert store.rules.answer_of("filter", ok)["rows_with"] == 3 and store.rules.filter_found(ok) == ("nothing", "the search narrows the rows")
    for bad, want in (({"compared_at": "nowhere"}, "compared nowhere does not narrow"),
                      ({"compared_at": "somewhere in the handler"}, "is the file:line of this repository"),
                      ({"rows_with": 40, "found": "same"}, "a filter that works changes the count"),
                      ({"result": "fine"}, "is one of: as intended, fixed, left")):
        with pytest.raises(ValueError, match=want):
            store.rules.answer_of("filter", {**ok, **bad})
    assert store.rules.answer_of("filter", {**ok, "compared_at": "nowhere", "result": "left", "rows_without": "not run", "rows_with": "not run"})
    assert store.rules.answer_of("filter", {**ok, "rows_with": 40, "found": "every seeded row holds the word pen, so nothing is dropped"})
    with pytest.raises(ValueError, match="where the filter's value is sent or read from the request"):
        store.rules.answer_of("filter", ok, None, "app/orders.py:5")
    assert "filter" not in store.rules.REQUIRED_DEFAULT and "filter" in store.rules.REQUIRED_KINDS


def test_filters_are_asked_only_by_the_read_only_pass(tmp_path, monkeypatch):
    root = repo(tmp_path, FILTER_BASE, FILTER_CHANGE)
    ch = CH.read(root, None, None, "", ())
    assert AG.filter_gate(AG.added_lines(root, ch, {}))["on"] and "search" in AG.filter_gate(AG.added_lines(root, ch, {}))["names"]
    assert not AG.filter_gate({"app/x.py": ["x = 1", "y = compute(x)"]})["on"]
    # no pass runs (the pick is off): no Filters question, whatever the change touches
    assert not [c for c in checks(proofs.what_to_prove(root)) if c["check"] == "filter"]
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    asks = {"filters": [{"name": "search", "enters": "app/orders.py:3", "reaches": None, "holds": False}],
            "asks": [{"filter": "search", "where": "app/orders.py:5", "ask": "Where is the `search` value compared with the rows the list returns?",
                      "why": "it is read at line 3 and the query at line 5 does not use it", "sure": "high"},
                     {"filter": "made up", "where": "app/nothing.py:9", "ask": "Is this filter applied?"},            # no such file: not a row
                     {"filter": "status", "where": "app/orders.py:5", "ask": "x" * 60 + " filter?"},                 # words that carry a file: not a row
                     {"filter": "limit", "where": "app/orders.py:99", "ask": "Is the limit filter applied?"}]}       # no such line: not a row
    fake = PassRunner(asks)
    st = dict(proofs.settings_of({}))
    cands = [dict(c) for c in CANDS[:1]]
    got = RF.pick(root, ch, cands, st, runner=fake)
    (f,) = [r for r in got["rows"] if r["check"] == "filter"]
    assert (f["where"], f["symbol"], f["source"], f["enters"], f["no_flag"]) == ("app/orders.py:5", "search", "Asked by your agent", "app/orders.py:3", True)
    assert got["cost_usd"] == 0.35 and RF.words(got) == "Picked by your agent · $0.35"          # one line, the costs together
    assert sum("filters that do not work" in x for x in fake.prompts) == 1
    again = RF.pick(root, ch, cands, st, runner=fake)
    assert sum("filters that do not work" in x for x in fake.prompts) == 1 and [r["id"] for r in again["rows"] if r["check"] == "filter"] == [f["id"]]
    assert not any(r.get("gone") for r in again["rows"] if r["check"] == "filter")
    # the list, the answer and its checks; a filter left is a problem confirmed, not fixed
    monkeypatch.setattr(RF, "pick", lambda *a, **k: got)
    doc = proofs.what_to_prove(root)
    (k,) = [c for c in checks(doc) if c["check"] == "filter"]
    assert k["change"] == "Filters" and k["optional"] and list(k["detail"]["form"]) == list(AG.FORMS["filter"])
    base = {"filter": "search", "compares": "nothing", "value": "pen", "rows_without": "not run", "rows_with": "not run", "found": "search is read and never used in the query"}
    with pytest.raises(RUN.ProveError, match="where the filter's value is sent or read"):
        proofs.prove(root, k["id"], answer={**base, "compared_at": "app/orders.py:3", "result": "left"})
    with pytest.raises(RUN.ProveError, match="compared nowhere does not narrow"):
        proofs.prove(root, k["id"], answer={**base, "compared_at": "nowhere", "result": "as intended"})
    got2 = proofs.prove(root, k["id"], answer={**base, "compared_at": "nowhere", "result": "left"})
    assert got2["item"]["words"] == store.CONFIRMED and "CodeCop did not run this filter itself" in got2["answer"]
    got3 = proofs.prove(root, k["id"], answer={**base, "compared_at": "app/orders.py:5", "compares": "orders.name", "rows_without": 40, "rows_with": 3, "result": "fixed"})
    assert got3["item"]["words"] == "Claimed" and got3["recorded"][0]["found"] == "fixed"


def test_the_second_filter_pass_runs_only_when_the_first_raised_nothing_and_four_filters_enter_from_one_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    root = repo(tmp_path, FILTER_BASE, FILTER_CHANGE)
    ch = CH.read(root, None, None, "", ())
    table = {"filters": [{"name": n, "enters": f"app/orders.py:{i + 2}", "reaches": "app/orders.py:5", "holds": True} for i, n in enumerate(("status", "search", "limit", "page"))],
             "asks": []}
    fake = PassRunner(table)
    got = RF.filter_pass(root, ch, proofs.settings_of({}), fake, 1.0, "Asked by your agent")
    assert got["passes"] == 2 and "Go deeper on ONE filtered list" in fake.prompts[1] and "`app/orders.py`" in fake.prompts[1] and got["cost_usd"] == 0.5
    three = PassRunner({"filters": table["filters"][:3], "asks": []})
    assert RF.filter_pass(root, ch, proofs.settings_of({}), three, 1.0, "Asked by your agent")["passes"] == 1
    # a question longer than a question may be keeps its whole sentences that fit; one that cannot be read is counted, not lost silently
    long = ("On a saved run the Status filter matches a row when either column equals the chosen value. " + "The cell shows only one of the two columns for that row. " * 6
            + "Is it intended that picking Done lists rows whose cell reads Waiting?")
    assert len(long) > RF.REWORDED_MAX
    wordy = PassRunner({"filters": [], "asks": [{"filter": "status", "where": "app/orders.py:5", "ask": long, "why": "read at line 5"},
                                                 {"filter": "limit", "where": "app/gone.py:5", "ask": "Is the limit filter applied?"}]})
    got = RF.filter_pass(root, ch, proofs.settings_of({}), wordy, 1.0, "Asked by your agent")
    (row,) = got["rows"]
    assert len(row["ask"]) <= RF.REWORDED_MAX and row["ask"].startswith("On a saved run the Status filter") and row["ask"].endswith("whose cell reads Waiting?")
    assert got["unread"] == 1
    assert AG.whole_sentences("One. Two? Three.", 10) == "One. Two?" and AG.whole_sentences("A" * 50 + ". Short?", 20) == "Short?" and AG.whole_sentences("A" * 50, 20) == ""


def test_a_large_change_hands_the_filter_pass_its_filters_by_file_not_the_head_of_the_diff(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    filler = {f"lib/gen{i:02}.py": "".join(f"VALUE_{i}_{j} = {j}\n" for j in range(400)) for i in range(12)}        # a diff far past what a prompt shows
    lists = {f"web/list{i:02}.py": ("def list_things(db, params):\n"
                                    f"    kind = params.get('kind{i}')\n"
                                    "    search = params.get('search')\n"
                                    "    limit = int(params.get('limit') or 50)\n"
                                    "    return db.execute('SELECT id FROM things WHERE kind = %s LIMIT %s', (kind, limit)).fetchall()\n") for i in range(11)}
    root = repo(tmp_path, {"README.md": "x\n"}, {**filler, **lists})
    ch = CH.read(root, None, None, "", ())
    fm = AG.filter_map(root, ch, {})
    assert fm["on"] and fm["of"] == 11 and {f["role"] for f in fm["files"]} == {"list handler"}
    first = fm["files"][0]
    assert first["ranges"] == ["2-5"] and first["names"][1:] == ["search", "limit"] and first["added"] == 5
    assert "- web/list00.py (+5 lines): list handler; added lines that name a filter: 2-5; names: `kind0`, `search`, `limit`" in AG.filter_map_text(fm)
    # the pass reads the map: every file that touches filters is named, the long diff is not pasted
    table = {"filters": [{"name": n, "enters": f"web/list10.py:{i + 2}", "reaches": "web/list10.py:5", "holds": True} for i, n in enumerate(("kind10", "search", "limit", "page"))],
             "asks": []}
    fake = PassRunner(table)
    got = RF.filter_pass(root, ch, proofs.settings_of({}), fake, 1.0, "Asked by your agent")
    p1 = fake.prompts[0]
    assert all(f"web/list{i:02}.py" in p1 for i in range(11)) and "VALUE_0_1 = 1" not in p1 and "too long to show here" in p1 and "all 11 files" in p1
    assert got["passes"] == 2 and got["files"] == 11 and "`web/list10.py`" in fake.prompts[1]
    # a short change still shows its diff whole, beside the map
    small = repo(tmp_path / "small", FILTER_BASE, FILTER_CHANGE)
    one = PassRunner({"filters": [], "asks": []})
    RF.filter_pass(small, CH.read(small, None, None, "", ()), proofs.settings_of({}), one, 1.0, "Asked by your agent")
    assert "The diff (complete):" in one.prompts[0] and "+    search = params.get('search')" in one.prompts[0] and "- app/orders.py (+" in one.prompts[0]
    # more money for this pass on a large change only: 10 cents a file past 8, up to twice the cap, never past $2 a change
    assert RF.filter_extra(1.0, 8) == 0 and RF.filter_extra(1.0, 11) == 0.3 and RF.filter_extra(1.0, 60) == 1.0
    assert RF.filter_extra(2.0, 60) == 0 and RF.filter_extra(0.25, 60) == 0.25 and RF.filter_extra(1.5, 60) == 0.5
    capped = PassRunner(table, cost=0.6)
    st = {**proofs.settings_of({}), "agent_pick_max_usd": 1.0}
    seen = []
    real = RF._agent_call
    monkeypatch.setattr(RF, "_agent_call", lambda root, st, runner, prompt, schema, cap, step, slow=1: seen.append((cap, slow)) or real(root, st, runner, prompt, schema, cap, step, slow))
    RF.pick(root, ch, [], st, runner=capped)
    assert seen == [(0.8, 2), (0.5, 2)]         # $1 + 30 cents for 11 files; 50 cents kept back from the first pass, the second capped at 50 cents
