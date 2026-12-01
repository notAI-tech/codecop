"""The regex kind (kinds/regex): the parser and static check, the rule-made rewrites, each language's extractor, the
harness on a real catastrophic pattern on CPython (with its hard timeout), and the kind end to end: `codecop scan --only
regex` finds, sets aside, measures, fixes with the same matches, stops at a bound, asks the agent through the one run
budget for what rules cannot rewrite, and `codecop mcp` answers. Only CPython is required; other engines are optional."""

import json
import random

import pytest
from typer.testing import CliRunner

from codecop import agentfacts, cli, kinds
from codecop.agent import AgentResult
from codecop.kinds.regex import extract, harness, measure as M, syntax

FAST = {"budget_ms": 150, "max_input_bytes": 16384, "slow_ms": 5, "timeout_s": 5, "runs": 3, "corpus_size": 300, "families": 2,
        "bounded_ok_ms": 5}


# ---- the parser and the static check ----------------------------------------------------------------------------------

def test_parser_reads_the_flavors_and_keeps_spans():
    p = syntax.parse(r"(?P<host>[a-z]+)\.(?:com|net){1,3}+$", "python")
    reps = [n for n in p.walk() if n.kind == "rep"]
    assert {(r.lo, r.hi, r.possessive) for r in reps} == {(1, None, False), (1, 3, True)}
    assert p.groups == 1
    assert syntax.parse(r"(?<y>\d{4})-\k<y>", "js").groups == 1
    assert syntax.parse(r"(?i)\bfoo\b", "rust").flags["i"] is True
    verbose = syntax.parse("a  +  # many a\n b", "python", "x")
    assert [n.kind for n in verbose.root.items] == ["rep", "char"]
    with pytest.raises(syntax.Unsupported):
        syntax.parse(r"(a)\1", "go")
    with pytest.raises(syntax.Unsupported):
        syntax.parse("(unclosed", "python")


