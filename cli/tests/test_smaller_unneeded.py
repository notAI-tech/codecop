""""Not needed" items in a change's "Could be smaller" part (kinds/smaller/unneeded.py): from the same read-only pass as
Filters and Case, read strictly, capped, declined for good, counted when taken."""

from __future__ import annotations

import pytest

from codecop import proofs
from codecop.kinds.smaller import change as SC, unneeded as UN
from codecop.proofs import change as CH, ci, refine as RF, run as RUN
from test_proof_precision import repo

BASE = {"app/views.py": "def page(qs):\n    return qs\n", "app/__init__.py": "", "config/app.yaml": "name: app\n"}
EXPORT = '''def export_rows(rows, fmt, chunk_size=500, *, strict=False):
    # Export the rows
    out = []
    if chunk_size is None:
        chunk_size = 500
    for r in rows:
        # append the formatted row
        out.append(fmt.format(r))
    # out = [fmt.format(r) for r in rows]
    return out


def export_all(rows, fmt):
    return export_rows(rows, fmt)
'''
VIEWS = ("from app.export import export_rows, export_all\n\n\ndef page(qs):\n    a = export_rows(qs, '{}', strict=True)\n"
         "    b = export_rows(\n        qs,\n        '{}x',\n    )\n    return export_all(qs, '{}')\n")
CHANGE = {"app/export.py": EXPORT, "app/views.py": VIEWS}
PARAM = {"kind": "param", "where": "app/export.py:1", "name": "chunk_size", "instead": "drop the parameter and its default branch", "lines": 3}
COMMENTS = {"kind": "comments", "where": "app/export.py:2", "at": ["app/export.py:7", "app/export.py:9"]}
WRAPPER = {"kind": "wrapper", "where": "app/export.py:13", "instead": "call `export_rows` directly"}


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))


def _read(tmp_path, change=None, base=None):
    root = repo(tmp_path / "r", base or BASE, change or CHANGE)
    ch = CH.read(root)
    return root, ch, UN.facts(root, ch)


def test_the_facts_name_added_functions_their_call_sites_forwarders_and_comments(tmp_path):
    _root, _ch, fx = _read(tmp_path)
    text = UN.facts_text(fx)
    assert "app/export.py:1-10 `def export_rows(rows, fmt, chunk_size=500, *, strict=False):` (exported) · 3 call sites" in text
    assert "app/views.py:5 `a = export_rows(qs, '{}', strict=True)`" in text
    assert "app/export.py:13 `export_all` -> `export_rows`" in text
    assert "app/export.py:2 `# Export the rows`" in text and "app/export.py:9" in text
    rows = next(f for f in fx["functions"] if f["name"] == "export_rows")
    assert [p["name"] for p in rows["params"]] == ["rows", "fmt", "chunk_size", "strict"]


