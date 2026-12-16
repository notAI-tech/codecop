"""The smaller kind ("Could be smaller"): the four finders, their guards, the ranking, the list in findings.json."""

from pathlib import Path

from codecop import callgraph
from codecop.kinds import get, pipeline
from codecop.kinds.smaller import finders as F, task

from test_callgraph import git_repo


def body(name: str, n: int = 24, salt: str = "") -> str:
    lines = [f"def {name}(data, rate):", "    total = 0"]
    lines += [f"    v{i}{salt} = data.get('k{i}', 0) * rate + shift{salt}_{i % 5}(total, v{max(0, i - 1)}{salt} if {i} else 0)" for i in range(n)]
    lines += ["    return total", "", ""]
    return "\n".join(lines)


def test_duplicates_unused_and_their_guards(tmp_path):
    root = git_repo(tmp_path / "r", {
        "app/a.py": body("totals_a") + body("old_report", 40, salt="x") + "def main():\n    return totals_a({}, 1)\n",
        "app/b.py": body("totals_b") + "def go():\n    return totals_b({}, 2)\n",
        "app/c.py": body("totals_c") + "def run_c():\n    return totals_c({}, 3)\n",
        # unused, but registered by a decorator, read in a template, called by a visitor or looked up at run time
        "app/web.py": "import flask\napp = flask.Flask(__name__)\n\n\n@app.route('/x')\n" + body("page", 30, salt="p")
                      + body("from_template", 30, salt="t")
                      + "class V(ast.NodeVisitor):\n" + "\n".join("    " + ln for ln in body("visit_Call", 30, salt="v").split("\n")),
        "app/dyn.py": "class D:\n    def go(self, k):\n        return getattr(self, f'_{k}')()\n\n"
                      + "\n".join("    " + ln for ln in body("_hidden", 30, salt="h").replace("(data, rate)", "(self, data, rate)").split("\n")),
        "templates/x.html": "{{ from_template() }}\n",
    }, commits=2)
    g = callgraph.build(root)
    got = F.find(g)
    subs = {(it["sub"], it["name"]) for it in got["items"]}
    dup = next(it for it in got["items"] if it["sub"] == "dup_fn")
    assert {m["name"] for m in dup["members"]} == {"totals_a", "totals_b", "totals_c"}
    assert dup["lines"] == 2 * (dup["end"] - dup["line"] + 1) and dup["kind"] == "duplicate"
    assert ("unused_fn", "old_report") in subs
    for kept in ("page", "from_template", "visit_Call", "_hidden", "main", "go"):
        assert all(it["name"] != kept for it in got["items"]), kept
    for it in got["items"]:
        assert it["edits"] == 2 and it["what"] and it["do"] and it["where"].startswith("app/")


def test_declared_copies_are_not_listed(tmp_path):
    funcs = body("one") + body("two", salt="2") + body("three", salt="3")
    root = git_repo(tmp_path / "r", {
        "pkg/rules.py": "\"\"\"The rules.\"\"\"\n" + funcs,
        "server/shared.py": "\"\"\"A byte-identical copy of pkg/rules.py (the server image does not carry the package).\"\"\"\n" + funcs,
        "lib/x.py": "\"\"\"x\"\"\"\n" + funcs,
        "lib/y.py": "\"\"\"y\"\"\"\n" + funcs,
        "tests/test_same.py": "def test_x_is_y():\n    # lib/x.py and lib/y.py must stay identical\n    assert open('lib/x.py').read() == open('lib/y.py').read()\n",
    }, commits=3)
    g = callgraph.build(root)
    pairs = F.declared_copies(g)
    assert ("lib/x.py", "lib/y.py") in pairs and ("*", "server/shared.py") in pairs
    got = F.find(g)
    for it in got["items"]:
        files = {m["file"] for m in it["members"]}
        if it["kind"] in ("copy", "duplicate"):
            assert files != {"lib/x.py", "lib/y.py"} and "server/shared.py" not in files
    # files that say nothing are listed as one copy: pkg/rules.py with one of lib/x.py or lib/y.py
    copy = [it for it in got["items"] if it["sub"] == "dup_file"]
    assert copy and all("pkg/rules.py" in {m["file"] for m in it["members"]} for it in copy)