def test_static_check_names_the_risky_shapes_and_leaves_safe_ones():
    def codes(p, api="search", flavor="python"):
        return [i.code for i in syntax.analyse(syntax.parse(p, flavor), api)]
    assert "nested_quantifier" in codes(r"s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com", "fullmatch")    # a host name pattern
    assert codes(r"\d+\.\s") == ["search_restart"]                                              # a numbered list item
    assert "search_restart" in codes(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")                           # the email guard
    assert "overlapping_alternation" in codes(r"\((?:\\.|[^()])*?\)", "search")                  # a balanced-parentheses guard
    assert codes(r"^\w+$") == [] and codes(r"[a-z]+", "fullmatch") == [] and codes(r"\d+") == []
    assert codes(r"\s+$", "search", "go") == [], "Go's engine is linear: no backtracking issue"
    assert codes(r"\bfoo\b", flavor="rust") == ["unicode_boundary"]
    assert codes(r"(?-u:\b)foo(?-u:\b)", flavor="rust") == []


def test_rule_rewrites_are_text_edits_of_the_pattern():
    p = syntax.parse(r"s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com", "python")
    iss = syntax.analyse(p, "fullmatch")[0]
    got = [r.pattern for r in syntax.rewrites(p, iss)]
    assert r"s3(?:[.-][a-z0-9-]++)*\.amazonaws\.com" in got
    assert syntax.rewrites(p, iss, python_version=(3, 10)) == [], "possessive repeats need Python 3.11"
    q = syntax.parse(r"\d+\.\s", "python")
    assert r"(?<!\d)\d+\.\s" in [r.pattern for r in syntax.rewrites(q, syntax.analyse(q)[0])]
    rs = syntax.parse(r"\breturn\b|\w+\(", "rust")
    assert syntax.rewrites(rs, syntax.analyse(rs)[0])[0].pattern == r"(?-u:\b)return(?-u:\b)|\w+\("
    assert syntax.scan_families(syntax.parse(r"[{};]|\w+\s*\([^)]*\)", "rust"))[0]["pump"].count("(") == 1


def test_corpus_holds_members_and_attack_strings():
    p = syntax.parse(r"s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com", "python")
    fam = {"prefix": "s3", "pump": "-", "suffix": "!"}
    c = syntax.corpus(p, random.Random(1), 200, families=[fam], extra=["s3.eu-west-1.amazonaws.com"])
    import re
    assert len(c) >= 200 and "" in c and "s3--!" in c and "s3.eu-west-1.amazonaws.com" in c
    assert sum(1 for s in c if re.fullmatch(p.pattern, s)) >= 20


# ---- the extractors -------------------------------------------------------------------------------------------------------

def _write(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return list(files)


def test_python_extractor_resolves_constants_uses_bounds_and_tables(tmp_path):
    files = _write(tmp_path, {"app/a.py": '''import re
PREFIX = r"s3"
HOST_RE = re.compile(PREFIX + r"(?:[.-][a-z0-9-]+)*", re.I)
WORDS = ["foo", "bar+"]
TABLE = [re.compile(w) for w in WORDS]
MAX = 200

def check(h, body):
    body = body[:MAX]
    if HOST_RE.fullmatch(h):
        return re.search(r"\\d+\\.\\s", body)
    for x in h:
        re.sub("a+", "", x[:50])
''', "app/b.py": '''from app.a import HOST_RE
import re

def other(text):
    return HOST_RE.search(text)


class Router:
    def __init__(self):
        self.steps = [re.compile(r"first.*?then", re.I), re.compile(r"\\d+\\.\\s")]
'''})
    sites = extract.python_sites(tmp_path, files)
    by = {(s["file"], s["line"]): s for s in sites}
    use = by[("app/a.py", 10)]
    assert use["pattern"] == r"s3(?:[.-][a-z0-9-]+)*" and use["flags"] == "i" and use["api"] == "fullmatch" and use["mode"] == "full"
    assert use["symbol"] == "check" and use["def_line"] == 3 and use["compiled"] == "once"
    lit = by[("app/a.py", 11)]
    assert lit["bound"] == {"n": 200, "line": 9, "text": "body = body[:MAX]"} and lit["api"] == "search"
    loop = by[("app/a.py", 13)]
    assert loop["in_loop"] and loop["bound"]["n"] == 50
    assert by[("app/b.py", 5)]["pattern"] == use["pattern"], "a compiled pattern imported from another module"
    table = [s for s in sites if s.get("table")]
    assert [(s["line"], s["pattern"]) for s in table if s["file"] == "app/a.py"] == [(4, "foo"), (4, "bar+")]
    kept = [(s["line"], s["pattern"], s["flags"], s["compiled"]) for s in sites if s["name"] == "(collection)"]
    assert kept == [(10, "first.*?then", "i", "once"), (10, r"\d+\.\s", "", "once")], "patterns kept in a list are sites too"


def test_go_java_ts_rust_extractors(tmp_path):
    files = _write(tmp_path, {
        "svc/link.go": '''package svc
import ("regexp"; "sync")
const permalink = `^[a-z]+/pl/[a-z0-9]{26}$`
var idRe = regexp.MustCompile(`^[0-9]+$`)
var lazy = sync.OnceValue(func() *regexp.Regexp { return regexp.MustCompile(`x+`) })
func IsLink(p string) bool { ok, _ := regexp.MatchString(permalink, p); return ok }
func Ids(xs []string) { for _, x := range xs { r := regexp.MustCompile(`a|b`); r.FindAllString(x, -1); idRe.MatchString(x) } }
''',
        "src/main/java/A.java": '''class A {
  private static final Pattern P = Pattern.compile("[a-z]+@[a-z]+", Pattern.CASE_INSENSITIVE);
  boolean ok(String s) { return P.matcher(s).find() && s.matches("\\\\d+") && s.split(",").length > 1 && s.split("\\\\s+").length > 0; }
}''',
        "server/api/route.ts": '''const SLUG = /^[a-z-]+$/;
export function check(xs: string[]) { for (const x of xs) { if (SLUG.test(x)) {} new RegExp("a+" + "b", "g"); "a".replace(/\\s+$/g, ""); } }
''',
        "web/components/Form.tsx": "export const ok = (v: string) => /^\\w+$/.test(v);\n",
        "server/static/swagger-ui-bundle.js": "function f(s){return /\\s+$/.test(s)}\n",
        "worker/src/text.rs": '''use regex::Regex;
use std::sync::LazyLock;
static TOKEN_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\\bfn\\b|\\w+\\(").unwrap());
pub fn is_code(s: &str) -> bool { let n = TOKEN_RE.find_iter(s).count(); n >= 4 }
pub fn few(s: &str) -> usize { std::cmp::min(2, TOKEN_RE.find_iter(s).count()) }
pub fn each(xs: &[&str]) { for x in xs { let r = Regex::new(r"a+").unwrap(); r.is_match(x); } }
'''})
    go = extract.go_sites(tmp_path, [f for f in files if f.endswith(".go")])
    g = {(s["line"], s["api"]): s for s in go}
    assert g[(6, "MatchString")]["pattern"] == "^[a-z]+/pl/[a-z0-9]{26}$" and g[(6, "MatchString")]["compiled"] == "function"
    assert g[(7, "FindAllString")]["compiled"] == "loop" and g[(7, "MatchString")]["compiled"] == "once"
    assert all(s["compiled"] == "once" for s in go if s["pattern"] == "x+"), "sync.OnceValue compiles once"
    java = extract.java_sites(tmp_path, [f for f in files if f.endswith(".java")])
    j = {s["api"]: s for s in java}
    assert j["find"]["pattern"] == "[a-z]+@[a-z]+" and j["find"]["flags"] == "i" and j["find"]["compiled"] == "once"
    assert j["matches"]["pattern"] == r"\d+" and j["matches"]["compiled"] == "function"
    assert [s["pattern"] for s in java if s["api"] == "split"] == [r"\s+"], "split(\",\") is String's fast path"
    ts = extract.ts_sites(tmp_path, [f for f in files if f.endswith((".ts", ".tsx", ".js"))])
    t = {(s["file"], s["api"], s["pattern"]): s for s in ts}
    assert t[("server/api/route.ts", "test", "^[a-z-]+$")]["in_loop"]
    assert t[("server/api/route.ts", "new", "a+b")]["compiled"] == "loop"
    assert t[("server/api/route.ts", "replace", r"\s+$")]["flags"] == "g"
    assert t[("web/components/Form.tsx", "test", r"^\w+$")]["flows"] == "browser"
    assert t[("server/static/swagger-ui-bundle.js", "test", r"\s+$")]["flows"] == "vendored", "a checked-in bundle is not the project's code"
    from codecop.kinds.regex import Regex
    assert Regex().set_aside({"flows": "vendored"}) == "vendored or minified bundle"
    rs = extract.rust_sites(tmp_path, [f for f in files if f.endswith(".rs")])
    counts = sorted((s["line"], s.get("take")) for s in rs if s["api"] == "count")
    assert counts == [(4, 4), (5, 2)]
    assert any(s["compiled"] == "loop" and s["pattern"] == "a+" for s in rs)


# ---- the harness ------------------------------------------------------------------------------------------------------------

def test_harness_measures_a_catastrophic_pattern_on_cpython_and_kills_at_the_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    eng = harness.Engines({"timeout_s": 3})
    assert eng.available("python")[0]
    st = M.settings_of({**FAST, "budget_ms": 200, "timeout_s": 3})
    fam = {"prefix": "", "pump": "a", "suffix": "!"}
    curve = M.grow(eng, "python", r"^(a+)+$", "", "search", fam, st)
    assert curve["fit"]["order"] == "exponential" and curve["stopped"] or curve["killed"]
    assert max(p[1] for p in curve["points"]) > 50
    safe = M.grow(eng, "python", r"^(a++)+$", "", "search", fam, st)
    assert safe["fit"]["order"] in ("linear", "flat") and not safe["killed"]
    # a single call that never ends is killed at the hard timeout; what was written before is kept
    lines, killed, took = eng.call("python", {"op": "time", "pattern": r"(a|a)+$", "flags": "", "mode": "search",
                                              "inputs": ["a" * 5 + "!", "a" * 60 + "!"], "runs": 1, "budget_ms": 10 ** 9}, timeout_s=2)
    assert killed and took < 6 and lines and lines[0]["i"] == 0
    same = M.same_matches(eng, "python", r"(a+)+$", r"(a++)+$", "", "search", ["", "a", "aa!", "b", "aaa"], st)
    assert same["held"] and same["compared"] == 5
    diff = M.same_matches(eng, "python", r"a+b", r"a+c", "", "search", ["ab", "ac", "x"], st)
    assert diff["held"] is False and diff["differed"] == 2 and diff["example"] == "ab"


def test_an_engine_that_is_not_there_is_never_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    eng = harness.Engines()
    ok, why = eng.available("node")
    assert not ok and "not installed" in why
    with pytest.raises(harness.Unavailable):
        eng.call("go", {"op": "version"})


# ---- the kind end to end -------------------------------------------------------------------------------------------------

APP = '''import re
from flask import Flask, request
app = Flask(__name__)

HOST_RE = re.compile(r"s3(?:[.-][a-z0-9-]+)*\\.amazonaws\\.com")
NUM_RE = re.compile(r"\\d+\\.\\s")
SAFE_RE = re.compile(r"^[a-z]+$")
ODD_RE = re.compile(r"(?:\\\\.|[^()])*?\\)")


@app.route("/host")
def host():
    return str(bool(HOST_RE.fullmatch(request.args["h"])))


@app.route("/num")
def num():
    return str(NUM_RE.search(request.get_data(as_text=True)))


@app.route("/short")
def short():
    text = request.get_data(as_text=True)
    text = text[:100]
    return str(NUM_RE.search(text))


@app.route("/safe")
def safe():
    return str(SAFE_RE.match(request.args["x"]))


@app.route("/odd")
def odd():
    return str(ODD_RE.search(request.args["x"]))
'''
TEST = '''import re
def test_x():
    assert re.search(r"(a+)+$", "aaaa")
'''


def repo(tmp_path):
    (tmp_path / "app").mkdir(parents=True)
    (tmp_path / "app" / "views.py").write_text(APP)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_views.py").write_text(TEST)
    (tmp_path / "codecop.toml").write_text("[kinds.regex]\n" + "\n".join(f"{k} = {v}" for k, v in FAST.items()) + "\n")
    return tmp_path


class Agent:
    """A fake agent: for each id, a rewrite (verified by the harness, never trusted)."""
    name = "fake"

    def __init__(self, rewrite):
        self.rewrite, self.prompts = rewrite, []

    def billing_mode(self):
        return "api_key"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=None):
        self.prompts.append(prompt)
        import re as _re
        ids = _re.findall(r"- id (\S+):", prompt)
        return AgentResult(output={"answers": [{"id": i, "rewrite": self.rewrite, "bounded": False} for i in ids]}, cost_usd=0.2, duration_s=1.0)


def _scan(root, out, *extra):
    return CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "regex", *extra], env={"COLUMNS": "200"})