def test_each_kind_is_verified_mechanically_and_what_cannot_be_grounded_is_dropped(tmp_path):
    root, ch, fx = _read(tmp_path)
    got, dropped = UN.verify(root, ch, [PARAM, {**PARAM, "name": "strict"}, COMMENTS, WRAPPER], fx)
    by = {h["sub"]: h for h in got}
    assert set(by) == {"param", "comments", "wrapper"} and dropped == {"a call site passes it": 1}
    assert by["param"]["what"] == "no caller passes `chunk_size` to the new `export_rows` (3 call sites)"
    assert SC.line(by["param"]) == ("app/export.py:1: no caller passes `chunk_size` to the new `export_rows` (3 call sites): "
                                    "drop the parameter and its default branch; about 3 lines")
    assert by["comments"]["lines"] == 3 and by["comments"]["at"] == ["app/export.py:2", "app/export.py:7", "app/export.py:9"]
    assert by["wrapper"]["what"] == "the new `export_all` only forwards to `export_rows`" and by["wrapper"]["lines"] == 2
    # one drop rule each
    cases = [
        ({**PARAM, "where": "app/views.py:1"}, "the cited line is not in a function the change adds"),          # an added line, no new function
        ({**PARAM, "where": "app/__init__.py:1"}, "the cited line is not a line the change added"),
        ({**PARAM, "name": "nope"}, "not a parameter of that function"),
        ({**COMMENTS, "where": "app/export.py:3", "at": []}, "not an added comment line"),
        ({**WRAPPER, "where": "app/export.py:3"}, "not a function the change adds that only forwards"),
        ({"kind": "dead_branch", "where": "app/export.py:4"}, "no guarantee cited"),
        ({"kind": "dead_branch", "where": "app/export.py:2", "evidence": "app/views.py:5"}, "the cited line is not a branch"),
        ({"kind": "extra_fetch", "where": "app/export.py:3", "evidence": "app/nothing.py:2"}, "no holder cited"),
        ({"kind": "style", "where": "app/export.py:3"}, "not one of the kinds"),
    ]
    for a, why in cases:
        assert UN.verify(root, ch, [a], fx) == ([], {why: 1}), why
    ok, _ = UN.verify(root, ch, [{"kind": "dead_branch", "where": "app/export.py:4", "evidence": "app/views.py:5", "instead": "drop it"}], fx)
    assert ok[0]["what"] == "this added branch cannot run: app/views.py:5 guarantees it"


@pytest.mark.parametrize("views,why", [
    ("from app.export import export_rows\n\ndef page(qs):\n    return export_rows(qs, '{}', 100)\n", "a call site passes it"),
    ("from app.export import export_rows\n\ndef page(qs):\n    return export_rows(qs, '{}', chunk_size=9)\n", "a call site passes it"),
    ("from app.export import export_rows\n\ndef page(qs, kw):\n    return export_rows(qs, '{}', **kw)\n", "a call site with a spread argument"),
    ("from app.export import export_rows\n\nHANDLERS = {'rows': export_rows}\nexport_rows([], '{}')\n",
     "named in a config or registry, or handed over as a value"),
])
def test_a_parameter_a_call_site_passes_or_cannot_be_read_is_dropped(tmp_path, views, why):
    root, ch, fx = _read(tmp_path, {"app/export.py": EXPORT.split("\n\n\ndef export_all")[0] + "\n", "app/views.py": views})
    assert UN.verify(root, ch, [PARAM], fx) == ([], {why: 1})


def test_public_api_hooks_tests_and_names_in_config_are_not_options_to_drop(tmp_path):
    lone = EXPORT.split("\n\n\ndef export_all")[0] + "\n"
    caller = "from app.export import export_rows\n\ndef page(qs):\n    return export_rows(qs, '{}')\n"
    for change, why in [
        ({"app/export.py": "@app.route('/x')\n" + lone, "app/views.py": caller}, "a framework hook"),
        ({"tests/test_export.py": lone.replace("export_rows", "make_rows"), "tests/test_b.py": "def test_b():\n    make_rows([], '')\n"},
         "a test or fixture"),
        ({"app/export.py": lone, "app/views.py": caller, "config/app.yaml": "name: app\nexporter: export_rows\n"},
         "named in a config or registry, or handed over as a value"),
        ({"app/export.py": lone, "app/views.py": caller + "\nREGISTRY = [export_rows]\n"}, "named in a config or registry, or handed over as a value"),
    ]:
        root = repo(tmp_path / str(abs(hash(why + str(len(change))))), BASE, change)
        ch = CH.read(root)
        fx = UN.facts(root, ch)
        rel = next(iter(change))
        got = UN.verify(root, ch, [{**PARAM, "where": f"{rel}:{2 if why == 'a framework hook' else 1}",
                                    "name": "chunk_size"}], fx)
        assert got == ([], {why: 1}), (why, got)
    # an exported function no caller in the repository calls: public API
    root = repo(tmp_path / "pub", BASE, {"app/export.py": lone})
    ch = CH.read(root)
    assert UN.verify(root, ch, [PARAM], UN.facts(root, ch)) == ([], {"public API (exported, no caller here)": 1})