def test_ranking_caps_splits_drops_items_under_the_floor_and_can_be_empty():
    sizes = {"P98": 1000, "L99": 100}
    longs = [{"sub": "long_file", "file": f"f{i}.py", "line": 1, "end": 5000, "removable": 0, "edits": 50, "size": 5000, "name": "",
              "members": [{"file": f"f{i}.py", "line": 1, "end": 5000, "name": ""}]} for i in range(5)]
    small = [{"sub": "unused_fn", "file": "g.py", "line": 3, "end": 6, "removable": 4, "edits": 1, "name": "tiny",
              "members": [{"file": "g.py", "line": 3, "end": 6, "name": "tiny"}]}]
    out = F.rank(longs + small, sizes)
    assert sum(1 for it in out if it["kind"] == "split") == F.MAX_SPLITS
    assert all(it["name"] != "tiny" for it in out) and all(it["size"] == "larger" for it in out)
    assert F.rank(small, sizes) == []
    many = [{"sub": "dup_fn", "file": f"d{i}.py", "line": 1, "end": 40, "removable": 80, "edits": 3, "name": f"n{i}",
             "members": [{"file": f"d{i}.py", "line": 1, "end": 40, "name": f"n{i}"}, {"file": f"e{i}.py", "line": 1, "end": 40, "name": f"n{i}"}]}
            for i in range(30)]
    assert len(F.rank(many, sizes)) == F.MAX_ITEMS


def test_task_names_files_action_lines_and_the_test_check():
    it = {"id": "CS-2", "kind": "duplicate", "sub": "dup_fn", "what": "Near-duplicate functions", "do": "Keep one `f` and call it from the other 1 place",
          "lines": 24, "size": "small", "members": [{"file": "a.py", "line": 3, "end": 27, "name": "f"}, {"file": "b.py", "line": 9, "end": 33, "name": "f"}]}
    text = task(it)
    assert "a.py:3-27" in text and "b.py:9-33" in text and "about 24 lines" in text and "tests" in text and "Small task" in text
    assert "Larger task" in task({**it, "kind": "split", "size": "larger", "lines": 0})


def test_kind_files_no_findings_and_puts_its_list_in_findings_json(tmp_path):
    root = git_repo(tmp_path / "r", {"app/a.py": body("totals_a") + "def main():\n    return totals_a({}, 1)\n",
                                     "app/b.py": body("totals_b") + "def go():\n    return totals_b({}, 2)\n",
                                     "app/c.py": body("totals_c") + "def run_c():\n    return totals_c({}, 3)\n",
                                     "web/P.vue": "<template/>\n"}, commits=2)
    out = tmp_path / "out"
    out.mkdir()
    k = get("smaller")
    doc = pipeline.run_kind(k, pipeline.context(root, out, "smaller", inventory={}))
    assert doc["findings"] == [] and len(doc["candidates"]) == 1
    assert (out / "callgraph.json").exists() and (out / "smaller.json").exists()
    assert doc["coverage"]["line"] == "not parsed: 1 .vue file"
    data = pipeline.merge({"findings": []}, out, ["smaller"])
    sec = data["kinds"]["smaller"]
    assert data["findings"] == [] and sec["findings"] == 0
    assert [it["id"] for it in sec["items"]] == ["CS-1"] and sec["items"][0]["task"].startswith("Could be smaller CS-1")
    assert sec["removable"] == sec["items"][0]["lines"]
    html = pipeline.report_html(out, data, root)
    assert "Could be smaller" in html and "CS-1" in html