def test_scan_only_regex_measures_fixes_bounds_and_sets_aside(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    root, out = repo(tmp_path / "r"), tmp_path / "out"
    got = _scan(root, out, "--no-agent")
    assert got.exit_code == 0, got.output
    data = json.loads((out / "findings.json").read_text())
    found = {f["site"]["symbol"]: f for f in data["findings"]}
    assert all(f["kind"] == "regex" and f["finding"].startswith("R-") for f in found.values())
    host = found["host"]
    assert host["outcome"]["state"] == "fixed" and host["fix"]["change"] == "possessive_quantifier"
    assert host["proof"]["sameness"]["check"] == "same_matches" and host["proof"]["sameness"]["held"] is True
    assert host["proof"]["measures"][0]["name"] == "time_at_size" and host["proof"]["measures"][0]["ratio"] < 0.2
    assert host["regex"]["order"] == "exponential" and [s["name"] for s in host["proof"]["series"]] == ["before", "after"]
    assert host["origin"]["kind"] == "http"
    assert found["num"]["outcome"]["state"] == "fixed" and found["num"]["fix"]["after"] == r"(?<!\d)\d+\.\s"
    short = found["short"]["outcome"]
    assert short["state"] == "nothing_to_gain" and short["reason"] == "regex.input_bounded"
    assert short["evidence"]["input_bound"] == 100 and short["evidence"]["evidence"] == "app/views.py:24"
    assert "safe" not in found, "no super-linear structure: not a candidate"
    aside = json.loads((out / "kinds" / "regex-set-aside.json").read_text())
    assert aside["set_aside"] == {"not on a server path (test)": 1}
    assert "blocked" not in json.dumps([kinds.STATE_WORDS[f["outcome"]["state"]] for f in found.values()]).lower()
    # a second scan measures nothing again: the curves are kept per pattern, engine version and settings
    cache = json.loads((out / "kinds" / "regex-measure.json").read_text())
    assert _scan(root, out, "--no-agent").exit_code == 0
    assert json.loads((out / "kinds" / "regex-measure.json").read_text()).keys() == cache.keys()


def test_what_rules_cannot_rewrite_goes_to_the_agent_once_and_its_rewrite_is_measured(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    root, out = repo(tmp_path / "r"), tmp_path / "out"
    real = syntax.rewrites
    monkeypatch.setattr(syntax, "rewrites", lambda parsed, issue, **kw: [] if "amazonaws" in parsed.pattern else real(parsed, issue, **kw))
    agent = Agent(r"s3(?>[.-][a-z0-9-]+)*\.amazonaws\.com")
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: agent)
    got = _scan(root, out, "--budget", "5")
    assert got.exit_code == 0, got.output
    assert len(agent.prompts) == 1 and "amazonaws" in agent.prompts[0]
    found = {f["site"]["symbol"]: f for f in json.loads((out / "findings.json").read_text())["findings"]}
    assert found["host"]["outcome"]["state"] == "fixed" and found["host"]["fix"]["change"] == "agent_rewrite"
    assert _scan(root, out, "--budget", "5").exit_code == 0
    assert len(agent.prompts) == 1, "the answer is kept per item: a re-run pays nothing"

    # without an agent, it waits: not asked yet
    out2 = tmp_path / "out2"
    assert _scan(root, out2, "--no-agent").exit_code == 0
    host = {f["site"]["symbol"]: f for f in json.loads((out2 / "findings.json").read_text())["findings"]}["host"]
    assert host["outcome"]["state"] == "not_judged" and host["outcome"]["reason"] == "not_asked"
    assert host["proof"]["measures"][0]["before"] > FAST["slow_ms"], "measured slow before anyone is asked"

    # a rewrite that matches differently is never fixed
    out3 = tmp_path / "out3"
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: Agent(r"s3(?:[.-][a-z0-9]+)*\.amazonaws\.com"))
    assert _scan(root, out3, "--budget", "5").exit_code == 0
    host = {f["site"]["symbol"]: f for f in json.loads((out3 / "findings.json").read_text())["findings"]}["host"]
    assert host["outcome"]["state"] == "blocked" and host["outcome"]["reason"] == "regex.rewrite_matches_differently"
    assert host["proof"]["sameness"]["held"] is False and host["regex"]["differs_on"]