def test_comments_are_one_item_and_the_pass_gives_at_most_three(tmp_path):
    root, ch, fx = _read(tmp_path)
    raw = [COMMENTS, {**COMMENTS, "where": "app/export.py:7"}, PARAM, WRAPPER,
           {"kind": "dead_branch", "where": "app/export.py:4", "evidence": "app/views.py:5"}]
    got, dropped = UN.verify(root, ch, raw, fx)
    assert [h["sub"] for h in got] == ["comments", "param", "wrapper"] and dropped == {"comments are one item": 1}


class Runner:
    """Answers the one read-only pass with `unneeded` items; keeps the prompts."""
    repo_only = False

    def __init__(self, unneeded, cost=0.2):
        self.unneeded, self.cost, self.prompts = unneeded, cost, []

    def available(self):
        return True

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        from codecop.agent import AgentResult
        self.prompts.append(prompt)
        assert "unneeded" in schema["properties"]
        return AgentResult(output={"asks": [], "filters": [], "unneeded": self.unneeded}, cost_usd=self.cost, duration_s=9.0, model="m")


def test_the_items_ride_on_the_one_pass_and_none_appear_without_it(tmp_path, monkeypatch):
    root = repo(tmp_path / "r", BASE, CHANGE)
    fake = Runner([PARAM, COMMENTS, WRAPPER])
    monkeypatch.setattr("codecop.agent.get_runner", lambda *a, **k: fake)
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "off")
    off = proofs.what_to_prove(root)
    assert not fake.prompts and all(h["kind"] != "unneeded" for h in off["smaller"]["hints"])      # no pass, no item
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    doc = proofs.what_to_prove(root)
    assert len(fake.prompts) == 1 and "code this change adds that is not needed" in fake.prompts[0]
    assert "inputs the new logic gets wrong" in fake.prompts[0]        # the Case part: the same call
    subs = [h.get("sub") for h in doc["smaller"]["hints"] if h["kind"] == "unneeded"]
    assert sorted(subs) == ["comments", "param", "wrapper"] and len(doc["smaller"]["hints"]) <= UN.PART_MAX
    assert doc["smaller"]["lines"] == sum(h["lines"] for h in doc["smaller"]["hints"])
    assert all(r["kind"] != "smaller" for r in doc["items"])            # never rows
    proofs.what_to_prove(root)
    assert len(fake.prompts) == 1       # once per base
    # [prove] smaller_unneeded = false: not in the prompt
    root2 = repo(tmp_path / "r2", BASE, CHANGE)
    (root2 / "codecop.toml").write_text("[prove]\nsmaller_unneeded = false\n")
    fake2 = Runner([PARAM])
    monkeypatch.setattr("codecop.agent.get_runner", lambda *a, **k: fake2)
    doc2 = proofs.what_to_prove(root2)
    assert fake2.prompts and "not needed" not in fake2.prompts[0] and all(h["kind"] != "unneeded" for h in doc2["smaller"]["hints"])


def test_a_declined_item_does_not_come_back_and_a_taken_one_is_counted(tmp_path, monkeypatch):
    root = repo(tmp_path / "r", BASE, CHANGE)
    monkeypatch.setattr("codecop.agent.get_runner", lambda *a, **k: Runner([PARAM, COMMENTS, WRAPPER]))
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    doc = proofs.what_to_prove(root)
    by = {h["sub"]: h for h in doc["smaller"]["hints"] if h["kind"] == "unneeded"}
    with pytest.raises(RUN.ProveError, match="decline one, give the reason"):
        proofs.prove(root, by["wrapper"]["id"])
    got = proofs.prove(root, by["wrapper"]["id"], skip="export_all is the public name the CLI documents")
    assert got["answer"].startswith("Declined: app/export.py:13") and got["item"]["kind"] == "smaller"
    doc = proofs.what_to_prove(root)
    assert by["wrapper"]["id"] not in {h["id"] for h in doc["smaller"]["hints"]} and "count" not in doc["smaller"]
    # the agent takes the comments hint: the count says so, once
    (root / "app" / "export.py").write_text("\n".join(ln for ln in EXPORT.split("\n") if not ln.strip().startswith("#")))
    doc = proofs.what_to_prove(root)
    c = doc["smaller"]["count"]
    assert (c["shown"], c["taken"], c["lines_removed"], c["declined"]) == (4, 1, 3, 1)
    assert doc["smaller"]["count_line"] == "Could be smaller: 4 hints, 1 taken, about 3 lines removed, 1 declined"
    from codecop import prooflist
    assert prooflist.what_to_prove(root)["could_be_smaller_count"] == doc["smaller"]["count_line"]
    with pytest.raises(RUN.ProveError, match="no hint `cs_0000000000`"):
        proofs.prove(root, "cs_0000000000", skip="x")