def test_a_clean_repository_gets_an_empty_list(tmp_path):
    root = git_repo(tmp_path / "r", {"app/a.py": "def one():\n    return 1\n\n\ndef two():\n    return one() + 1\n",
                                     "app/main.py": "from app.a import two\n\nprint(two())\n"})
    assert F.find(callgraph.build(root))["items"] == []


def test_mcp_scan_text_lists_items_and_their_tasks(tmp_path):
    from codecop.kinds import smaller
    root = git_repo(tmp_path / "r", {"app/a.py": body("totals_a") + "def main():\n    return totals_a({}, 1)\n",
                                     "app/b.py": body("totals_b") + "def go():\n    return totals_b({}, 2)\n",
                                     "app/c.py": body("totals_c") + "def run_c():\n    return totals_c({}, 3)\n"}, commits=2)
    out = tmp_path / "out"
    assert "Not read yet" in smaller.agent_text(out)
    smaller.build(root, out)
    text = smaller.agent_text(out)
    assert "CS-1 [Near-duplicate functions] app/a.py:1-27" in text and "never counted as findings" in text
    assert "Could be smaller CS-1" in text and "tests; they must still pass" in text
    (out / "smaller.json").write_text('{"schema_version": 1, "items": []}')
    assert smaller.agent_text(out).startswith(smaller.EMPTY)


def _commit(root: Path, files: dict[str, str], msg: str) -> None:
    import subprocess
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", msg], check=True)


def test_change_hints_a_near_copy_and_an_unread_export_and_nothing_else(tmp_path, monkeypatch):
    from codecop.kinds.smaller import change
    from codecop.proofs import change as CH
    import subprocess
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = git_repo(tmp_path / "r", {"app/a.py": body("totals_a") + "def main():\n    return totals_a({}, 1)\n",
                                     "app/use.py": "from app.a import main\n\nmain()\n"})
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    _commit(root, {"app/b.py": body("totals_b") + body("never_read", 12, salt="z") + "def go():\n    return totals_b({}, 2)\n",
                   "app/c.py": "from app.b import go\n\ngo()\n",
                   "app/shared.py": "\"\"\"A byte-identical copy of app/a.py.\"\"\"\n" + body("totals_s")}, "change")
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    got = change.hints(root, CH.read(root, base, head))
    by = {h["name"]: h for h in got["hints"]}
    assert set(by) == {"totals_b", "never_read", "totals_s"}, got
    assert by["totals_s"]["kind"] == "unread"       # read nowhere; as a declared copy it is never hinted as the same
    assert by["totals_b"]["kind"] == "same" and by["totals_b"]["other"]["file"] == "app/a.py" and by["totals_b"]["pct"] >= 80
    assert "the same as `totals_a` at app/a.py:1: call or extend it; about 2" in change.line(by["totals_b"])
    assert by["never_read"]["kind"] == "unread" and got["lines"] == sum(h["lines"] for h in got["hints"])
    assert change.pr_line(got) == f"This change could be about {got['lines']} lines smaller"
    # once the agent reuses the existing function and drops the unread one, nothing is said
    _commit(root, {"app/b.py": "from app.a import totals_a\n\n\ndef go():\n    return totals_a({}, 2)\n",
                   "app/c.py": "from app.b import go\nfrom app.shared import totals_s\n\ngo()\ntotals_s({}, 1)\n"}, "smaller")
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert change.hints(root, CH.read(root, base, head))["hints"] == [] and change.pr_line({"hints": []}) == ""


def test_the_pull_request_gets_one_line_only_when_a_hint_remains():
    from codecop.proofs import ci
    s = {"items": [], "said": "Nothing to check in this change, which is fine."}
    assert not any("smaller" in ln for ln in ci.section(s))
    lines = ci.section({**s, "smaller": {"lines": 31, "hints": [{"name": "x"}]}})
    assert lines[-1] == "This change could be about 31 lines smaller · [view](codecop:change)"
    g = ci.gate({**s, "smaller": {"lines": 31, "hints": [{"name": "x"}]}}, True)
    assert {k: v for k, v in g.items() if k != "smaller"} == ci.gate(s, True)


