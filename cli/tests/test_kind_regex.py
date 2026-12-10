"""The regex kind (kinds/regex): the parser and static check, the rule-made rewrites, each language's extractor, the
harness on a real catastrophic pattern on CPython (with its hard timeout), and the kind end to end: `codecop scan --only
regex` finds, sets aside, measures, fixes with the same matches, stops at a bound, asks the agent through the one run
budget for what rules cannot rewrite, and `codecop mcp` answers. Only CPython is required; other engines are optional."""

import json
import random

import pytest
from typer.testing import CliRunner

from codecop import cli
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


# ---- restart skip, required literals, word loops, counts, fold once, the stronger corpus --------------------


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
    with (root / "codecop.toml").open("a") as fh:       # what the kind measures; the review has its own tests (--only regex: no hunt)
        fh.write("\n[review]\nenabled = false\n")
    got = _scan(root, out, "--budget", "5")
    assert got.exit_code == 0, got.output
    assert len(agent.prompts) == 1 and "def fixed(text):" in agent.prompts[0] and "Tried by rule:" in agent.prompts[0]
    strip = {f["site"]["symbol"]: f for f in json.loads((out / "findings.json").read_text())["findings"]}["strip"]
    # measured and verified; the text's length is nobody's statement here, so it waits on that question
    assert strip["outcome"]["reason"] == "needs_production_fact" and strip["outcome"]["evidence"]["verified"] is True, strip["outcome"]
    assert strip["fix"]["change"] == "agent_code"
    assert strip["regex"]["fix_kind"] == "helper function" and strip["proof"]["sameness"]["held"] is True
    # a function that drops matches is never a fix
    out2 = tmp_path / "out2"
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: CodeAgent("def fixed(text):\n    return []\n"))
    assert _scan(root, out2, "--budget", "5").exit_code == 0
    s2 = {f["site"]["symbol"]: f for f in json.loads((out2 / "findings.json").read_text())["findings"]}["strip"]
    assert s2["outcome"]["state"] == "blocked" and s2["outcome"]["reason"] == "regex.rewrite_matches_differently"




def test_input_source_decides_whether_a_verified_fix_is_a_win():
    """The verdict rule of the input gate (inputs.py): only request or file text is sized as large; settings, short
    fields and error text are judged at their own small size; anything else waits on a question."""
    from codecop.kinds.regex import inputs
    http = [{"kind": "http", "name": "POST /q", "hops": 1}]
    rows = [({"arg": "query.trim()", "origins": http}, "external_text"),
            ({"arg": "process.env.BASE_URL?.trim()", "origins": http}, "setting"),
            ({"arg": "companyName .normalize('NFKD')", "origins": http}, "short_field"),
            ({"arg": "raw", "symbol": "sanitizeDbError", "origins": http}, "error_text"),
            ({"arg": "value", "origins": []}, "unknown"),
            ({"arg": "body", "origins": []}, "external_text"),
            ({"arg": "text", "origins": []}, "unknown")]
    for c, want in rows:
        assert inputs.classify(c)["class"] == want, c
    quad = {"points": [[1024, 1.0], [65536, 4096.0]]}
    assert inputs.saved_at(quad, None, 256) < 0.5 < inputs.saved_at(quad, None, 100_000)