def test_the_count_line_on_the_pull_request():
    s = {"items": [], "said": "Nothing to check in this change, which is fine."}
    c = {"shown": 3, "taken": 2, "lines_removed": 31, "declined": 0}
    assert ci.section({**s, "smaller": {"lines": 0, "hints": [], "count": c}})[-1] == \
        "Could be smaller: 3 hints, 2 taken, about 31 lines removed · [view](codecop:change)"
    assert ci.section({**s, "smaller": {"lines": 12, "hints": [{"name": "x"}], "count": c}})[-1] == \
        "Could be smaller: 3 hints, 2 taken, about 31 lines removed; about 12 lines more could go · [view](codecop:change)"
    assert ci.section({**s, "smaller": {"lines": 12, "hints": [{"name": "x"}]}})[-1] == \
        "This change could be about 12 lines smaller · [view](codecop:change)"
    assert UN.count_line({"shown": 2, "taken": 0}) == ""


def test_the_part_rides_in_the_filter_and_case_prompt_only_when_its_gate_is_on(tmp_path):
    root = repo(tmp_path / "r", BASE, {"README.md": "words\n"})
    assert not UN.gate(root, CH.read(root), proofs.settings_of({}))["on"]
    root = repo(tmp_path / "s", BASE, CHANGE)
    st = proofs.settings_of({})
    assert UN.gate(root, CH.read(root), st)["on"] and not UN.gate(root, CH.read(root), {**st, "smaller_unneeded": False})["on"]
    assert '"unneeded": [{"kind": "param | wrapper' in RF.PASS_REPLY.format(words="", diff="", unneeded=UN.reply(True))


def test_prose_naming_a_function_is_not_a_value_and_a_trait_method_branch_is_not_dead(tmp_path):
    lone = EXPORT.split("\n\n\ndef export_all")[0] + "\n"
    caller = '"""Pages: `export_rows` turns rows into text, export_rows writes them."""\nfrom app.export import export_rows\n\n\ndef page(qs):\n    return export_rows(qs, "{}")\n'
    root = repo(tmp_path / "prose", BASE, {"app/export.py": lone, "app/views.py": caller})
    ch = CH.read(root)
    got, _ = UN.verify(root, ch, [PARAM], UN.facts(root, ch))
    assert [h["sub"] for h in got] == ["param"]
    rs = ("pub trait Dir { fn among(&self, e: &[String]) -> Vec<String>; }\npub struct Db;\nimpl Dir for Db {\n"
          "    fn among(&self, e: &[String]) -> Vec<String> {\n        if e.is_empty() {\n            return Vec::new();\n        }\n"
          "        e.to_vec()\n    }\n}\n")
    root = repo(tmp_path / "rs", {"src/lib.rs": "pub fn x() {}\n"}, {"src/dir.rs": rs, "src/use.rs": "fn go(d: &Db) { d.among(&[\"a\".into()]); }\n"})
    ch = CH.read(root)
    assert UN.verify(root, ch, [{"kind": "dead_branch", "where": "src/dir.rs:5", "evidence": "src/use.rs:1"}], UN.facts(root, ch)) == \
        ([], {"a trait method": 1})