def test_split_hint_only_for_substantial_growth_and_no_claim_of_lines_saved(tmp_path, monkeypatch):
    from codecop.kinds.smaller import change, unneeded
    from codecop.proofs import change as CH

    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = git_repo(tmp_path / "repo", {"app/rates.py": body("compute", 72)})
    rates = root / "app/rates.py"
    rates.write_text(body("compute", 92))
    ch = CH.read(root, "HEAD")
    sec = change.hints(root, ch)
    assert [h["kind"] for h in sec["hints"]] == ["long_function"], sec
    one = sec["hints"][0]
    assert one["size"] == 95 and one["lines"] == sec["lines"] == 0
    assert "compute" in change.line(one) and "0 lines" not in change.line(one)
    assert "splitting" in change.pr_line(sec) and "0 lines" not in change.pr_line(sec)
    unneeded.finish(root, ch["base"], sec, [])
    rates.write_text(body("compute", 78) + "# a note\n" * 80)
    quiet = change.hints(root, CH.read(root, "HEAD"))
    assert quiet["hints"] == []
    taken = unneeded.finish(root, ch["base"], quiet, [])
    assert taken["count"]["taken"] == 1 and "lines removed" not in taken["count_line"]


def test_long_file_but_no_noisy_splits_for_tiny_edits_tests_or_mirrors(tmp_path):
    from codecop.kinds.smaller import change
    from codecop.proofs import change as CH

    def parts(n):
        return "".join(body(f"compute{i}", n, salt=f"s{i}") for i in range(10))

    files = ("app/rates.py", "app/tiny.py", "app/mirror.py", "tests/test_rates.py", "generated/rates.py")
    root = git_repo(tmp_path / "repo", {rel: parts(38) for rel in files})
    for rel in files:
        (root / rel).write_text(parts(43))
    (root / "app/tiny.py").write_text(parts(38).replace("total = 0", "total = 1", 1))
    (root / "app/mirror.py").write_text("# kept in sync with app/rates.py\n" + parts(43))
    sec = change.hints(root, CH.read(root, "HEAD"))
    assert [(h["kind"], h["file"], h["size"]) for h in sec["hints"]] == [("long_file", "app/rates.py", 460)], sec


def test_changed_block_reuses_existing_code_even_when_neither_function_is_new(tmp_path):
    from codecop.kinds.smaller import change
    from codecop.proofs import change as CH

    block = "".join(f"    total += apply_{i}(rate, data)\n" for i in range(12))
    first = body("quote", 20).replace("    return total", block + "    return total")
    second = body("checkout", 20, salt="second")
    root = git_repo(tmp_path / "repo", {"app/billing.py": first + second})
    billing = root / "app/billing.py"
    billing.write_text(first + second.replace("    return total", block + "    return total"))
    sec = change.hints(root, CH.read(root, "HEAD"))
    assert [h["kind"] for h in sec["hints"]] == ["repeated_block"], sec
    one = sec["hints"][0]
    assert one["other"]["name"] == "quote" and "checkout" in one["what"]
    assert one["line"] > one["other"]["line"]
    billing.write_text(first + second.replace("    return total", block.replace("rate,", "price,") + "    return total"))
    assert change.hints(root, CH.read(root, "HEAD"))["hints"] == []


def test_distinct_test_cases_are_not_reusable_helpers(tmp_path, monkeypatch):
    from codecop.kinds.smaller import change
    from codecop.proofs import change as CH

    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = git_repo(tmp_path / "repo", {"tests/test_orders.py": body("test_regular") + body("make_sample", salt="sale")})
    (root / "tests/test_refunds.py").write_text(body("test_refund").replace("'k0'", "'refund'") + body("make_refund", salt="sale"))
    sec = change.hints(root, CH.read(root, "HEAD"))
    assert [(h["name"], h["other"]["name"]) for h in sec["hints"]] == [("make_refund", "make_sample")], sec
