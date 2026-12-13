"""Expected values (expected.py and the learnings `expect` extensions, docs/learnings.md): the value keys with a largest,
the basis `code`, the order note -> code -> default with an open question, the code readers, `codecop learn expect` for
values that are not table rows and `codecop learn questions`, MCP `learn {value, ask}`, the capture rules and the upkeep
rule on a limit the code shows, and heat reading a `calls_per_day` note. Invented names."""

import ast
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codecop import cli, expected, heat, learnings as L

S = dict(L.DEFAULTS)


def store(tmp_path) -> L.Store:
    (tmp_path / "repo" / ".codecop-learnings").mkdir(parents=True, exist_ok=True)
    return L.Store(tmp_path / "repo", tmp_path / "repo" / ".codecop", dict(S))


def test_value_keys_max_and_basis_code(tmp_path):
    assert L.clean_value({"body_bytes": 200000, "max": 10_000_000}) == {"body_bytes": 200000, "max": 10_000_000}
    assert L.clean_value({"rows": 40}) == {"rows": 40}
    assert L.clean_value({"calls_per_day": 5}) == {"calls_per_day": 5.0}
    assert L.clean_value({"body_bytes": 10, "max": 5}) is None, "the largest is at least the value"
    assert L.clean_value({"body_bytes": 10, "text_chars": 5}) is None, "one number per note"
    assert L.clean_value({"body_bytes": -1}) is None and L.clean_value({"colour": 1}) is None
    assert L.clean_value({"model": "openrouter/anthropic/claude-sonnet-5"}) == {"model": "openrouter/anthropic/claude-sonnet-5"} and \
        [L.clean_value({"model": m}) for m in ("sk-" + "a" * 30, "use gpt-5 please", "x" * 101, 5)] == [None] * 4 and \
        L.clean_value({"model": "gpt-5", "max": 1}) is None, "a model value is a short id: no free text, nothing secret"
    st = store(tmp_path)
    with pytest.raises(L.Refused, match="body_bytes"):
        st.add(kind="expect", about="entry:POST /documents", text="x", value={"size": 1}, basis="user", by="user:dev")
    e, _ = st.add(kind="expect", about="symbol:app/main.py#upload", text="Bodies are about 200 KB.", value={"body_bytes": 200000},
                  basis="code", by="codecop", source={"rule": "expect_from_code", "line": "app/main.py:12"})
    assert e["scope"] == "code" and e["title"] == "Expected body size of app/main.py#upload", "a code-scope expect gets a template title"
    back = L.Store(st.root, st.out, dict(S)).get(e["id"])
    assert back["basis"] == "code" and back["source"]["line"] == "app/main.py:12" and back["value"] == {"body_bytes": 200000}
    assert L.TRUST["claimed"] < L.TRUST["code"] < L.TRUST["sandbox"] < L.TRUST["production"] < L.TRUST["user"]


def test_expected_prefers_the_most_specific_about_and_a_persons_note(tmp_path):
    st = store(tmp_path)
    st.add(kind="expect", about=[], text="Repository default.", value={"body_bytes": 1000}, basis="user", by="user:dev")
    st.add(kind="expect", about="entry:POST /documents", text="Production says 50 KB.", value={"body_bytes": 50000}, basis="production",
           by="user:dev")
    st.add(kind="expect", about="entry:POST /documents", text="About 200 KB, up to 10 MB.", value={"body_bytes": 200000, "max": 10**7},
           basis="user", by="user:dev")
    st.add(kind="expect", about="entry:POST /documents", text="Agent guess.", value={"body_bytes": 1}, basis="claimed", by="agent:x@y")
    got = L.expected(st.entries(), "body_bytes", ["entry:POST /documents", "symbol:app/main.py#upload", ""])
    assert got["value"] == {"body_bytes": 200000, "max": 10**7}
    assert L.expected(st.entries(), "body_bytes", ["entry:GET /other", ""])["value"] == {"body_bytes": 1000}
    assert L.expected(st.entries(), "text_chars", ["entry:POST /documents", ""]) is None