def test_mcp_and_handoff_answer_about_a_regex_finding(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    root, out = repo(tmp_path / "r"), tmp_path / "out"
    assert _scan(root, out, "--no-agent").exit_code == 0
    st = agentfacts.Stage(out, root)
    listed = agentfacts.call(st, "findings", {"kind": "regex"})
    assert "R-001" in listed
    one = agentfacts.call(st, "statement", {"at": "app/views.py:13"})
    assert "[regex]" in one and "Sameness: same matches held" in one and "Fix:" in one and "Engine: CPython re" in one


def test_doctor_lists_the_regex_engines(monkeypatch):
    got = CliRunner().invoke(cli.app, ["doctor"], env={"COLUMNS": "200"})
    assert "regexes engine CPython re" in got.output


# ---- restart skip, required literals, word loops, counts, fold once, the stronger corpus --------------------

RESTART = [r"\{\{[^}]+\}\}", r"!\[([^\]]*)\]\([^)]*\)", r"</?[a-zA-Z_][^>]*>", r"%\([^)]*_sensitive\)s",
           r"(?is)<dependency\b[^>]*>(.*?)</dependency>", r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*",
           r"/report/.+/(?:render|export)", r"<@[^>]+>"]


def _helper(pattern, api="finditer", engine="python"):
    plan = syntax.restart_plan(syntax.parse(pattern, "python" if engine.startswith("python") else "js"))
    assert plan, pattern
    return plan, syntax.restart_helper(plan, pattern, "", engine, api)


def test_restart_plan_reads_the_opener_the_runs_and_their_stoppers():
    plan, _ = _helper(r"!\[([^\]]*)\]\([^)]*\)")
    assert plan["openers"] == [r"!\[", r"!\[([^\]]*)\]\("] and plan["stoppers"] == [r"[\]]", "[)]"], "the second run is reached by a forced way"
    plan, _ = _helper(r"</?[a-zA-Z_][^>]*>")
    assert (plan["min_len"], plan["max_len"]) == (2, 3) and len(plan["openers"]) == 1, "a variable-width opener: the first run only"
    plan, _ = _helper(r"/report/.+/(?:render|export)")
    assert plan["stoppers"] == [r"(?:(?!.)[\s\S])"]
    for p in (r"(a)[^x]*\1", r"(?:/v\d+)?/*$", r"[^x]*y", r"abc\d{2}", r"a+[^x]*y"):
        assert syntax.restart_plan(syntax.parse(p, "python")) is None, p


@pytest.mark.parametrize("pattern", RESTART)
def test_the_restart_helper_gives_every_match_the_pattern_gives(pattern):
    """The helper's own text, run here: the same match objects as finditer on the corpus, the attack families and every
    string with one character per alphabet class swapped in; and the wrappers (sub, findall, search) on top of it."""
    import re
    plan, (code, entry) = _helper(pattern)
    ns: dict = {}
    exec(code, ns)
    ns2: dict = {}
    exec(syntax.restart_helper(plan, pattern, "", "python", "sub")[0], ns2)
    rx = re.compile(pattern)
    p = syntax.parse(pattern, "python")
    fams = [f for i in syntax.analyse(p) for f in i.families[:3]] + syntax.restart_families(p, plan)
    corp = syntax.corpus(p, random.Random(3), 1500, families=fams)
    corp += syntax.class_variants(corp, syntax.alphabet_classes([p]), 6000)
    for s in corp:
        assert [(m.span(), m.groups()) for m in ns[entry](s)] == [(m.span(), m.groups()) for m in rx.finditer(s)], repr(s)
        assert ns2["sub_skip"]("<\\g<0>>", s) == rx.sub("<\\g<0>>", s)
    fa: dict = {}
    exec(syntax.restart_helper(plan, pattern, "", "python", "findall")[0], fa)
    assert all(fa["findall_skip"](s) == rx.findall(s) for s in corp[:500])


def test_the_harness_runs_the_helper_from_its_text_and_it_is_linear(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    eng = harness.Engines({"timeout_s": 5})
    st = M.settings_of({**FAST, "budget_ms": 400, "max_input_bytes": 32768})
    pattern = r"!\[([^\]]*)\]\([^)]*\)"
    plan, (code, entry) = _helper(pattern, "sub")
    cd = {"code": code, "entry": entry}
    for fam in ({"prefix": "", "pump": "![", "suffix": ""}, {"prefix": "", "pump": "![](", "suffix": ""}):
        before = M.grow(eng, "python", pattern, "", "all", fam, st)
        after = M.grow(eng, "python", pattern, "", "all", fam, st, code=cd)
        assert before["fit"]["order"] in M.SUPER and after["fit"]["order"] in ("linear", "flat"), fam
        big = before["points"][-1]
        assert M.at(after, big[0])[1] * 20 < big[1]
    p = syntax.parse(pattern, "python")
    corp = syntax.corpus(p, random.Random(1), 500) + ["![a](b)", "![", "![](![](x)"]
    assert M.same_matches(eng, "python", pattern, pattern, "", "all", corp, st, code_after=cd)["held"] is True
    wrong = {"code": "def fixed(text):\n    return [m for m in PAT.finditer(text)][:1]\n", "entry": "fixed"}
    diff = M.same_matches(eng, "python", pattern, pattern, "", "all", corp, st, code_after=wrong)
    assert diff["held"] is False and diff["differed"] > 0
    sneaky = {"code": "import os\ndef fixed(text):\n    return []\n", "entry": "fixed"}
    assert M.same_matches(eng, "python", pattern, pattern, "", "all", corp, st, code_after=sneaky)["held"] is None, "only re can be imported"


def test_required_literals_follow_the_five_rules_and_never_guess():
    import re

    def lits(p, flags=""):
        return syntax.required_literals(syntax.parse(p, "python", flags))
    assert lits(r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}") == (frozenset({"sk-"}), False)
    assert lits(r"(?:postgres|mysql|mongodb|redis)://[^\s]+", "i") == (frozenset({"postgres", "mysql", "mongodb", "redis"}), True)
    assert lits(r"(?:ab|cd)x*") == (None, False), "too short"
    assert lits(r"(?:abcd)?xyz\d+") == (frozenset({"xyz"}), False), "an optional part gives nothing"
    assert lits(r"(?:secret|\w+)key") == (frozenset({"key"}), False), "the sequence takes its best part"
    assert lits(r"(?:secret|\d+)zz")[0] is None, "an alternation with a branch that has none gives none"
    assert lits(r"café", "i")[0] in (None, frozenset({"caf"})), "a case-insensitive non-ASCII letter ends the run"
    # no literal, no match: on every generated string, a pattern that matches contains one of its literals
    for p, fl in ((r"AKIA[0-9A-Z]{16}", ""), (r"bearer\s+[A-Za-z0-9._-]{16,}", "i"), (r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----", ""),
                  (r"xox[baprs]-[0-9a-zA-Z]{10,48}", "")):
        pp = syntax.parse(p, "python", fl)
        got, ci = syntax.required_literals(pp)
        rx = re.compile(p, re.I if fl else 0)
        corp = syntax.corpus(pp, random.Random(2), 800) + ["BEARER " + "a" * 16, "ſecret bearer xxxxxxxxxxxxxxxxx", "BearerK"]
        for s in corp:
            if rx.search(s):
                hay = syntax.fold(s) if ci else s
                assert any(x in hay for x in got), (p, s)


def test_lookahead_scans_are_seen_and_measured_quadratic(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    pan = r"\b((?=.*?[a-zA-Z])(?=.*?[0-9]{4})[\w@#$%^?~-]{10})\b"           # a lookahead-heavy token pattern
    p = syntax.parse(pan, "python")
    assert syntax.analyse(p) == [], "the repeat check alone does not see it"
    iss = syntax.lookahead_issues(p)
    assert iss and iss[0].code == "lookahead_scan"
    assert syntax.lookahead_issues(syntax.parse(r"^(?=.*\d)\w+$", "python")) == [], "anchored at the start: tried once"
    eng = harness.Engines({"timeout_s": 5})
    st = M.settings_of({**FAST, "budget_ms": 300, "max_input_bytes": 32768})
    orders = [M.grow(eng, "python", pan, "", "all", f, st)["fit"]["order"] for i in iss for f in i.families]
    assert any(o in M.SUPER for o in orders)


def test_alphabet_classes_catch_what_the_generated_corpus_missed(tmp_path, monkeypatch):
    """What a generated corpus misses: a non-ASCII digit next to a lookahead."""
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    a, b = r"(?<=\d)p(?=\d)", r"(?<=\d)p(?=[0-9])"
    pa, pb = syntax.parse(a, "python"), syntax.parse(b, "python")
    reps = syntax.alphabet_classes([pa, pb])
    assert "٣" in reps and len(reps) < 20
    eng = harness.Engines({"timeout_s": 5})
    st = M.settings_of(FAST)
    base = ["1p1", "2p3", "p", "1p", ""]
    assert M.same_matches(eng, "python", a, b, "", "search", base, st)["held"] is True
    more = base + syntax.class_variants(base, reps, 2000)
    got = M.same_matches(eng, "python", a, b, "", "search", more, st)
    assert got["held"] is False and "٣" in got["example"]


def test_fold_once_is_exact_only_where_the_tree_says_so(tmp_path, monkeypatch):
    import re
    assert syntax.fold_eligible(r"(?:secret|api key|token)", "python", "i")
    assert syntax.fold_eligible(r"bearer\s+[A-Za-z0-9._-]{16,}", "python", "i")
    assert not syntax.fold_eligible(r"\b[A-Z_]{3,}=", "python", "i"), "an upper-case-only class"
    assert not syntax.fold_eligible(r"(a)\1", "python", "i") and not syntax.fold_eligible(r"σ+", "python", "i")
    assert not syntax.fold_eligible(r"secret", "js", "i") and not syntax.fold_eligible(r"secret", "python", "")
    for s in ("ſecret", "SECRET", "TokeK token", "İ token", "x" * 5):
        assert [m.span() for m in re.finditer("secret|token", syntax.fold(s))] == [m.span() for m in re.finditer("secret|token", s, re.I)], s
    assert syntax.keyword_alternation(syntax.parse(r"(?:secret|api key)", "python", "i")) == ["secret", "api key"]
    assert syntax.keyword_alternation(syntax.parse(r"\bsecret\b|key", "python", "i")) is None
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    eng = harness.Engines({"timeout_s": 5})
    st = M.settings_of(FAST)
    op = {"op": "table", "mode": "all", "patterns": [{"pattern": r"(?:secret|token)\w*", "flags": "i", "literals": ["secret", "token"],
                                                      "ci": True, "fold": True},
                                                     {"pattern": r"AKIA[0-9A-Z]{16}", "flags": "", "literals": ["AKIA"], "ci": False}]}
    corp = ["Secret_x token", "ſecret", "AKIA" + "A" * 16, "nothing here", "TOKEN K"]
    for v in ("prefilter", "fold"):
        got = M.same_matches(eng, "python", "", "", "", "all", corp, st, op_before={**op, "variant": "plain"}, op_after={**op, "variant": v})
        assert got["held"] is True, v


def test_extractors_read_tables_word_loops_counts_and_lazy_rust(tmp_path):
    from codecop.kinds.regex import shapes
    _write(tmp_path, {"app/d.py": '''import re
_PATTERNS = [
    ("order", re.compile(r"ord-[A-Za-z0-9]{20,}")),
    ("sku", re.compile(r"SKU[0-9A-Z]{16}")),
]
NUMS = re.compile(r"\\d{3,}")

def scan(text):
    return [n for n, p in _PATTERNS if p.search(text)]

def scan2(text):
    for name, pat in _PATTERNS:
        if pat.search(text):
            return name

def rename(rendered):
    for source, target in (("Id", "ID"), ("Api", "API"), ("Url", "URL")):
        rendered = re.sub(rf"\\b{source}\\b", target, rendered)
    return rendered

def many(clean):
    if len(NUMS.findall(clean)) > 3:
        return 1
    if NUMS.findall(clean):
        return 2
''', "svc/rules.go": '''package svc
import "regexp"
type rule struct { id string; re *regexp.Regexp }
var rules = []rule{
\t{"a", regexp.MustCompile(`ord-[a-z]{8}`)},
\t{"b", regexp.MustCompile(`SKU[A-Z]{4}`)},
}
func Scan(text string) []string { out := []string{}; for _, r := range rules { if r.re.MatchString(text) { out = append(out, r.id) } }; return out }
''', "srv/count.ts": '''export const many = (s: string) => (s.match(/\\d{3,}/g) || []).length > 3;
''', "w/src/once.rs": '''use regex::Regex;
use std::sync::OnceLock;
fn re() -> &'static Regex { static RE: OnceLock<Regex> = OnceLock::new(); RE.get_or_init(|| Regex::new(r"a+b").unwrap()) }
fn each(x: &str) -> bool { Regex::new(r"c+d").unwrap().is_match(x) }
'''})
    got = shapes.sites(tmp_path, {"python": ["app/d.py"], "go": ["svc/rules.go"]})
    tables = [s for s in got if s["shape"] == "table"]
    assert sorted((s["file"], s["line"], s["api"]) for s in tables) == [("app/d.py", 9, "search"), ("app/d.py", 12, "search"),
                                                                        ("svc/rules.go", 8, "MatchString")]
    assert [m[0] for m in tables[0]["members"]] == [r"ord-[A-Za-z0-9]{20,}", r"SKU[0-9A-Z]{16}"]
    words = [s for s in got if s["shape"] == "words"][0]
    assert words["members"] == [["Id", "ID"], ["Api", "API"], ["Url", "URL"]] and (words["pre"], words["post"]) == (r"\b", r"\b")
    py = {s["line"]: s for s in extract.python_sites(tmp_path, ["app/d.py"])}
    assert py[22]["take"] == 4 and py[24]["take"] == 1
    ts = extract.ts_sites(tmp_path, ["srv/count.ts"])
    assert [s["take"] for s in ts if s["api"] == "match"] == [4]
    rs = {s["pattern"]: s["compiled"] for s in extract.rust_sites(tmp_path, ["w/src/once.rs"])}
    assert rs == {"a+b": "once", "c+d": "function"}, "a Regex::new in get_or_init compiles once"


SHAPES_APP = '''import re
from flask import Flask, request
app = Flask(__name__)

IMG = re.compile(r"!\\[([^\\]]*)\\]\\([^)]*\\)")
COUNT_RE = re.compile(r"\\d{3,}")
GOAL = re.compile(r"(?:invoice|receipt|purchase order|delivery note|credit memo|packing slip|bill of lading|statement)", re.I)


@app.route("/strip")
def strip():
    return IMG.sub("", request.get_data(as_text=True))


@app.route("/names")
def names():
    rendered = request.get_data(as_text=True)
    for source, target in (("Id", "ID"), ("Api", "API"), ("Url", "URL"), ("Http", "HTTP"), ("Json", "JSON"), ("Sql", "SQL"),
                           ("Csv", "CSV"), ("Xml", "XML"), ("Html", "HTML"), ("Yaml", "YAML"), ("Javascript", "JavaScript")):
        rendered = re.sub(rf"\\b{source}\\b", target, rendered)
    return rendered


@app.route("/digits")
def digits():
    clean = request.get_data(as_text=True)
    return "many" if len(COUNT_RE.findall(clean)) > 3 else "ok"


@app.route("/goal")
def goal():
    return str(bool(GOAL.search(request.get_data(as_text=True))))
'''
SHAPES_FAST = {**FAST, "max_input_bytes": 32768, "budget_ms": 400, "table_sizes": [4096, 65536], "min_gain_ms": 0.2,
               "class_strings": 4000}


def _shapes_repo(tmp_path, **more):
    (tmp_path / "app").mkdir(parents=True)
    (tmp_path / "app" / "views.py").write_text(SHAPES_APP)
    cfg = {**SHAPES_FAST, **more}
    (tmp_path / "codecop.toml").write_text("[kinds.regex]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in cfg.items()) + "\n")
    return tmp_path


def test_scan_fixes_the_restart_with_a_helper_and_the_call_shapes(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    root, out = _shapes_repo(tmp_path / "r"), tmp_path / "out"
    got = _scan(root, out, "--no-agent")
    assert got.exit_code == 0, got.output
    found = {f["site"]["symbol"]: f for f in json.loads((out / "findings.json").read_text())["findings"]}
    strip = found["strip"]
    assert strip["outcome"]["state"] == "fixed" and strip["fix"]["change"] == "restart_skip", strip["outcome"]
    assert strip["regex"]["fix_kind"] == "helper function" and "def finditer_skip(text):" in strip["fix"]["after"]
    assert "sub_skip(repl, text)" in strip["fix"]["after"] and strip["regex"]["order_after"] in ("linear", "flat")
    assert strip["proof"]["sameness"]["held"] is True and strip["regex"]["helper"]["families"] >= 3
    names = {m["name"] for m in strip["proof"]["measures"]}
    assert {"time_at_size", "ordinary_ms"} <= names
    words = found["names"]
    assert words["outcome"]["state"] == "fixed" and words["fix"]["change"] == "one_alternation" and "_WORDS_RE" in words["fix"]["after"]
    assert words["proof"]["measures"][0]["name"] == "words_ms" and words["proof"]["measures"][0]["ratio"] < 0.5
    digits = found["digits"]
    assert digits["outcome"]["state"] == "fixed" and digits["fix"]["change"] == "bounded_count" and "islice" in digits["fix"]["after"]
    goal = found["goal"]
    assert goal["outcome"]["state"] == "fixed" and goal["fix"]["change"] == "fold_once", goal["outcome"]
    assert "blocked" not in json.dumps([kinds.STATE_WORDS[f["outcome"]["state"]] for f in found.values()]).lower()
    # turned off by its setting, the restart skip is not offered: the site waits for the agent
    out2 = tmp_path / "out2"
    root2 = _shapes_repo(tmp_path / "r2", restart_skip=False)
    assert _scan(root2, out2, "--no-agent").exit_code == 0
    s2 = {f["site"]["symbol"]: f for f in json.loads((out2 / "findings.json").read_text())["findings"]}["strip"]
    assert s2["outcome"]["state"] != "fixed"


class CodeAgent:
    """A fake agent that answers with a small function (verified by the harness, never trusted)."""
    name = "fake"

    def __init__(self, code):
        self.code, self.prompts = code, []

    def billing_mode(self):
        return "api_key"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=None):
        self.prompts.append(prompt)
        import re as _re
        ids = _re.findall(r"- id (\S+):", prompt)
        return AgentResult(output={"answers": [{"id": i, "candidates": [{"kind": "code", "code": self.code, "why": "skips failed runs"}],
                                                "bounded": False} for i in ids]}, cost_usd=0.2, duration_s=1.0)


AGENT_CODE = '''def fixed(text):
    out, pos = [], 0
    while True:
        i = text.find("![", pos)
        if i < 0:
            return out
        m = PAT.match(text, i)
        if m:
            out.append(m)
            pos = m.end()
            continue
        j = text.find("]", i + 2)
        if j < 0:
            return out
        k = text.find(")", j)
        if text.startswith("(", j + 1) and k < 0:
            return out
        pos = i + 1
'''


def test_the_agent_may_answer_with_a_function_and_it_is_measured_like_any_fix(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    root, out = _shapes_repo(tmp_path / "r", restart_skip=False), tmp_path / "out"
    agent = CodeAgent(AGENT_CODE)
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: agent)
    got = _scan(root, out, "--budget", "5")
    assert got.exit_code == 0, got.output
    assert len(agent.prompts) == 1 and "def fixed(text):" in agent.prompts[0] and "Tried by rule:" in agent.prompts[0]
    strip = {f["site"]["symbol"]: f for f in json.loads((out / "findings.json").read_text())["findings"]}["strip"]
    assert strip["outcome"]["state"] == "fixed" and strip["fix"]["change"] == "agent_code", strip["outcome"]
    assert strip["regex"]["fix_kind"] == "helper function" and strip["proof"]["sameness"]["held"] is True
    # a function that drops matches is never a fix
    out2 = tmp_path / "out2"
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: CodeAgent("def fixed(text):\n    return []\n"))
    assert _scan(root, out2, "--budget", "5").exit_code == 0
    s2 = {f["site"]["symbol"]: f for f in json.loads((out2 / "findings.json").read_text())["findings"]}["strip"]
    assert s2["outcome"]["state"] == "blocked" and s2["outcome"]["reason"] == "regex.rewrite_matches_differently"


def test_go_tables_get_the_literal_prefilter_on_their_own_engine(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    eng = harness.Engines({"timeout_s": 30})
    if not eng.available("go")[0]:
        pytest.skip("go is not installed")
    st = M.settings_of(FAST)
    pats = [{"pattern": p, "flags": "", "literals": lits, "ci": ci} for p, lits, ci in
            ((r"sk-[a-z]{8,}", ["sk-"], False), (r"(?i)bearer\s+\w{16,}", ["bearer"], True), (r"\d{4}-\d{4}", None, False))]
    op = {"op": "table", "mode": "all", "patterns": pats}
    corp = ["sk-abcdefghij", "BEARER abcdefghijklmnopq", "ſ bearer", "1234-5678", "", "nothing"]
    got = M.same_matches(eng, "go", "", "", "", "all", corp, st, op_before={**op, "variant": "plain"}, op_after={**op, "variant": "prefilter"})
    assert got["held"] is True and got["compared"] == len(corp)
    t = M.time_inputs(eng, "go", "", "", "all", ["x" * 4096], st, op={**op, "variant": "prefilter"})
    assert t["points"] and t["points"][0][0] == 4096