def test_resolver_note_then_code_then_default_with_one_question(tmp_path):
    st = store(tmp_path)
    r = expected.Resolver(st.root, tmp_path / "out", {"expect": {"defaults": {"body_bytes": 500_000}}})
    d = r.resolve("body_bytes", ["entry:POST /a", "symbol:app/a.py#a", ""])
    assert d == {"key": "body_bytes", "typical": 500_000, "max": 500_000, "source": "default", "ref": "", "question": d["question"],
                 "about": "entry:POST /a"} and d["question"].startswith("ASK-")
    c = r.resolve("body_bytes", ["entry:POST /b", ""], [{"key": "body_bytes", "value": 2_000_000, "ref": "app/b.py:9"}])
    assert c["source"] == "code" and c["max"] == 2_000_000 and c["typical"] == 500_000 and c["ref"] == "app/b.py:9"
    r.depends(d, "site1")
    r.depends(d, "site2")
    r.save("loop")
    q = json.loads((tmp_path / "out" / "questions.json").read_text())["questions"]
    assert q == [{"id": d["question"], "key": "body_bytes", "about": "entry:POST /a", "default": 500_000, "findings": ["site1", "site2"],
                  "why_code": "no limit found in the code"}]
    lim = json.loads((tmp_path / "out" / "expected.json").read_text())["limits"]
    assert lim[0]["key"] == "body_bytes" and lim[0]["about"] == "entry:POST /b" and lim[0]["value"] == 2_000_000
    st.add(kind="expect", about="entry:POST /a", text="200k.", value={"body_bytes": 200_000, "max": 4_000_000}, basis="user", by="user:dev")
    n = expected.Resolver(st.root, tmp_path / "out", {}).resolve("body_bytes", ["entry:POST /a", ""])
    assert n["source"] == "note" and n["max"] == 4_000_000
    assert expected.sizes(n) == [2000, 200_000, int((200_000 * 4_000_000) ** 0.5), 4_000_000]
    assert expected.sizes({"typical": 1_000_000, "max": 1_000_000}) == [10_000, 46415, 215443, 1_000_000]


def test_code_readers_constants_limits_and_proxy(tmp_path):
    tree = ast.parse("MAX_UPLOAD_SIZE = 10 * 1024 * 1024\nMAX_TEXT_CHARS = 50_000\nPAGE = 20\n"
                     "def f(x):\n    if len(x) > MAX_UPLOAD_SIZE: raise ValueError\n    return MAX_TEXT_CHARS\n"
                     "class Settings:\n    max_body_bytes: int = 2 * 1024 * 1024\n")
    consts = expected.module_constants(tree)
    assert consts["MAX_UPLOAD_SIZE"] == (10 * 1024 * 1024, 1) and consts["PAGE"] == (20, 3)
    got = {x["name"]: (x["key"], x["value"]) for x in expected.file_limits("app/x.py", tree, consts)}
    assert got["MAX_UPLOAD_SIZE"] == ("file_bytes", 10 * 1024 * 1024) and got["MAX_TEXT_CHARS"] == ("text_chars", 50_000)
    assert got["max_body_bytes"] == ("body_bytes", 2 * 1024 * 1024) and "PAGE" not in got
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "nginx.conf").write_text("server {\n  client_max_body_size 25m;\n}\n")
    (tmp_path / ".env").write_text("client_max_body_size 1m;\n")
    px = expected.proxy_limits(tmp_path, ["deploy/nginx.conf", ".env"])
    assert px == [{"key": "body_bytes", "value": 25 * 1024 ** 2, "ref": "deploy/nginx.conf:2", "name": "client_max_body_size"}]


def test_learn_expect_sizes_ask_and_questions(tmp_path):
    root = tmp_path / "repo"
    (root / ".codecop").mkdir(parents=True)
    (root / ".codecop" / "questions.json").write_text(json.dumps({"questions": [
        {"id": "Q-41c2", "key": "body_bytes", "about": "entry:POST /documents", "default": 1_000_000, "findings": ["x"],
         "why_code": "no limit found in the code"}]}))
    r = CliRunner()
    got = r.invoke(cli.app, ["learn", "questions", "--path", str(root)])
    assert got.exit_code == 0 and "Q-41c2" in got.output and "--about 'entry:POST /documents' --body-bytes" in got.output
    got = r.invoke(cli.app, ["learn", "expect", "--about", "entry:POST /documents", "--body-bytes", "200k", "--max", "10m", "--ask", "Q-41c2",
                             "--path", str(root)])
    assert got.exit_code == 0, got.output
    e = next(e for e in L.Store(root, root / ".codecop").entries() if e["kind"] == "expect")
    assert e["value"] == {"body_bytes": 200_000, "max": 10_000_000} and e["source"]["ask"] == "Q-41c2" and e["basis"] == "user"
    assert r.invoke(cli.app, ["learn", "expect", "--about", "entry:POST /x", "--body-bytes", "lots", "--path", str(root)]).exit_code == 2
    assert r.invoke(cli.app, ["learn", "expect", "--about", "entry:POST /x", "--body-bytes", "1", "--items", "2", "--path", str(root)]).exit_code == 2
    assert r.invoke(cli.app, ["learn", "expect", "orders", "--rows", "40000000", "--path", str(root)]).exit_code == 0, "the table form stays"
    js = json.loads(r.invoke(cli.app, ["learn", "questions", "--json", "--path", str(root)]).output)
    assert js["questions"][0]["command"].startswith("codecop learn expect")


def _stage_files(out: Path, findings: list[dict], limits=None):
    (out / "kinds").mkdir(parents=True, exist_ok=True)
    (out / "kinds" / "loop.json").write_text(json.dumps({"findings": findings}))
    if limits is not None:
        (out / "expected.json").write_text(json.dumps({"limits": limits}))


def test_capture_rules_and_the_code_limit_upkeep(tmp_path):
    out = tmp_path / "out"
    assumed = {"site": {"file": "app/main.py"}, "loop": {"function": "upload", "call": "json.loads", "thread_cut": False, "fix": "process"},
               "outcome": {"state": "fixed", "reason": "verified"},
               "proof": {"sized_by": {"key": "body_bytes", "source": "default", "judged_at": 1_000_000, "question": "Q-1234",
                                      "about": "entry:POST /documents"}}}
    _stage_files(out, [assumed, assumed], [{"key": "body_bytes", "about": "entry:POST /notes", "value": 4000, "ref": "app/main.py:28"}])
    found, ran = expected.capture_rules(out)
    rules = sorted(c["rule"] for c in found)
    assert rules == ["expect_from_code", "offload_thread_no_gain", "sized_by_assumption"], "one note per about and key"
    cav = next(c for c in found if c["rule"] == "sized_by_assumption")
    assert cav["about"] == ["entry:POST /documents"] and "Q-1234" in cav["text"] and cav["basis"] == "sandbox"
    code = next(c for c in found if c["rule"] == "expect_from_code")
    assert code["basis"] == "code" and code["value"] == {"body_bytes": 4000, "max": 4000} and code["source_line"] == "app/main.py:28"
    st = store(tmp_path)
    cap = L.capture_into(st, found, "sc_1")
    assert len(cap["added"]) == 3
    e = next(e for e in st.entries() if e["kind"] == "expect")
    assert e["basis"] == "code" and e["source"]["line"] == "app/main.py:28"
    # a person says bodies of POST /notes are 1 MB; the code caps them at 4,000 bytes: the note is marked to check, with the line
    mine, _ = st.add(kind="expect", about="entry:POST /notes", text="About 1 MB.", value={"body_bytes": 1_000_000}, basis="user", by="user:dev")
    st.out = out
    rep = L.upkeep(st, scan_id="sc_2", emitted={c["id"] for c in found}, ran=ran)
    assert any(r["id"] == mine["id"] and "app/main.py:28" in r["why"] for r in rep["stale"])
    # the next scan measures at an answered size: the assumption caveat is no longer emitted and is retired
    _stage_files(out, [{**assumed, "proof": {"sized_by": {**assumed["proof"]["sized_by"], "source": "note"}}}])
    found2, ran2 = expected.capture_rules(out)
    rep = L.upkeep(st, scan_id="sc_3", emitted={c["id"] for c in found2}, ran=ran2)
    assert cav["id"] in {r["id"] for r in rep["retired"]}


def test_heat_reads_a_calls_per_day_note_and_codecop_toml_wins(tmp_path):
    st = L.Store(tmp_path, tmp_path / "out", dict(S))
    (tmp_path / ".codecop-learnings").mkdir(exist_ok=True)
    st.add(kind="expect", about="entry:POST /documents", text="About 50,000 a day.", value={"calls_per_day": 50000}, basis="user", by="user:dev")
    o = {"kind": "http", "name": "POST /documents", "file": "app/main.py", "line": 9}
    site = {"id": "loo1", "file": "app/main.py", "line": 12, "symbol": "upload", "language": "python", "role": "app", "origins": [o]}
    f = {"kind": "loop", "id": "loo1", "site": {"file": "app/main.py", "line": 12, "symbol": "upload"}, "harm": "speed",
         "outcome": {"state": "fixed", "reason": "verified"}, "origin": {"entry_points": [o]}}
    (tmp_path / "out").mkdir(exist_ok=True)
    fx = heat.load(tmp_path / "out", root=tmp_path, config={}, inventory={"kinds": {"loop": {"sites": [site]}}})
    h = heat.compute(f, fx)
    assert h["source"] == "user" and h["level"] == "hot" and h["calls_per_day"] == 50000 and h["basis"][0]["code"] == "learning"
    fx = heat.load(tmp_path / "out", root=tmp_path, config={"heat": {"entries": {"POST /documents": "cold"}}},
                   inventory={"kinds": {"loop": {"sites": [site]}}})
    assert heat.compute(f, fx)["level"] == "cold", "codecop.toml [heat.entries] wins over a note"


def test_console_expected_values_merge_with_the_local_ones_and_need_a_connection(tmp_path, monkeypatch):
    """The console's expected values (proofs/expectremote.py, expect.with_console): a confirmed value on either side wins
    over a guess on the other; with both confirmed or both guesses, the one recorded here. Not connected (--no-remote) or
    not signed in: no request at all."""
    from codecop import client as api
    from codecop.proofs import expect as EX, expectremote as ER, rules
    ln = rules.expected_line

    def note(lines, item="list_orders", where="app/orders.py#list_orders", mark=False):
        v = rules.clean_expected({"expected": {"item": item, "kind": "query", "where": where, "lines": lines}})
        if mark:
            v["expected"]["lines"] = [{**x, "from": "console"} for x in v["expected"]["lines"]]
        return {"id": "L-0000000" + str(len(lines)), "kind": "expect", "status": "active", "basis": "claimed", "about": [], "value": v}
    here = [note([ln("a per day: 10"), ln("b per call: 20 (user)"), ln("c per call: 30"), ln("d per call: 40 (user)")])]
    there = [note([ln("a per day: 11 (user)"), ln("b per call: 21"), ln("c per call: 31"), ln("d per call: 41 (user)")], mark=True),
             note([ln("e per shop: 5 (user)")], item="refunds", where="app/refunds.py", mark=True)]
    got = EX.with_console(here, there)
    n = {x["what"]: (x["n"], x.get("from")) for e in got for x in e["value"]["expected"]["lines"]}
    assert n == {"a per day": (11.0, "console"), "b per call": (20.0, None), "c per call": (30.0, None), "d per call": (40.0, None),
                 "e per shop": (5.0, "console")}
    assert EX.note_lines(got)[0].endswith("(from the console: a per day)") and EX.note_lines(got)[1].endswith(" (from the console)")
    assert EX.with_console(here, []) is here

    calls = []

    class Never:
        def __init__(self, *a, **k):
            calls.append(a)

        def request(self, *a, **k):
            calls.append(a)
            return {}
    monkeypatch.setattr(api, "Client", Never)
    monkeypatch.setattr(api, "load_token", lambda url=None: None)

    class Remote:
        server, org, project, settings, message = "http://console.test", "acme", "shop", {"remote_refresh_s": 300}, ""

        def state(self):
            calls.append("state")
            return "ok"
    root = tmp_path / "repo"
    root.mkdir()
    ER.attach(root, Remote())
    assert EX.entries_with_console(root) == [] and calls == [], "not signed in: nothing asked"
    ER.attach(root, None)
    assert ER.of(root) is None, "--no-remote: never attached"
