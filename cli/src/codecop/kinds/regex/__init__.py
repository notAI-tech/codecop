"""The regex kind: slow regular expressions on a server path, proven on their own engine.

A regex is a finding only when (1) it is verified slow on the engine that runs it (CPython re, Node/V8, Java, Go regexp,
Rust regex or fancy-regex), (2) it runs on a server, request or job path (tests, scripts, build tooling and browser-only
code are set aside), and (3) its input is not shown to be bounded (a cut before the call ends it as "nothing to gain"
with the worst case at that bound). Go and Rust's default engines are linear: there the costs are a compile on every
call, a Unicode word boundary on ASCII text, and a count of every match where the caller needs the first few. Swapping to
a linear engine is never offered as a fix.

Flow (docs/kinds.md): discover (extract.py) -> rules (syntax.py: the static check, compile per call, Unicode boundary,
bounded count) -> questions/ask (the agent, for what rules cannot rewrite or bound) -> verify (harness.py, measure.py: the
growth curve on the engine, the same-matches check on a generated corpus, compile cost).
"""

from __future__ import annotations

import json
import random
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ... import precision
from .. import Kind, clientcode, finding, measure as kmeasure, negligible_ms, outcome, proof, register, sameness
from . import extract, harness, inputs, measure as M, shapes, syntax

PROMPT_VERSION = "regex-2"
OLD_PROMPTS = ("regex-1",)      # answers to an earlier prompt still count (a re-run never pays again for them)
SET_ASIDE_ROLES = {"test", "script", "tooling", "migration"}
# test files the shared path check does not name (JS/TS test and spec files, end-to-end suites, Go tests)
TEST_FILE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$|_test\.go$|(?:^|/)(?:__tests__|e2e|playwright|cypress)/")
BACKTRACKING = {"python", "python-regex", "node", "java", "rust-fancy"}
FIX_WORDS = {"possessive_quantifier": "the repeat gives nothing back", "lookbehind_guard": "no match starts inside a run",
             "disjoint_branch": "the branches start differently", "ascii_word_boundary": "ASCII word boundary",
             "bounded_count": "stop at the first N matches", "hoist_compile": "compile once", "agent_rewrite": "the agent's rewrite",
             "restart_skip": "a scan helper skips the starts that must fail", "agent_code": "the agent's helper function",
             "required_literal_prefilter": "a pattern runs only when its required literal is in the text",
             "fold_once": "the text folded once instead of a case-insensitive flag", "one_alternation": "one alternation of all the words"}
HELPER_FIXES = {"restart_skip", "agent_code"}       # the fix is a small function, not a pattern
PY_ENGINES = {"python", "python-regex"}
CANDIDATE = {"type": "object", "properties": {"kind": {"type": "string", "enum": ["pattern", "code", "bound"]},
                                              "pattern": {"type": ["string", "null"]}, "code": {"type": ["string", "null"]},
                                              "why": {"type": ["string", "null"]}}, "required": ["kind"]}
ANSWER_SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "candidates": {"type": "array", "items": CANDIDATE}, "rewrite": {"type": ["string", "null"]},
    "bounded": {"type": ["boolean", "null"]}, "bound_chars": {"type": ["integer", "null"]}, "evidence": {"type": ["string", "null"]},
    "note": {"type": ["string", "null"]}}, "required": ["id"]}}}, "required": ["answers"]}
MODE_WORDS = {"all": "every match (finditer, findall, sub)", "search": "the first match", "bool": "whether there is a match",
              "match": "a match at the start", "full": "a whole-string match", "count": "the number of matches"}


def _short(s: str | None, n: int = 60) -> str:
    s = "" if s is None else s
    s = s.replace("\n", "\\n").replace("\t", "\\t")
    return s if len(s) <= n else s[: n - 1] + "…"


def _python_floor(root: Path) -> tuple:
    """The lowest Python the repository says it supports (pyproject requires-python), for rewrites that need 3.11."""
    for name in ("pyproject.toml", "setup.cfg"):
        p = root / name
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        m = re.search(r"(?:requires-python|python_requires)\s*=\s*[\"']?\s*(?:>=|~=|==|\^)\s*(\d+)\.(\d+)", text)
        if m:
            return int(m.group(1)), int(m.group(2))
    return (3, 11)


@register
class Regex(Kind):
    name = "regex"
    label = "Regexes"
    one = "regex"
    prefix = "R"
    items_per_call = 4
    cost_per_item_usd = (0.04, 0.12)
    reasons = {
        "regex.input_bounded": ("nothing_to_gain", "bounded: input cut before the call"),
        "regex.linear_on_engine": ("nothing_to_gain", "no growth faster than linear on its own engine"),
        "regex.engine_not_available": ("not_judged", "its engine is not available on this machine"),
        "regex.pattern_not_read": ("not_judged", "the pattern could not be read"),
        "regex.rewrite_matches_differently": ("blocked", "the rewrite matches differently"),
        "regex.costs_on_ordinary_text": ("blocked", "the fix is faster on the slow input but slower on ordinary text"),
        "regex.no_required_literal": ("nothing_to_gain", "no pattern of the table has a literal to look for first"),
        "regex.table_no_gain": ("nothing_to_gain", "no measured gain on ordinary text"),
    }
    measures = {"time_at_size": ("time at the stated size", "ms"), "growth_slope": ("growth (log-log slope)", ""),
                "time_per_call": ("time per call", "ms"), "table_ms": ("all patterns of the crate on one text", "ms"),
                "ascii_table_ms": ("same, pure ASCII text", "ms"), "compile_ms": ("compile once", "ms"),
                "table_text_ms": ("the whole table on ordinary text", "ms"), "other_inputs_ms": ("time on the other inputs", "ms"),
                "ordinary_ms": ("time on ordinary text", "ms"), "words_ms": ("the word loop on ordinary text", "ms")}

    def __init__(self):
        self._memo: dict = {}
        self._lock = threading.Lock()

    # --- discover --------------------------------------------------------------------------------------------------------
    def discover(self, ctx):
        sites = extract.sites(ctx.root, ctx.by_lang, log=ctx.say)
        try:
            sites += shapes.sites(ctx.root, ctx.by_lang)
        except Exception as e:      # noqa: BLE001 -- the call shapes must not lose the sites
            ctx.say(f"regex: call shapes not read ({type(e).__name__}: {e})")
        if (ctx.settings or {}).get("config_tables", True):
            try:
                sites += extract.config_tables(ctx.root, ctx.by_lang)
            except OSError:
                pass
        return sites

    # --- rules -----------------------------------------------------------------------------------------------------------
    def set_aside(self, s: dict, root=None) -> str:
        """Why a site is not a candidate ('' when it is one): off the server path, or nothing to read. `root`: the
        repository, for the client-code rules (clientcode.py: built output, static files, ignore files, client apps)."""
        from ...discover.base import is_test_path
        from ..calls.extract import SERVER_FILE
        f = s.get("file") or ""
        if s.get("is_test") or is_test_path(f) or TEST_FILE.search(f):
            return "not on a server path (test)"       # a test file, whatever role the trace gave one of its calls
        if s.get("role") in SET_ASIDE_ROLES:
            return f"not on a server path ({s.get('role')})"
        if s.get("flows") == "vendored":
            return "vendored or minified bundle"
        client = clientcode.reason(root, f)
        if client:
            return client
        if clientcode.FRONT_END_TREE.search(f) and not SERVER_FILE.search(f):
            return "browser only"       # a front-end tree: an entry point traced into it is a guess across the network
        if inputs.own_content(root, f, s.get("pattern") or ""):
            return "the repository's own content (a content pipeline), not outside text"
        if s.get("flows") == "browser" and not any((o or {}).get("kind") in ("http", "job", "workflow", "activity", "consumer")
                                                    for o in s.get("origins") or []):
            return "browser only"
        return ""

    def rules(self, ctx, sites):
        out, groups = [], {}
        for s in sites:
            if self.set_aside(s, ctx.root):
                continue
            pat, engine = s.get("pattern"), s.get("engine") or ""
            flavor = harness.ENGINES.get(engine, {}).get("flavor", "python")
            base = {"id": s["id"], "engine": engine, "pattern": pat, "flags": s.get("flags") or "", "api": s.get("api"),
                    "mode": s.get("mode") or "search", "bound": s.get("bound"), "compiled": s.get("compiled"), "ask": False,
                    "language": s.get("language"), "use": s.get("use") or "", "name": s.get("name") or "", "def_line": s.get("def_line"),
                    "def_file": s.get("def_file") or s.get("file"),
                    "arg": s.get("arg") or "", "flows": s.get("flows") or "", "symbol": s.get("symbol") or ""}
            if s.get("mode") is None:
                continue
            if s.get("shape") == "table" and engine in ("python", "python-regex", "go"):
                out.append({**base, "check": "table", "members": s.get("members"), "table": s.get("name"), "arg": s.get("arg")})
                continue
            if s.get("shape") == "words" and engine in PY_ENGINES:
                words = s.get("members") or []
                if len(words) >= 2 and all(re.fullmatch(r"[\w \-']+", w or "") for w, _ in words) \
                        and len({(w.lower() if "i" in (s.get("flags") or "") else w) for w, _ in words}) == len(words):
                    out.append({**base, "check": "word_loop", "words": words, "pre": s.get("pre") or "", "post": s.get("post") or "",
                                "word_kind": s.get("word_kind") or "sub", "arg": s.get("arg") or "text"})
                continue
            if pat is None:
                if s.get("compiled") in ("function", "loop") and engine in ("go", "java"):
                    out.append({**base, "check": "compile_per_call", "why": "pattern built at run time"})
                continue
            try:
                parsed = syntax.parse(pat, flavor, s.get("flags") or "")
            except (syntax.Unsupported, ValueError, IndexError, OverflowError, TypeError, RecursionError):
                if engine in BACKTRACKING:
                    out.append({**base, "check": "unreadable"})
                continue
            issues = []
            try:
                if engine in BACKTRACKING:
                    issues = [i for i in syntax.analyse(parsed, s.get("api") or "search") if i.code != "unicode_boundary"]
                    issues += syntax.lookahead_issues(parsed, s.get("api") or "search")
                rust_boundary = engine == "rust" and any(i.code == "unicode_boundary" for i in syntax.analyse(parsed, "search"))
            except Exception:       # noqa: BLE001 -- the static check is a gate: a pattern it cannot read is not a candidate
                continue
            if issues:
                out.append({**base, "check": "backtracking", "issues": [i.code for i in issues], "growth": issues[0].growth,
                            "note": issues[0].note})
                continue
            if s.get("take") and (engine.startswith("rust") and s.get("api") == "count" or engine in PY_ENGINES and s.get("api") == "findall"
                                  or engine == "node" and s.get("api") == "match"):
                out.append({**base, "check": "bounded_count", "take": s["take"]})
                continue
            if s.get("compiled") in ("function", "loop") and engine in ("go", "java", "node", "rust") and s.get("language") != "python":
                out.append({**base, "check": "compile_per_call"})
                continue
            if engine == "python" and "i" in (s.get("flags") or "") and s.get("mode") in ("search", "bool", "all") \
                    and syntax.keyword_alternation(parsed) and syntax.fold_eligible(pat, "python", s.get("flags") or ""):
                out.append({**base, "check": "fold_keywords", "keywords": syntax.keyword_alternation(parsed)})
                continue
            if rust_boundary:
                # one group per crate: a worker runs its detectors' patterns on the same text
                groups.setdefault(self._crate(ctx.root, s.get("def_file") or s["file"]), []).append(s)
        for key, members in groups.items():
            pats = {}
            for m in members:
                pats.setdefault((m["pattern"], m.get("flags") or ""), m)
            first = min(members, key=lambda m: (m.get("role") not in ("app", "job"), m["file"], m.get("def_line") or m["line"]))
            out.append({"id": first["id"], "engine": "rust", "check": "unicode_boundary", "ask": False, "def_file": key,
                        "patterns": [[p, f] for (p, f) in pats], "members": len(pats), "sites": len(members),
                        "pattern": first["pattern"], "flags": first.get("flags") or "", "mode": "count", "api": first.get("api"),
                        "language": "rust", "file": first["file"], "line": first["line"]})
        return out

    @staticmethod
    def _crate(root: Path, rel: str) -> str:
        """The directory of the nearest Cargo.toml above a file (the crate), else the file's directory."""
        p = Path(rel).parent
        while True:
            if (Path(root) / p / "Cargo.toml").exists():
                return str(p)
            if p == p.parent or str(p) in ("", "."):
                return str(Path(rel).parent)
            p = p.parent

    # --- the agent -------------------------------------------------------------------------------------------------------
    def _key(self, ctx, c, version: str = PROMPT_VERSION):
        return ctx.answer_key(f"{c['engine']}|{c.get('pattern')}|{c.get('flags')}|{c.get('api')}|{c.get('file')}:{c.get('symbol')}",
                              runtime=c["engine"], prompt_version=version)

    def _answers(self, ctx, c) -> list[dict]:
        """The agent's answers for a site: to this prompt, then to the earlier ones (kept: never paid for twice)."""
        out = []
        for v in (PROMPT_VERSION,) + OLD_PROMPTS:
            a = ctx.answer(self._key(ctx, c, v))
            if a is not None:
                out.append(a)
        return out

    def _wants_agent(self, ctx, c) -> bool:
        if c.get("check") != "backtracking":
            return False
        if ctx.answer(self._key(ctx, c)) is not None:
            return False
        j = self.judge(ctx, c, with_agent=False)
        if not (j.get("slow") and j["outcome"]["state"] != "fixed" and j["outcome"]["reason"] != "regex.input_bounded"):
            return False
        if self._answers(ctx, c):
            # answered under an earlier prompt: ask again only when that answer did not end it
            jj = self.judge(ctx, c, with_agent=True)
            return jj["outcome"]["state"] != "fixed" and jj["outcome"]["reason"] != "regex.input_bounded"
        return True

    def questions(self, ctx, cands):
        out = []
        for c in cands:
            if not self._wants_agent(ctx, c):
                continue
            j = self.judge(ctx, c, with_agent=False)
            on_path = any((o or {}).get("kind") == "http" for o in c.get("origins") or [])
            out.append(ctx.item(c["id"], label=_short(c.get("pattern"), 50), file=c.get("file", ""), line=c.get("line", 0), path=on_path,
                                score=float(j.get("before_ms") or 0), why="verified slow; rules found no same-matching rewrite or bound"))
        return out

    def ask(self, ctx, cands, runner):
        todo = [c for c in cands if self._wants_agent(ctx, c)]
        per = max(1, int(self.items_per_call))
        for i in range(0, len(todo), per):
            batch = todo[i:i + per]
            lines, code_ok = [], False
            for c in batch:
                j = self.judge(ctx, c, with_agent=False)
                fam = j.get("family") or {}
                eng = harness.ENGINES.get(c["engine"], {}).get("label", c["engine"])
                code = c["engine"] in PY_ENGINES
                code_ok = code_ok or code
                tried = "; ".join(f"{FIX_WORDS.get(t[0], t[0])} `{_short(t[1], 70)}` "
                                  + (f"differed on {json.dumps(_short(t[2], 40))}" if t[2] is not None else "gave no gain")
                                  for t in (j.get("tried") or [])[:4]) or "none"
                lines.append(f"- id {c['id']}: {c.get('file')}:{c.get('line')} in {c.get('symbol') or '(module level)'}; engine {eng} "
                             f"{self._env(ctx)[1].version(c['engine'])}; call `{_short(c.get('use'), 120)}` (it uses "
                             f"{MODE_WORDS.get(c.get('mode'), c.get('mode'))}); pattern (flags '{c.get('flags')}'): {json.dumps(c.get('pattern'))}; "
                             f"measured {j.get('before_ms', 0):.1f} ms on {j.get('at_len')} characters of {json.dumps(_short(fam.get('prefix'), 20))} + "
                             f"{json.dumps(_short(fam.get('pump'), 20))}*n + {json.dumps(_short(fam.get('suffix'), 10))}, growth {j.get('order')}. "
                             f"Why: {j.get('note') or j.get('issue')}. Tried by rule: {tried}."
                             + ("" if code else " (No `code` candidates for this engine.)"))
            prompt = ("You review slow regular expressions found by CodeCop. Each item below was MEASURED slow on its own engine, and the "
                      "mechanical rewrites either changed the matches or did not remove the growth. Give up to 3 candidate fixes per item, "
                      "best first; every candidate is run against the original on tens of thousands of generated strings and on the slow "
                      "inputs, so do not hold back a candidate because you cannot prove it; say in `why`, in one sentence, why it is the "
                      "same.\nA candidate is ONE of:\n"
                      "- kind \"pattern\": a pattern for the SAME engine and flags that matches exactly the same strings with the same "
                      "groups. Do not switch engines.\n"
                      + ("- kind \"code\" (Python engines only): the source of a function `def fixed(text):` that runs in linear time. For a "
                         "call that uses every match it returns an iterable of match objects whose span() and group(1..N) equal those of "
                         "PAT.finditer(text) (N = the original's group count); for the first match, that match object or None. It may use "
                         "the ORIGINAL compiled pattern as `PAT` (for example PAT.match(text, pos)), `re`, plain str methods and patterns it "
                         "compiles itself; nothing else can be imported. Use it when no pattern can remove the cost (for example the search "
                         "restarting at many start positions).\n" if code_ok else "")
                      + "Also answer `bounded`: true only if the input string's length is cut or validated before this call on every path, "
                      "with `bound_chars` (the maximum length) and `evidence` as `path:line` of the cut; false if a caller can pass "
                      "unbounded text; null if you cannot tell. For the bound only, read the code and say nothing you have not read.\n"
                      + "\n".join(lines))
            result = runner.run(prompt, ANSWER_SCHEMA, ctx.root)
            answers = (getattr(result, "output", None) or {}).get("answers") or []
            by = {str(a.get("id")): a for a in answers if isinstance(a, dict)}
            for c in batch:
                a = by.get(c["id"])
                if a is not None:
                    got = [x for x in (a.get("candidates") or []) if isinstance(x, dict)][:3]
                    if isinstance(a.get("rewrite"), str):
                        got.append({"kind": "pattern", "pattern": a["rewrite"]})
                    ctx.remember(self._key(ctx, c), {"candidates": got, **{k: a.get(k) for k in ("bounded", "bound_chars", "evidence", "note")}})
                with self._lock:
                    self._memo.pop(("judge", str(ctx.out_dir), c["id"], True), None)

    # --- verify ----------------------------------------------------------------------------------------------------------
    def _env(self, ctx):
        with self._lock:
            env = self._memo.get(("env", str(ctx.out_dir)))
            if env is None:
                st = M.settings_of(ctx.settings)
                eng = harness.Engines({"python": st["python"], "timeout_s": st["timeout_s"], "memory_mb": st["memory_mb"]})
                cache = M.Cache(Path(ctx.out_dir) / "kinds" / "regex-measure.json")
                env = self._memo[("env", str(ctx.out_dir))] = (st, eng, cache)
        return env

    def judge(self, ctx, c, *, with_agent: bool = True) -> dict:
        """Measure one candidate (memoised per run): the outcome, the proof, the fix."""
        mk = ("judge", str(ctx.out_dir), c["id"], with_agent)
        with self._lock:
            if mk in self._memo:
                return self._memo[mk]
        st, eng, cache = self._env(ctx)
        try:
            ok, why = eng.available(c["engine"])
            if not ok:
                j = {"outcome": outcome(self.name, "not_judged", "regex.engine_not_available", evidence={"engine": c["engine"]},
                                        next_step=f"install {harness.ENGINES.get(c['engine'], {}).get('label', c['engine'])}"), "why": why}
            elif c["check"] == "unreadable":
                j = {"outcome": outcome(self.name, "not_judged", "regex.pattern_not_read")}
            elif c["check"] == "backtracking":
                j = self._backtracking(ctx, c, st, eng, cache, with_agent)
            elif c["check"] == "bounded_count":
                j = self._bounded_count(ctx, c, st, eng, cache)
            elif c["check"] == "compile_per_call":
                j = self._compile(ctx, c, st, eng, cache)
            elif c["check"] == "unicode_boundary":
                j = self._unicode(ctx, c, st, eng, cache)
            elif c["check"] == "table":
                j = self._table(ctx, c, st, eng, cache)
            elif c["check"] == "word_loop":
                j = self._words(ctx, c, st, eng, cache)
            elif c["check"] == "fold_keywords":
                j = self._fold_keywords(ctx, c, st, eng, cache)
            else:
                j = {"outcome": outcome(self.name, "not_judged", "sandbox_could_not_run")}
        except Exception as e:      # noqa: BLE001 -- one pattern must not lose the others
            ctx.say(f"regex {c.get('file')}:{c.get('line')}: could not be judged ({type(e).__name__}: {str(e)[:80]})")
            j = {"outcome": outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": type(e).__name__})}
        cache.save()
        with self._lock:
            self._memo[mk] = j
        return j

    def _runtime(self, eng, engine, st):
        return {"engine": harness.ENGINES.get(engine, {}).get("label", engine), "version": eng.version(engine),
                "settings": {"budget per run": f"{st['budget_ms']:g} ms", "timeout": f"{st['timeout_s']:g} s"}}

    @staticmethod
    def _series(curve: dict, name: str, unit_kb: bool, keep: int = 8) -> dict:
        """At most `keep` points, spread over the curve, the last one always kept (a dense table stays narrow)."""
        pts = [[round(p[0] / 1024, 3) if unit_kb else p[0], round(p[1], 4)] for p in curve.get("points") or [] if p[1] is not None]
        if len(pts) > keep:
            idx = sorted({round(i * (len(pts) - 1) / (keep - 1)) for i in range(keep)})
            pts = [pts[i] for i in idx]
        return {"name": name, "x_unit": "KB" if unit_kb else "characters", "y_unit": "ms", "points": pts}

    def _after_series(self, after: dict, before: dict, unit_kb: bool) -> dict:
        """The after curve at the sizes the before curve shows (plus its own largest), so both share one row of sizes."""
        xs = {x for x, _ in before["points"]}
        full = self._series(after, "after", unit_kb, keep=10 ** 6)
        pts = [p for p in full["points"] if p[0] in xs]
        if len(pts) < 2:
            return self._series(after, "after", unit_kb)
        if full["points"] and full["points"][-1] not in pts:
            pts.append(full["points"][-1])
        return {**full, "points": pts}

    def _stated(self, curve: dict, st: dict):
        """The size the verdict is stated at: the largest one measured within the run budget (or the first over it)."""
        pts = [p for p in curve.get("points") or [] if p[1] is not None]
        if not pts:
            return None
        over = [p for p in pts if p[1] > st["budget_ms"]]
        return over[0] if over else pts[-1]

    def _backtracking(self, ctx, c, st, eng, cache, with_agent):
        flavor = harness.ENGINES[c["engine"]]["flavor"]
        parsed = syntax.parse(c["pattern"], flavor, c["flags"])
        issues = [i for i in syntax.analyse(parsed, c.get("api") or "search", max_families=st["families"]) if i.code != "unicode_boundary"]
        issues += syntax.lookahead_issues(parsed, c.get("api") or "search", max_families=st["families"])
        version = eng.version(c["engine"])
        mode = c["mode"]
        curves = []
        for iss in issues:
            for fam in iss.families[:st["families"]]:
                cv = {**M.grow(eng, c["engine"], c["pattern"], c["flags"], mode, fam, st, cache, version=version), "issue": iss}
                curves.append(cv)
                if cv["fit"]["order"] in M.SUPER and (cv["killed"] or cv["stopped"]):
                    break
            if any(cv["fit"]["order"] in M.SUPER and (cv["killed"] or cv["stopped"]) for cv in curves):
                break
        if not curves:
            return {"outcome": outcome(self.name, "nothing_to_gain", "regex.linear_on_engine")}

        def worst_key(cv):
            p = self._stated(cv, st)
            return ((cv.get("censored") or [0, 0])[1] if cv.get("killed") else 0, (p[1] / max(p[0], 1)) if p else 0)
        cv = max(curves, key=worst_key)
        fam, iss = cv["family"], cv["issue"]
        p = self._stated(cv, st)
        order = cv["fit"]["order"]
        before_ms = p[1] if p else 0.0
        if cv.get("killed") and cv.get("censored") and (not p or cv["censored"][0] > p[0]):
            p = [cv["censored"][0], cv["censored"][1], cv["censored"][1], cv["censored"][1], 1]
            before_ms = p[1]
        slow = order in M.SUPER and before_ms >= st["slow_ms"]
        unit_kb = (p or [0])[0] >= 4096
        base = {"family": fam, "order": order, "before_ms": before_ms, "at_len": p[0] if p else 0, "slow": slow, "issue": iss.code,
                "curve": cv, "note": iss.note}
        runtime = self._runtime(eng, c["engine"], st)
        inputs = {"family": f"{_short(fam['prefix'], 16)!r} + {_short(fam['pump'], 16)!r} × n + {_short(fam['suffix'], 8)!r}",
                  "typical": "generated from the pattern", "observed": "none"}
        scale = {"name": "input size", "unit": "KB" if unit_kb else "characters",
                 "points": [round(x[0] / 1024, 2) if unit_kb else x[0] for x in cv["points"]][-12:],
                 "at": round(p[0] / 1024, 2) if unit_kb and p else (p[0] if p else 0)}
        series = [self._series(cv, "before", unit_kb)]
        slope_m = kmeasure("growth_slope", "", cv["fit"].get("slope"), None, verdict=False)
        if not slow:
            ms = [kmeasure("time_at_size", "ms", before_ms, None, spread_before=(p[2], p[3]) if p else None, runs=p[4] if p else None), slope_m]
            reason = "regex.linear_on_engine" if order not in M.SUPER else "already_cheap_measured"
            return {**base, "outcome": outcome(self.name, "nothing_to_gain", reason, evidence={"time_ms": round(before_ms, 3), "at": p[0] if p else 0}),
                    "proof": proof(source="sandbox", measures=ms, runtime=runtime, scale=scale, series=series, inputs=inputs)}
        # the input bound: a cut seen in the code (rules) or the agent's claim with its evidence line
        bound, bound_from = c.get("bound"), "sandbox"
        answers = self._answers(ctx, c) if with_agent else []
        ans = answers[0] if answers else None
        for a in answers:
            if not bound and a.get("bounded") and isinstance(a.get("bound_chars"), int) and a["bound_chars"] > 0 \
                    and self._evidence_ok(ctx, a.get("evidence")):
                bound, bound_from = {"n": a["bound_chars"], "line": a.get("evidence"), "text": "the agent's reading"}, "claimed"
        if bound and isinstance(bound.get("n"), int):
            n = max(1, (bound["n"] - len(fam["prefix"]) - len(fam["suffix"])) // max(1, len(fam["pump"])))
            got = M.time_inputs(eng, c["engine"], c["pattern"], c["flags"], mode, [syntax.attack(fam, n)], st)
            wc = got["points"][0] if got["points"] else None
            worst = wc[1] if wc else (got.get("censored") or [0, st["timeout_s"] * 1000])[1]
            if worst <= st["bounded_ok_ms"]:
                where = bound.get("line")
                where = f"{c.get('file')}:{where}" if isinstance(where, int) else str(where or "")
                ev = {"worst_case_ms": round(worst, 3), "input_bound": bound["n"], "evidence": where[:120],
                      "cut": str(bound.get("text") or "")[:80]}
                ms = [kmeasure("time_at_size", "ms", worst, None, spread_before=(wc[2], wc[3]) if wc else None, runs=wc[4] if wc else None), slope_m]
                return {**base, "slow": False, "outcome": outcome(self.name, "nothing_to_gain", "regex.input_bounded", source=bound_from, evidence=ev),
                        "proof": proof(source="sandbox", measures=ms, runtime=runtime, scale={**scale, "at": bound["n"], "unit": "characters"},
                                       series=series, inputs=inputs), "bound": bound}
            base["bound"] = {**bound, "worst_case_ms": round(worst, 3)}
        # rewrites: the rules', then the agent's; each needs the same matches and a gain on the same inputs
        cands = []
        for i in issues:
            for r in syntax.rewrites(parsed, i, python_version=_python_floor(ctx.root) if flavor == "python" else (3, 11)):
                cands.append((r.change, r.pattern))
        codes = []
        for a in answers:
            for x in (a.get("candidates") or []) + ([{"kind": "pattern", "pattern": a["rewrite"]}] if isinstance(a.get("rewrite"), str) else []):
                if x.get("kind") == "pattern" and isinstance(x.get("pattern"), str) and x["pattern"].strip() and x["pattern"] != c["pattern"]:
                    cands.append(("agent_rewrite", x["pattern"]))
                elif x.get("kind") == "code" and isinstance(x.get("code"), str) and "def fixed" in x["code"] and c["engine"] in PY_ENGINES:
                    codes.append(("agent_code", x["code"], "fixed"))
        seen, tried, differ = set(), [], None
        rng = random.Random(st["seed"])
        corpus = None
        for change, after in cands:
            if after in seen:
                continue
            seen.add(after)
            try:
                ap = syntax.parse(after, flavor, c["flags"])
            except (syntax.Unsupported, ValueError, IndexError, OverflowError):
                ap = None
            if corpus is None:
                corpus = syntax.corpus(parsed, rng, st["corpus_size"], families=[fam] + [f for x in issues for f in x.families[:2]],
                                       extra=self._test_strings(ctx, c))
            corp = corpus if ap is None else list(dict.fromkeys(corpus + syntax.corpus(ap, random.Random(st["seed"] + 1), st["corpus_size"] // 4)))
            corp = self._with_classes(corp, [parsed] + ([ap] if ap else []), st)
            same = M.same_matches(eng, c["engine"], c["pattern"], after, c["flags"], mode, corp, st)
            if same["held"] is None:
                tried.append((change, after, same, None))
                continue
            if not same["held"]:
                differ = differ or (change, after, same)
                tried.append((change, after, same, None))
                continue
            acv = M.grow(eng, c["engine"], after, c["flags"], mode, fam, st, cache, version=version)
            ap_ = M.at(acv, p[0]) if p else None
            if ap_ is None and acv["points"]:
                # the after curve did not reach the stated size: measure that one input
                n = max(1, (p[0] - len(fam["prefix"]) - len(fam["suffix"])) // max(1, len(fam["pump"])))
                one = M.time_inputs(eng, c["engine"], after, c["flags"], mode, [syntax.attack(fam, n)], st)
                ap_ = one["points"][0] if one["points"] else None
            tried.append((change, after, same, acv))
            if ap_ is not None and M.gain_beyond_spread(p, ap_) and (acv["fit"]["order"] not in M.SUPER or ap_[1] < st["slow_ms"]):
                ms = [kmeasure("time_at_size", "ms", before_ms, ap_[1], spread_before=(p[2], p[3]), spread_after=(ap_[2], ap_[3]),
                               runs=max(p[4], ap_[4])),
                      kmeasure("growth_slope", "", cv["fit"].get("slope"), acv["fit"].get("slope"), verdict=False)]
                pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale,
                           same=sameness("same_matches", True, compared=same["compared"], differed=0,
                                         basis=f"{same['compared']:,} generated strings, {same['matching']:,} matching"),
                           series=series + [self._after_series(acv, series[0], unit_kb)], inputs=inputs)
                return {**base, "outcome": outcome(self.name, "fixed", "verified", evidence={"order_before": order, "order_after": acv["fit"]["order"]}),
                        "proof": pr, "fix": {"change": change, "before": c["pattern"], "after": after}, "after_curve": acv}
        base["tried"] = [(t[0], t[1], (t[2] or {}).get("example") if t[2] and t[2].get("held") is False else None) for t in tried]
        # no pattern does it: a small function around the call, the restart skip by rule, then the agent's code
        plan = syntax.restart_plan(parsed) if st["restart_skip"] and mode in ("all", "search", "bool") and c["engine"] in PY_ENGINES | {"node"} else None
        if plan:
            code, entry = syntax.restart_helper(plan, c["pattern"], c["flags"], c["engine"], c.get("api") or "")
            codes.insert(0, ("restart_skip", code, entry))
        code_differ = tradeoff = None
        for change, code, entry in codes:
            got = self._try_code(ctx, c, st, eng, cache, parsed, issues, fam, p, cv, base, runtime, scale, series, inputs, unit_kb,
                                 change, code, entry, plan if change == "restart_skip" else None)
            if got.get("outcome", {}).get("state") == "fixed":
                return got
            if got.get("same") is not None and got["same"]["held"] is False:
                code_differ = code_differ or got
            elif got.get("outcome", {}).get("reason") == "regex.costs_on_ordinary_text":
                tradeoff = tradeoff or got
            if got.get("same") is not None:
                if change != "restart_skip":        # the rule's helper without a gain leaves the site for the agent
                    tried.append((change, code, got["same"], got.get("after_curve")))
                base["tried"].append((change, "a scan helper" if change == "restart_skip" else "a helper function",
                                      got["same"].get("example") if got["same"]["held"] is False else None))
        if tradeoff:
            return tradeoff
        if code_differ and not differ:
            return code_differ
        ms = [kmeasure("time_at_size", "ms", before_ms, None, spread_before=(p[2], p[3]), runs=p[4]), slope_m]
        if differ:
            change, after, same = differ
            pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale, series=series, inputs=inputs,
                       same=sameness("same_matches", False, compared=same["compared"], differed=same["differed"],
                                     basis=f"differs on {json.dumps(same['example'])[:60]}"))
            return {**base, "outcome": outcome(self.name, "blocked", "regex.rewrite_matches_differently",
                                               evidence={"differed": same["differed"], "compared": same["compared"]},
                                               next_step="a rewrite that keeps every match"),
                    "proof": pr, "fix": {"change": change, "before": c["pattern"], "after": after}, "differs_on": same["example"]}
        pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale, series=series, inputs=inputs)
        if any(t[3] is not None for t in tried):
            change, after = next((t[0], t[1]) for t in tried if t[3] is not None)
            return {**base, "outcome": outcome(self.name, "blocked", "no_gain_measured"), "proof": pr,
                    "fix": {"change": change, "before": c["pattern"], "after": after}}
        if ans is not None:
            return {**base, "outcome": outcome(self.name, "blocked", "no_variant_proposed"), "proof": pr}
        return {**base, "outcome": outcome(self.name, "not_judged", "not_asked", next_step="ask_agent_about_regex"), "proof": pr}

    @staticmethod
    def _with_classes(corpus: list[str], parsed_list: list, st: dict) -> list[str]:
        """The corpus plus its strings with one character of every alphabet class put at each position."""
        if not st["class_strings"]:
            return corpus
        reps = syntax.alphabet_classes([x for x in parsed_list if x is not None])
        return corpus + syntax.class_variants(corpus, reps, st["class_strings"])

    def _try_code(self, ctx, c, st, eng, cache, parsed, issues, fam, p, cv, base, runtime, scale, series, inputs, unit_kb,
                  change, code, entry, plan) -> dict:
        """A fix written as a function (CodeCop's restart skip, or the agent's code): the same matches as the original on the
        corpus, a gain beyond the spread on the slow input, no super-linear growth left on any input family, and no cost
        beyond `typical_cost_ms` on ordinary text (else a trade-off). Returns the judgement when it decides, else
        {"same": ..., "after_curve": ...} for the record."""
        engine, mode, version = c["engine"], c["mode"], eng.version(c["engine"])
        cd = {"code": code, "entry": entry}
        rng = random.Random(st["seed"] + 5)
        fams, keys = [], set()
        for f in [fam] + [f for x in issues for f in x.families[:2]] + (syntax.restart_families(parsed, plan) if plan else []):
            k = (f["prefix"], f["pump"], f["suffix"])
            if k not in keys:
                keys.add(k)
                fams.append(f)
        corpus = syntax.corpus(parsed, rng, st["corpus_size"], families=fams, extra=self._test_strings(ctx, c))
        corpus = self._with_classes(corpus, [parsed], st)
        same = M.same_matches(eng, engine, c["pattern"], c["pattern"], c["flags"], mode, corpus, st, code_after=cd)
        fix = {"change": change, "before": c.get("use") or c["pattern"], "after": code + self._call_hint(c, change, entry)}
        before_m = kmeasure("time_at_size", "ms", p[1], None, spread_before=(p[2], p[3]), runs=p[4])
        if same["held"] is None:
            return {"same": None}
        if not same["held"]:
            pr = proof(source="sandbox", measures=[before_m], runtime=runtime, scale=scale, series=series, inputs=inputs,
                       same=sameness("same_matches", False, compared=same["compared"], differed=same["differed"],
                                     basis=f"differs on {json.dumps(same['example'])[:60]}"))
            return {**base, "same": same, "outcome": outcome(self.name, "blocked", "regex.rewrite_matches_differently",
                                                             evidence={"differed": same["differed"], "compared": same["compared"]},
                                                             next_step="a fix that keeps every match"),
                    "proof": pr, "fix": fix, "differs_on": same["example"]}
        acv = M.grow(eng, engine, c["pattern"], c["flags"], mode, fam, st, cache, version=version, code=cd)
        ap_ = M.at(acv, p[0])
        if ap_ is None:
            n = max(1, (p[0] - len(fam["prefix"]) - len(fam["suffix"])) // max(1, len(fam["pump"])))
            one = M.time_inputs(eng, engine, c["pattern"], c["flags"], mode, [syntax.attack(fam, n)], st, code=cd)
            ap_ = one["points"][0] if one["points"] else None
        if not (ap_ is not None and M.gain_beyond_spread(p, ap_) and (acv["fit"]["order"] not in M.SUPER or ap_[1] < st["slow_ms"])):
            return {"same": same, "after_curve": acv}
        # every other input family: the fix must not stay super-linear and slow on any of them
        worst_other, ob, oa = None, 0.0, 0.0
        for f in fams[1:]:
            b = M.grow(eng, engine, c["pattern"], c["flags"], mode, f, st, cache, version=version)
            a = M.grow(eng, engine, c["pattern"], c["flags"], mode, f, st, cache, version=version, code=cd)
            pb = self._stated(b, st)
            pa = M.at(a, pb[0]) if pb else None
            if a["fit"]["order"] in M.SUPER and pa is not None and pa[1] >= st["slow_ms"] or pa is None and a.get("killed"):
                return {"same": same, "after_curve": acv}
            if pb and pa:
                ob, oa = ob + pb[1], oa + pa[1]
                if worst_other is None or pb[1] > worst_other[2][1]:
                    worst_other = (f, b, pb, a)
        # ordinary text of the stated size: the fix may not cost there beyond `typical_cost_ms`
        text = syntax.typical_text([parsed], random.Random(st["seed"] + 9), max(p[0], 1024))
        tb = M.time_inputs(eng, engine, c["pattern"], c["flags"], mode, [text], st)
        ta = M.time_inputs(eng, engine, c["pattern"], c["flags"], mode, [text], st, code=cd)
        tb_, ta_ = (tb["points"] or [None])[0], (ta["points"] or [None])[0]
        ms = [kmeasure("time_at_size", "ms", p[1], ap_[1], spread_before=(p[2], p[3]), spread_after=(ap_[2], ap_[3]), runs=max(p[4], ap_[4])),
              kmeasure("growth_slope", "", cv["fit"].get("slope"), acv["fit"].get("slope"), verdict=False)]
        if fams[1:] and (ob or oa):
            ms.append(kmeasure("other_inputs_ms", "ms", ob, oa, verdict=False))
        if tb_ and ta_:
            # shown, not judged: microseconds on ordinary text, where the spread is wider than the time itself
            ms.append(kmeasure("ordinary_ms", "ms", tb_[1], ta_[1], verdict=False))
        ser = series + [self._after_series(acv, series[0], unit_kb)]
        if worst_other is not None:
            f, b, pb, a = worst_other
            nm = f.get("name") or "another input"
            # the second input on the sizes the first one shows, so the table of points stays narrow
            xs = {x for x, _ in series[0]["points"]}
            for cv2, label in ((b, "before, 2nd input"), (a, "after, 2nd input")):
                full = self._series(cv2, label, unit_kb, keep=10 ** 6)
                pts = [q for q in full["points"] if q[0] in xs]
                if len(pts) < 2:
                    pts = self._series(cv2, label, unit_kb, keep=3)["points"]
                ser.append({**full, "points": pts})
        basis = f"{same['compared']:,} generated strings, {same['matching']:,} matching"
        pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale, series=ser, inputs=inputs,
                   same=sameness("same_matches", True, compared=same["compared"], differed=0, basis=basis))
        out = {**base, "same": same, "proof": pr, "fix": fix, "after_curve": acv, "helper": {"entry": entry, "families": len(fams)}}
        if tb_ and ta_ and ta_[2] > tb_[3] and ta_[1] - tb_[1] > st["typical_cost_ms"]:
            return {**out, "outcome": outcome(self.name, "blocked", "regex.costs_on_ordinary_text",
                                              evidence={"ordinary_before_ms": round(tb_[1], 3), "ordinary_after_ms": round(ta_[1], 3)},
                                              next_step="a fix that keeps ordinary text as fast")}
        return {**out, "outcome": outcome(self.name, "fixed", "verified", evidence={"order_before": cv["fit"]["order"],
                                                                                    "order_after": acv["fit"]["order"], "families": len(fams)})}

    @staticmethod
    def _call_hint(c, change, entry) -> str:
        api = c.get("api") or ""
        if change == "agent_code":
            return "\n\n# at the call: fixed(text) gives what the pattern's call read from"
        if c.get("engine") == "node":
            return "\n\n// at the call: for (const m of matchAllSkip(text)) … in place of text.matchAll(re)"
        call = {"sub": "sub_skip(repl, text)", "subn": "sub_skip(repl, text)", "findall": "findall_skip(text)",
                "search": "search_skip(text)"}.get(api, f"{entry}(text)")
        return f"\n\n# at the call: {call} in place of the pattern's .{api}(…)"

    def _evidence_ok(self, ctx, ev) -> bool:
        """The agent's `path:line` names a line that exists and cuts or checks a length."""
        m = re.match(r"^(.+?):(\d+)$", str(ev or "").strip())
        if not m:
            return False
        try:
            lines = (Path(ctx.root) / m.group(1)).read_text(errors="replace").splitlines()
            line = lines[int(m.group(2)) - 1]
        except (OSError, IndexError, ValueError):
            return False
        return bool(re.search(r"\d|len|length|size|max|limit|truncat|slice|substr|\[:", line, re.I))

    def _test_strings(self, ctx, c) -> list[str]:
        """Short string literals from the repository's tests that name the function or the pattern's name."""
        names = {x for x in (c.get("name"), (c.get("symbol") or "").split(".")[-1]) if x and len(x) > 3}
        if not names:
            return []
        mk = ("test_strings", str(ctx.root), tuple(sorted(names)))
        with self._lock:
            if mk in self._memo:
                return self._memo[mk]
        out = self._read_test_strings(ctx, c, names)
        with self._lock:
            self._memo[mk] = out
        return out

    def _read_test_strings(self, ctx, c, names) -> list[str]:
        out = []
        with self._lock:
            tests = self._memo.get(("tests", str(ctx.root)))
            if tests is None:
                from ...discover import list_files
                from ...discover.base import is_test_path
                ext = {"python": ".py", "rust": ".rs", "go": ".go", "java": ".java", "typescript": ".ts"}.get(c.get("language") or "", "")
                tests = self._memo[("tests", str(ctx.root))] = [f for f in list_files(Path(ctx.root)) if is_test_path(f)
                                                                 and (not ext or f.endswith(ext) or ext == ".ts" and f.endswith((".js", ".tsx")))]
        for rel in tests[:400]:
            try:
                text = (Path(ctx.root) / rel).read_text(errors="replace")
            except OSError:
                continue
            if not any(n in text for n in names):
                continue
            for m in re.finditer(r"\"((?:[^\"\\\n]|\\.){1,120})\"|'((?:[^'\\\n]|\\.){1,120})'", text):
                out.append(m.group(1) or m.group(2))
                if len(out) >= 300:
                    return out
        return out

    def _bounded_count(self, ctx, c, st, eng, cache):
        flavor = harness.ENGINES[c["engine"]]["flavor"]
        parsed = syntax.parse(c["pattern"], flavor, c["flags"])
        rng = random.Random(st["seed"])
        fams = syntax.scan_families(parsed) or [{"prefix": "", "pump": syntax.generate(parsed, rng) + "\n", "suffix": ""}]
        if flavor != "rust":
            # a count or a yes/no read from the list of every match: text where the pattern matches often
            fams = [{"prefix": "", "pump": (syntax.generate(parsed, random.Random(st["seed"] + 1), max_rep=2) or "x") + " ", "suffix": ""}] + fams[:2]
        version = eng.version(c["engine"])
        take = int(c["take"])
        best = None
        for fam in fams:
            b = M.grow(eng, c["engine"], c["pattern"], c["flags"], "count", fam, st, cache, version=version)
            a = M.grow(eng, c["engine"], c["pattern"], c["flags"], "count", fam, st, cache, take=take, version=version)
            pb = self._stated(b, st)
            if pb and (best is None or pb[1] > best[2][1]):
                best = (fam, b, pb, a)
        if best is None:
            return {"outcome": outcome(self.name, "not_judged", "sandbox_could_not_run")}
        fam, b, pb, a = best
        pa = M.at(a, pb[0])
        corpus = syntax.corpus(parsed, rng, st["corpus_size"], families=fams)
        same = M.same_matches(eng, c["engine"], c["pattern"], c["pattern"], c["flags"], "count", corpus, st, take_before=None, take_after=take,
                              cmp=lambda x, y: min(int(x), take) == int(y))
        unit_kb = pb[0] >= 4096
        runtime = self._runtime(eng, c["engine"], st)
        scale = {"name": "input size", "unit": "KB" if unit_kb else "characters", "points": [round(x[0] / 1024, 2) if unit_kb else x[0] for x in b["points"]][-12:],
                 "at": round(pb[0] / 1024, 2) if unit_kb else pb[0]}
        ms = [kmeasure("time_at_size", "ms", pb[1], pa[1] if pa else None, spread_before=(pb[2], pb[3]), spread_after=(pa[2], pa[3]) if pa else None,
                       runs=pb[4]), kmeasure("growth_slope", "", b["fit"].get("slope"), a["fit"].get("slope"), verdict=False)]
        pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale,
                   same=sameness("same_matches", same["held"], compared=same["compared"], differed=same["differed"],
                                 basis=f"the comparison sees min(count, {take}): {same['compared']:,} generated strings"),
                   series=[self._series(b, "count every match", unit_kb), self._series(a, f"first {take}", unit_kb)],
                   inputs={"family": f"lines of {_short(fam['pump'], 30)!r}", "typical": "generated from the pattern", "observed": "none"})
        use = c.get("use") or ""
        fix = {"change": "bounded_count", "before": use, "after": self._bounded_text(c, use, take)}
        gate = st["slow_ms"] if flavor == "rust" else st["min_gain_ms"]
        base = {"before_ms": pb[1], "order": b["fit"]["order"], "slow": pb[1] >= gate, "family": fam, "at_len": pb[0], "issue": "bounded_count"}
        if flavor != "rust" and pa and pb[1] - pa[1] < st["min_gain_ms"]:
            return {**base, "slow": False, "outcome": outcome(self.name, "nothing_to_gain", "already_cheap_measured",
                                                             evidence={"saved_ms": round(pb[1] - pa[1], 4)}), "proof": pr}
        if pb[1] < gate:
            return {**base, "outcome": outcome(self.name, "nothing_to_gain", "already_cheap_measured", evidence={"time_ms": round(pb[1], 3)}), "proof": pr}
        if same["held"] is False:
            return {**base, "outcome": outcome(self.name, "blocked", "fix_results_differ"), "proof": pr, "fix": fix}
        if pa and M.gain_beyond_spread(pb, pa):
            return {**base, "outcome": outcome(self.name, "fixed", "verified", evidence={"take": take}), "proof": pr, "fix": fix}
        return {**base, "outcome": outcome(self.name, "blocked", "no_gain_measured"), "proof": pr, "fix": fix}

    @staticmethod
    def _bounded_text(c, use: str, take: int) -> str:
        """The call that stops at the first `take` matches, in the site's language."""
        if c.get("engine", "").startswith("rust"):
            return use.replace(".count()", f".take({take}).count()", 1)
        if c.get("engine") in PY_ENGINES:
            m = re.search(r"(\b[\w.\]\)]+)\.findall\(", use) or re.search(r"\bre\.findall\(", use)
            if "len(" not in use:
                return re.sub(r"\.findall\(", ".search(", use, count=1) + "  # the first match decides; search() stops there"
            return ("import itertools\n\n" + re.sub(r"len\((.*?)\.findall\((.*)\)\)", rf"sum(1 for _ in itertools.islice(\1.finditer(\2), {take}))",
                                                     use, count=1) + f"  # the first {take} matches decide") if m else use
        return ("function countUpTo(re, s, n) { let k = 0; for (const _ of s.matchAll(re)) if (++k >= n) break; return k; }\n\n"
                + re.sub(r"\(\s*([\w.$\[\]]+)\.match\((/.*?/\w*)\)\s*\|\|\s*\[\]\s*\)\.length", rf"countUpTo(\2, \1, {take})", use, count=1)
                + f"  // the first {take} matches decide")

    def _compile(self, ctx, c, st, eng, cache):
        if c.get("pattern") is None:
            return {"outcome": outcome(self.name, "not_judged", "regex.pattern_not_read", evidence={"why": "built at run time"})}
        flavor = harness.ENGINES[c["engine"]]["flavor"]
        try:
            parsed = syntax.parse(c["pattern"], flavor, c["flags"])
            sample = syntax.generate(parsed, random.Random(st["seed"]))
        except (syntax.Unsupported, ValueError, IndexError, OverflowError):
            sample = ""
        k = M.Cache.key("compile", harness.HARNESS_VERSION, c["engine"], eng.version(c["engine"]), c["pattern"], c["flags"], c["mode"], sample)
        got = cache.get(k)
        if got is None:
            got = M.compile_cost(eng, c["engine"], c["pattern"], c["flags"], c["mode"], sample, st) or {}
            cache.put(k, got)
        if not got.get("per_call_compiled_each_ms"):
            return {"outcome": outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": str(got.get("error") or "")[:80]})}
        b, a = got["per_call_compiled_each_ms"], got["per_call_precompiled_ms"]
        bm, am = sorted(b)[len(b) // 2], sorted(a)[len(a) // 2]
        ms = [kmeasure("time_per_call", "ms", bm, am, spread_before=(min(b), max(b)), spread_after=(min(a), max(a)), runs=len(b)),
              kmeasure("compile_ms", "ms", got.get("compile_ms"), None, verdict=False)]
        pr = proof(source="sandbox", measures=ms, runtime=self._runtime(eng, c["engine"], st),
                   same=sameness("same_matches", True, basis="the same pattern, compiled once"),
                   schedule={"calls": st["compile_calls"], "in_loop": "yes" if c.get("compiled") == "loop" else "no"},
                   inputs={"family": "one string generated from the pattern", "typical": _short(sample, 30), "observed": "none"})
        name = c.get("name") or "re"
        fix = {"change": "hoist_compile", "before": c.get("use") or c["pattern"],
               "after": {"rust": f"static {(name or 'pattern').upper()}_RE: std::sync::LazyLock<Regex> =\n"
                                 f"    std::sync::LazyLock::new(|| Regex::new(r#\"{c['pattern']}\"#).unwrap()); // compiled once",
                         "rust-fancy": f"static {(name or 'pattern').upper()}_RE: std::sync::LazyLock<fancy_regex::Regex> =\n"
                                       f"    std::sync::LazyLock::new(|| fancy_regex::Regex::new(r#\"{c['pattern']}\"#).unwrap()); // compiled once",
                         "go": f"var {name}Re = regexp.MustCompile(`{c['pattern']}`) // package level, compiled once",
                         "java": f"private static final Pattern {name.upper() or 'P'}_RE = Pattern.compile({json.dumps(c['pattern'])});",
                         "node": f"const {name}Re = new RegExp({json.dumps(c['pattern'])}, {json.dumps(c['flags'])}); // module level"}.get(c["engine"], "")}
        base = {"before_ms": bm, "slow": bm - am >= st.get("compile_min_ms", 0.01), "issue": "compile_per_call"}
        if bm - am < float((ctx.settings or {}).get("compile_min_ms", 0.01)) or not (max(a) < min(b)):
            return {**base, "outcome": outcome(self.name, "nothing_to_gain", "already_cheap_measured", evidence={"saved_ms": round(bm - am, 5)}), "proof": pr}
        return {**base, "outcome": outcome(self.name, "fixed", "verified"), "proof": pr, "fix": fix}

    def _unicode(self, ctx, c, st, eng, cache):
        rng = random.Random(st["seed"])
        pats = []
        for p, f in c["patterns"]:
            try:
                parsed = syntax.parse(p, "rust", f)
            except (syntax.Unsupported, ValueError, IndexError, OverflowError):
                continue
            iss = [i for i in syntax.analyse(parsed) if i.code == "unicode_boundary"]
            if iss:
                pats.append((p, f, parsed, syntax.rewrites(parsed, iss[0])[0].pattern))
        if not pats:
            return {"outcome": outcome(self.name, "nothing_to_gain", "regex.linear_on_engine")}
        size = st["typical_bytes"]
        ascii_text = syntax.typical_text([x[2] for x in pats], rng, size)
        one = ascii_text + "é"
        accented = syntax.typical_text([x[2] for x in pats], random.Random(st["seed"] + 3), size).replace("e ", "é ")
        version = eng.version("rust")

        def t(pattern, flags, text):
            k = M.Cache.key("utime", harness.HARNESS_VERSION, version, pattern, flags, len(text), hash(text) & 0xffffffff, st["runs"])
            got = cache.get(k)
            if got is None:
                r = M.time_inputs(eng, "rust", pattern, flags, "count", [text], st)
                got = r["points"][0] if r["points"] else None
                cache.put(k, got)
            return got
        sums = {"b": [0.0, 0.0, 0.0], "a": [0.0, 0.0, 0.0], "ab": 0.0, "aa": 0.0}
        held, differ, compared = [], [], 0
        diff_compared = 0
        for p, f, parsed, after in pats:
            corpus = syntax.corpus(parsed, rng, max(200, st["corpus_size"] // 4), extra=["café au lait", "naïve x", "über", "x é y", "日本 word"])
            same = M.same_matches(eng, "rust", p, after, f, "all", corpus, st)
            if not same["held"]:
                differ.append((p, after, same))
                diff_compared += same["compared"]
                continue
            b, a = t(p, f, one), t(after, f, one)
            if not b or not a:
                continue
            held.append((p, after))
            compared += same["compared"]
            for i in range(3):
                sums["b"][i] += b[1 + i]
                sums["a"][i] += a[1 + i]
            ab, aa = t(p, f, ascii_text), t(after, f, ascii_text)
            sums["ab"] += ab[1] if ab else 0
            sums["aa"] += aa[1] if aa else 0
        b, a = sums["b"], sums["a"]
        ms = [kmeasure("table_ms", "ms", b[0], a[0], spread_before=(b[1], b[2]), spread_after=(a[1], a[2]), runs=st["runs"]),
              kmeasure("ascii_table_ms", "ms", sums["ab"], sums["aa"], verdict=False)]
        pr = proof(source="sandbox", measures=ms, runtime=self._runtime(eng, "rust", st),
                   scale={"name": "text size", "unit": "KB", "points": [round(size / 1024)], "at": round(size / 1024)},
                   # the fix rewrites only the patterns that kept every match; the others stay as they are
                   same=sameness("same_matches", True, compared=compared, differed=0,
                                 basis=f"{len(held)} of {len(pats)} patterns rewritten; {len(differ)} match differently and stay")
                   if held else sameness("same_matches", False, compared=diff_compared, differed=sum(x[2]["differed"] for x in differ),
                                         basis=f"all {len(pats)} patterns match differently on accented text"),
                   inputs={"family": f"{round(size / 1024)} KB of ASCII text and one 'é' at the end", "typical": "pure ASCII (shown, not judged)",
                           "observed": "none"})
        base = {"before_ms": b[0], "slow": True, "issue": "unicode_boundary", "members": len(pats), "held": len(held), "differ": len(differ)}
        fix = {"change": "ascii_word_boundary", "before": "\\b", "after": "(?-u:\\b)"}
        if not held:
            d = differ[0]
            return {**base, "outcome": outcome(self.name, "blocked", "regex.rewrite_matches_differently", evidence={"patterns": len(differ)}),
                    "proof": pr, "fix": {"change": "ascii_word_boundary", "before": d[0], "after": d[1]}}
        if not (a[2] < b[1]) or b[0] - a[0] < float((ctx.settings or {}).get("min_gain_ms", 1.0)):
            return {**base, "outcome": outcome(self.name, "nothing_to_gain" if b[0] < st["slow_ms"] else "blocked",
                                               "already_cheap_measured" if b[0] < st["slow_ms"] else "no_gain_measured"), "proof": pr}
        return {**base, "outcome": outcome(self.name, "fixed", "verified", evidence={"patterns": len(held), "differ": len(differ)}),
                "proof": pr, "fix": fix}

    # --- call shapes: a table of patterns, one pattern per word, a keyword test ---------------------------------------------
    def _shape_timed(self, eng, engine, cache, st, op: dict, variant: str, mode: str, texts: list[str]) -> dict:
        k = M.Cache.key("shape", harness.HARNESS_VERSION, engine, eng.version(engine), op, variant, mode, [len(t) for t in texts],
                        hash("".join(texts)) & 0xffffffff, st["runs"])
        got = cache.get(k)
        if got is None:
            got = M.time_inputs(eng, engine, "", "", mode, texts, st, op={**op, "variant": variant})
            cache.put(k, got)
        return got

    def _shape_verdict(self, ctx, c, st, eng, cache, *, op, variants, mode, texts, corpus, measure_name, sizes, plants, change_of,
                       fix_of, basis_of, extra=None):
        """Time the code's shape (`plain`) and each variant on ordinary text at `sizes`; a variant is a fix when every
        result is the same on the corpus and the texts, and it saves at least `min_gain_ms` beyond the spread at the
        largest size."""
        engine = c["engine"]
        before = self._shape_timed(eng, engine, cache, st, op, "plain", mode, texts)
        if not before["points"]:
            return {"outcome": outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": str(before.get("error") or "")[:80]})}
        pb = before["points"][-1]
        best, differ, tried = None, None, []
        for v in variants:
            after = self._shape_timed(eng, engine, cache, st, op, v, mode, texts)
            pa = after["points"][-1] if len(after["points"]) == len(before["points"]) else None
            gain = pa is not None and M.gain_beyond_spread(pb, pa) and pb[1] - pa[1] >= st["min_gain_ms"]
            tried.append((v, after, pa))
            if not gain:
                continue
            same = M.same_matches(eng, engine, "", "", "", mode, corpus + texts, st, op_before={**op, "variant": "plain"},
                                  op_after={**op, "variant": v})
            if same["held"] is False:
                differ = differ or (v, after, pa, same)
                continue
            if same["held"] and (best is None or pa[1] < best[2][1]):
                best = (v, after, pa, same)
        unit = "KB"
        scale = {"name": "text size", "unit": unit, "points": [round(n / 1024, 2) for n in sizes], "at": round(sizes[-1] / 1024, 2)}
        ser = [{"name": "before", "x_unit": unit, "y_unit": "ms", "points": [[round(q[0] / 1024, 3), round(q[1], 4)] for q in before["points"]]}]
        pick = best or differ or (min((t for t in tried if t[2]), key=lambda t: t[2][1]) if any(t[2] for t in tried) else None)
        pa = pick[2] if pick else None
        ms = [kmeasure(measure_name, "ms", pb[1], pa[1] if pa else None, spread_before=(pb[2], pb[3]),
                       spread_after=(pa[2], pa[3]) if pa else None, runs=pb[4])]
        if pick:
            ser.append({"name": "after", "x_unit": unit, "y_unit": "ms", "points": [[round(q[0] / 1024, 3), round(q[1], 4)] for q in pick[1]["points"]]})
        inputs = {"family": f"ordinary prose and code, {plants}", "typical": "generated", "observed": "none"}
        runtime = self._runtime(eng, engine, st)
        base = {"before_ms": pb[1], "slow": pb[1] >= st["min_gain_ms"], "issue": c["check"], **(extra or {})}
        if best:
            v, after, pa, same = best
            pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale, series=ser, inputs=inputs,
                       same=sameness("same_matches", True, compared=same["compared"], differed=0, basis=basis_of(v, same)))
            return {**base, "outcome": outcome(self.name, "fixed", "verified", evidence={"variant": v}), "proof": pr,
                    "fix": fix_of(v), "variant": v}
        if differ:
            v, after, pa, same = differ
            pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale, series=ser, inputs=inputs,
                       same=sameness("same_matches", False, compared=same["compared"], differed=same["differed"],
                                     basis=f"differs on {json.dumps(same['example'])[:60]}"))
            return {**base, "outcome": outcome(self.name, "blocked", "regex.rewrite_matches_differently",
                                               evidence={"differed": same["differed"], "compared": same["compared"]}),
                    "proof": pr, "fix": fix_of(v), "differs_on": same["example"], "variant": v}
        pr = proof(source="sandbox", measures=ms, runtime=runtime, scale=scale, series=ser, inputs=inputs)
        reason = "regex.table_no_gain" if pb[1] >= st["min_gain_ms"] else "already_cheap_measured"
        return {**base, "slow": False, "outcome": outcome(self.name, "nothing_to_gain", reason, evidence={"time_ms": round(pb[1], 3)}), "proof": pr}

    def _table(self, ctx, c, st, eng, cache):
        engine = c["engine"]
        flavor = harness.ENGINES[engine]["flavor"]
        mode = c["mode"] if c["mode"] in ("search", "all", "bool", "match", "full") else "search"
        pats, parsed_ok = [], []
        for pat, fl, line, _e in c.get("members") or []:
            try:
                pp = syntax.parse(pat, flavor, fl)
            except (syntax.Unsupported, ValueError, IndexError, OverflowError, RecursionError):
                pats.append({"pattern": pat, "flags": fl, "literals": None, "ci": False, "fold": False})
                continue
            parsed_ok.append(pp)
            lits, ci = syntax.required_literals(pp, st["literal_min"])
            pats.append({"pattern": pat, "flags": fl, "literals": sorted(lits) if lits else None, "ci": bool(lits) and ci,
                         "fold": engine == "python" and syntax.fold_eligible(pat, "python", fl)})
        with_lit = sum(1 for p in pats if p["literals"])
        with_fold = sum(1 for p in pats if p["fold"])
        variants = (["prefilter"] if with_lit else []) + (["fold"] if with_fold else [])
        extra = {"prefilter": {"of": len(pats), "with_literal": with_lit, "folded": with_fold, "ci": sum(1 for p in pats if p["ci"]),
                               "literals": [p["literals"][0] for p in pats if p["literals"]][:8], "table": c.get("table")}}
        if not variants:
            return {"outcome": outcome(self.name, "nothing_to_gain", "regex.no_required_literal", evidence={"patterns": len(pats)}), **extra}
        sizes = sorted(st["table_sizes"])
        texts = [syntax.ordinary_text(parsed_ok, random.Random(st["seed"] + i), n, st["plant_every"]) for i, n in enumerate(sizes)]
        rng = random.Random(st["seed"])
        per = max(8, st["corpus_size"] // max(1, len(parsed_ok)))
        corp = []
        for pp in parsed_ok:
            corp += syntax.corpus(pp, rng, per)
        corp = list(dict.fromkeys(corp))[:st["corpus_size"] * 2]
        corp = corp + syntax.class_variants(corp, syntax.alphabet_classes(parsed_ok[:64]), st["class_strings"] // 4)
        op = {"op": "table", "patterns": pats, "mode": mode}
        name, lang = c.get("table") or "PATTERNS", c.get("language")

        def fix_of(v):
            if v == "prefilter":
                return {"change": "required_literal_prefilter", "before": c.get("use") or "", "after": self._prefilter_code(pats, name, lang)}
            return {"change": "fold_once", "before": c.get("use") or "", "after": self._fold_code(pats, name)}

        def basis_of(v, same):
            if v == "prefilter":
                return f"by construction (no literal, no match); {same['compared']:,} strings, each pattern's matches compared"[:120]
            return f"{same['compared']:,} strings with spans compared per pattern, folded text keeps every span"[:120]
        return self._shape_verdict(ctx, c, st, eng, cache, op=op, variants=variants, mode=mode, texts=texts, corpus=corp,
                                   measure_name="table_text_ms", sizes=sizes, plants=f"one match planted every {st['plant_every']:,} characters",
                                   change_of=None, fix_of=fix_of, basis_of=basis_of, extra=extra)

    @staticmethod
    def _prefilter_code(pats, name, lang) -> str:
        rows = [(tuple(p["literals"]) if p["literals"] else None, p["ci"]) for p in pats]
        if lang == "go":
            body = ",\n".join("\t" + ("nil" if lits is None else "{" + ", ".join(json.dumps(x) for x in lits) + "}")
                              + (" // (?i)" if ci else "") for lits, ci in rows)
            return (f"// per rule of {name}, in order: literals one of which every match contains (read from the pattern); nil: always run\n"
                    f"var {name}Required = [][]string{{\n{body},\n}}\n\n"
                    "// the text (?i) literals are looked for in: Go folds k with the Kelvin sign and s with the long s\n"
                    "folded := strings.ToLower(strings.NewReplacer(\"\\u017f\", \"s\", \"\\u212a\", \"k\").Replace(text))\n"
                    f"for i, r := range {name} {{\n"
                    f"\tif lits := {name}Required[i]; lits != nil {{\n\t\thit := false\n"
                    "\t\tfor _, x := range lits {\n\t\t\tif strings.Contains(text, x) || strings.Contains(folded, x) {\n"
                    "\t\t\t\thit = true\n\t\t\t\tbreak\n\t\t\t}\n\t\t}\n\t\tif !hit {\n\t\t\tcontinue // this rule cannot match\n\t\t}\n\t}\n"
                    "\t// … the loop body as it is …\n}")
        body = ",\n".join("    " + ("None" if lits is None else repr(lits)) + ("  # case-insensitive" if ci else "") for lits, ci in rows)
        return (f"# per pattern of {name}, in order: literals one of which every match contains (read from the pattern by CodeCop);\n"
                f"# None: the pattern has none and always runs\n_{name.upper()}_REQUIRED = [\n{body},\n]\n\n"
                "# the text case-insensitive literals are looked for in (the characters lower() leaves alone mapped first)\n"
                "folded = text.replace(\"\\u0131\", \"i\").replace(\"\\u017f\", \"s\").replace(\"\\u212a\", \"k\").lower()\n"
                f"for i, <the loop's names> in enumerate({name}):\n"
                f"    lits = _{name.upper()}_REQUIRED[i]\n"
                "    if lits and not any(x in text or x in folded for x in lits):\n"
                "        continue  # this pattern cannot match\n"
                "    # … the loop body as it is …")

    @staticmethod
    def _fold_code(pats, name) -> str:
        return ("def _fold(text):\n    \"\"\"lower() per character, spans unchanged (the four characters lower() does not bring to ASCII first).\"\"\"\n"
                "    for a, b in ((\"\\u0130\", \"i\"), (\"\\u0131\", \"i\"), (\"\\u017f\", \"s\"), (\"\\u212a\", \"k\")):\n"
                "        text = text.replace(a, b)\n    return text.lower()\n\n"
                f"# compile the {sum(1 for p in pats if p['fold'])} case-insensitive patterns of {name} WITHOUT re.I and run them on the text folded once:\n"
                "folded = _fold(text)\n"
                f"for p in {name}:  # those patterns: p.search(folded) in place of p.search(text)\n"
                "    m = p.search(folded)\n"
                "    # read the matched text from the original: text[m.start():m.end()]")

    def _words(self, ctx, c, st, eng, cache):
        words, pre, post, flags = c["words"], c.get("pre") or "", c.get("post") or "", c.get("flags") or ""
        kind = c.get("word_kind") or "sub"
        ws = [w for w, _ in words]
        plants = ws + [w.upper() for w in ws] + [w.lower() for w in ws]
        sizes = sorted(st["table_sizes"])
        every = max(16, st["plant_every"] // 64)
        texts = [syntax.ordinary_text([], random.Random(st["seed"] + i), n, every, words=plants) for i, n in enumerate(sizes)]
        rng = random.Random(st["seed"])
        corp = list(dict.fromkeys([""] + plants + [f"{a} {b}" for a in ws for b in ws[:6]] + [f"x{w}x" for w in ws] + [f"{w}_" for w in ws]
                                  + [f"({w}), {w}." for w in ws] + [r or "" for _, r in words]
                                  + [" ".join(rng.choice(plants) for _ in range(rng.randint(1, 8))) for _ in range(st["corpus_size"])]))
        try:
            pp = syntax.parse(pre + "(?:" + "|".join(ws) + ")" + post, "python", flags)
            corp += syntax.class_variants(corp[:400], syntax.alphabet_classes([pp]), st["class_strings"] // 4)
        except (syntax.Unsupported, ValueError, IndexError, OverflowError):
            pass
        op = {"op": "words", "pre": pre, "post": post, "flags": flags, "words": words, "kind": kind}
        order = sorted(words, key=lambda w: -len(w[0]))
        mod = "regex" if c["engine"] == "python-regex" else "re"
        flag_txt = (", " + " | ".join(f"{mod}.{syntax.PY_FLAG_NAMES[x]}" for x in flags if x in syntax.PY_FLAG_NAMES)) if flags else ""
        alt = pre + "(?:" + "|".join(w for w, _ in order) + ")" + post
        if kind == "sub":
            key = "m.group().lower()" if "i" in flags else "m.group()"
            table = {(w.lower() if "i" in flags else w): r for w, r in words}
            after = (f"_WORDS = {table!r}\n_WORDS_RE = {mod}.compile({alt!r}{flag_txt})  # one alternation, longest first\n\n"
                     f"{c.get('arg') or 'text'} = _WORDS_RE.sub(lambda m: _WORDS[{key}], {c.get('arg') or 'text'})  # in place of the loop")
        else:
            after = f"_WORDS_RE = {mod}.compile({alt!r}{flag_txt})  # one alternation, longest first\n\nif _WORDS_RE.search(text):  # in place of the loop"

        def basis_of(v, same):
            return f"{same['compared']:,} strings of the words, their neighbours and case, output compared"[:120]
        return self._shape_verdict(ctx, c, st, eng, cache, op=op, variants=["alternation"], mode="all", texts=texts, corpus=corp,
                                   measure_name="words_ms", sizes=sizes, plants=f"one of the {len(ws)} words every {every:,} characters",
                                   change_of=None, fix_of=lambda v: {"change": "one_alternation", "before": c.get("use") or "", "after": after},
                                   basis_of=basis_of, extra={"words": {"n": len(ws), "kind": kind, "examples": ws[:6]}})

    def _fold_keywords(self, ctx, c, st, eng, cache):
        pat, flags = c["pattern"], c.get("flags") or ""
        parsed = syntax.parse(pat, "python", flags)
        mode = c["mode"] if c["mode"] in ("search", "bool", "all") else "search"
        sizes = sorted(st["table_sizes"])
        # a yes/no test stops at the first keyword: what it costs is the text with none (the usual answer), so none is planted
        texts = [syntax.ordinary_text([parsed], random.Random(st["seed"] + i), n, 0) for i, n in enumerate(sizes)]
        rng = random.Random(st["seed"])
        corp = syntax.corpus(parsed, rng, st["corpus_size"], extra=[k.upper() for k in c["keywords"]] + [k.title() for k in c["keywords"]]
                             + ["İ", "ı", "ſ", "K", "\u212a"])
        corp = self._with_classes(corp, [parsed], st)
        op = {"op": "table", "patterns": [{"pattern": pat, "flags": flags, "literals": None, "fold": True}], "mode": mode}
        mod = "re"
        nf = flags.replace("i", "")
        fl = (", " + " | ".join(f"{mod}.{syntax.PY_FLAG_NAMES[x]}" for x in nf if x in syntax.PY_FLAG_NAMES)) if nf else ""
        name = c.get("name") or "PATTERN"
        after = (self._fold_code([{"fold": True}], name).split("\n\n")[0]
                 + f"\n\n{name}_FOLDED = re.compile({pat!r}{fl})  # the same pattern without re.I\n"
                 f"{name}_FOLDED.search(_fold(text))  # spans are the original text's")

        def basis_of(v, same):
            return f"{same['compared']:,} strings incl. every folding character, spans compared"[:120]
        return self._shape_verdict(ctx, c, st, eng, cache, op=op, variants=["fold"], mode=mode, texts=texts, corpus=corp,
                                   measure_name="ordinary_ms", sizes=sizes, plants="no keyword in it (a test that finds one stops there)",
                                   change_of=None, fix_of=lambda v: {"change": "fold_once", "before": c.get("use") or pat, "after": after},
                                   basis_of=basis_of, extra={"keywords": {"n": len(c["keywords"]), "examples": c["keywords"][:6]}})

    def verify(self, ctx, cands):
        st = M.settings_of(ctx.settings)
        workers = st["workers"] or 4
        with ThreadPoolExecutor(max(1, workers)) as ex:
            judged = list(ex.map(lambda c: (c, self.judge(ctx, c)), cands))
        out = []
        resolver = self._resolver(ctx)
        limit = negligible_ms(ctx.root)
        for c, j in judged:
            site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
            j = self._input_gate(ctx, c, j, resolver, limit)
            o = j["outcome"]
            state = o["state"]
            eng_label = harness.ENGINES.get(c.get("engine"), {}).get("label", c.get("engine"))
            order = j.get('order') or ''
            what = "search restart" if j.get("issue") == "search_restart" else "backtracking"
            title = {"backtracking": (f"{order.capitalize()} {what}" if order in M.SUPER else "No growth faster than linear" if order in ('linear', 'flat') else "Backtracking"),
                     "bounded_count": "A match count scans to the end for every match",
                     "compile_per_call": "Pattern compiled on every call",
                     "unicode_boundary": f"Unicode word boundary in {c.get('members', 0)} pattern{'' if c.get('members') == 1 else 's'} of {c.get('def_file')}",
                     "unreadable": "Pattern not read",
                     "table": f"{len(c['members']) if isinstance(c.get('members'), list) else 0} patterns run one after another on the same text ({c.get('table')})",
                     "word_loop": f"One pattern per word in a loop, {len(c.get('words') or [])} words",
                     "fold_keywords": "A case-insensitive keyword test"}.get(c["check"], "Regex")
            if c["check"] == "backtracking" and j.get("issue") == "lookahead_scan" and order in M.SUPER:
                title = f"{order.capitalize()} lookahead scan"
            if c.get("pattern") and c["check"] not in ("unicode_boundary", "table", "word_loop"):
                title += f": {_short(' '.join(c['pattern'].split()), 32)}"
            sev = "high" if state == "fixed" and (j.get("before_ms") or 0) >= 1000 or j.get("order") == "exponential" and j.get("slow") else \
                "medium" if j.get("slow") else "low"
            if sev == "high" and (j.get("input") or {}).get("sized_by") == "default":
                sev = "medium"          # a size nobody stated never makes it high
            extra = {"regex": {k: v for k, v in {
                "check": c["check"], "engine": c.get("engine"), "engine_label": eng_label, "api": c.get("api"), "mode": c.get("mode"),
                "compiled": c.get("compiled"), "flags": c.get("flags"), "pattern": (c.get("pattern") or "")[:300] if c["check"] not in ("unicode_boundary", "table", "word_loop") else None,
                "issue": j.get("issue"), "order": j.get("order"),
                "order_after": (j.get("after_curve") or {}).get("fit", {}).get("order"),
                "family": {k2: _short(v2, 40) for k2, v2 in (j.get("family") or {}).items()} or None,
                "bound": c.get("bound") or j.get("bound"), "members": c.get("members"), "held": j.get("held"), "differ": j.get("differ"),
                "def": f"{c.get('def_file')}:{c.get('def_line')}" if c.get("def_line") else None,
                "differs_on": _short(j.get("differs_on"), 80) if j.get("differs_on") else None,
                "flows": c.get("flows"),
                "fix_kind": ("helper function" if (j.get("fix") or {}).get("change") in HELPER_FIXES else
                             "call shape" if (j.get("fix") or {}).get("change") in ("required_literal_prefilter", "fold_once", "one_alternation",
                                                                                     "bounded_count", "hoist_compile") else
                             "pattern" if j.get("fix") else None),
                "helper": j.get("helper"), "prefilter": j.get("prefilter"), "words": j.get("words"), "keywords": j.get("keywords"),
                "variant": j.get("variant"), "take": c.get("take"), "input": j.get("input")}.items() if v not in (None, "", [])}}
            out.append(finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=j.get("proof"), severity=sev,
                               confidence="high" if j.get("proof") and state in ("fixed", "nothing_to_gain") else "medium",
                               summary=str(j.get("why") or "")[:300], fix=j.get("fix"), extra=extra))
            if state == "fixed":
                held = precision.kind_outcome(out[-1], {"negligible_saved_ms": limit})
                if held:        # a shape rule's gain at its own test sizes: the text's real length is the open question
                    out[-1].update(outcome=held, severity="low", status="unverified", confidence="medium")
        out = one_per_pattern(out)
        resolver.save(self.name)
        # what was set aside, for the report and the summary
        aside: dict = {}
        for s in ctx.sites():
            why = self.set_aside(s, ctx.root)
            if why:
                aside[why] = aside.get(why, 0) + 1
        try:
            p = Path(ctx.out_dir) / "kinds" / "regex-set-aside.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"sites": len(ctx.sites()), "set_aside": aside, "candidates": len(cands),
                                     "built_at_run_time": sum(1 for s in ctx.sites() if s.get("pattern") is None)}, indent=1))
        except OSError:
            pass
        return out

    def _resolver(self, ctx):
        from ... import expected
        from ...heat import config_of
        k = ("resolver", str(ctx.out_dir))
        with self._lock:
            if k not in self._memo:
                try:
                    cfg = config_of(ctx.root)
                except Exception:       # noqa: BLE001
                    cfg = {}
                self._memo[k] = expected.Resolver(ctx.root, ctx.out_dir, cfg)
            return self._memo[k]

    def _input_gate(self, ctx, c, j, resolver, limit) -> dict:
        """A verified backtracking fix counts as a win only on text of meaningful size (inputs.py): the source of the text,
        the size it plausibly has (a note, the class's size, the expect default), the saving there. Under `limit` ms it is a
        Low value fix; text of unknown origin waits on an open question (sized by assumption, never a headline win)."""
        if c.get("check") != "backtracking" or j["outcome"]["state"] != "fixed" or not j.get("curve"):
            return j
        st = M.settings_of(ctx.settings)
        src = inputs.classify(c)
        cls = src["class"]
        from ..loop import about_chain      # the entry point, the function, the file, the repository (the loop kind's order)
        chain = about_chain({**c, "function": (c.get("symbol") or "").split(".")[-1]})
        own = dict(inputs.CLASS_CHARS, **{k: int(v) for k, v in ((ctx.settings or {}).get("input_chars") or {}).items()
                                          if isinstance(v, (int, float)) and not isinstance(v, bool)})
        size = resolver.resolve("text_chars", chain, ask=cls in ("external_text", "unknown"))
        if size["source"] == "default" and cls in own:
            size = {"key": "text_chars", "typical": own[cls], "max": own[cls], "source": "code", "ref": src["basis"][:80], "about": chain[0]}
        n = int(size["typical"] or 0)
        top = inputs.measured_to(j["curve"])
        if top and n > top:         # never a saving carried past the largest size measured
            n = int(top)
        saved = inputs.saved_at(j["curve"], j.get("after_curve"), n)
        mf = inputs.matters_from(j["curve"], j.get("after_curve"), limit, max(n, 1))
        info = {"source": cls, "basis": src["basis"], "judged_at_chars": n, "sized_by": size["source"],
                "saved_ms": round(saved, 4) if saved is not None else None, "matters_from_chars": mf}
        j = {**j, "input": info}
        sb = {"key": "text_chars", "typical": size["typical"], "max": size["max"], "judged_at": n, "source": size["source"],
              "ref": size.get("ref") or "", "question": size.get("question") or "", "about": size.get("about") or ""}
        pr = dict(j.get("proof") or {})
        if pr:
            pr["sized_by"] = {k: v for k, v in sb.items() if v not in (None, "")}
            j["proof"] = pr
        mf_ev = {"state": "estimate", "unit": "characters", "chars": mf, "now_ms": info["saved_ms"], "measured_at": n,
                 "words": f"matters from ~{inputs.human(mf)} characters (est.)" if mf else "does not reach the threshold"} if mf else             {"state": "does_not_grow", "unit": "characters", "words": "does not reach the threshold"}
        if cls == "unknown" and size["source"] == "default":
            resolver.depends(size, c["id"])
            return {**j, "outcome": outcome(self.name, "not_judged", "needs_production_fact", source="sandbox",
                                            evidence={"verified": True, "input": src["basis"][:120], "sized_by": "default",
                                                      "question": size.get("question"), "matters_from": mf_ev},
                                            next_step="say_how_long_the_texts_are")}
        if cls == "error_text":
            # work done only when something failed: it matters when a failure visibly slows the response
            limit = max(limit, float((ctx.settings or {}).get("error_path_ms", 50)))
            mf = inputs.matters_from(j["curve"], j.get("after_curve"), limit, max(n, 1))
            info["matters_from_chars"] = mf
            mf_ev = {"state": "estimate", "unit": "characters", "chars": mf, "now_ms": info["saved_ms"], "measured_at": n,
                     "words": f"matters from ~{inputs.human(mf)} characters of error text (est.)"} if mf else mf_ev
        if saved is not None and saved < limit:
            words = (f"runs on {inputs.CLASS_WORDS[cls]}: at {inputs.human(n)} characters the fix saves {saved:.3f} ms"
                     + (f" ({src['basis']})" if cls != "unknown" else ""))
            return {**j, "outcome": outcome(self.name, "nothing_to_gain", "negligible_gain",
                                            evidence={"verified": True, "was": "verified", "input": cls,
                                                      "worth": {"saved_ms": round(saved, 4), "at_chars": n, "words": words[:240],
                                                                "thresholds": {"negligible_saved_ms": limit}},
                                                      "matters_from": mf_ev})}
        if size.get("question"):
            resolver.depends(size, c["id"])
        o = dict(j["outcome"])
        o["evidence"] = {**(o.get("evidence") or {}), "input": cls, "at_chars": n, "saved_ms": info["saved_ms"]}
        from ...winrules import kind_outcome
        held = kind_outcome({"kind": self.name, "outcome": o, "proof": pr})
        if held:        # request or file text at a length nobody stated: where it starts to matter is said, the length is asked
            first = inputs.matters_from(j["curve"], j.get("after_curve"), limit, 1)
            info["matters_from_chars"] = first
            held["evidence"] = {**held["evidence"], "verified": True, "question": size.get("question"), "matters_from": {
                "state": "estimate", "unit": "characters", "chars": first, "now_ms": info["saved_ms"], "measured_at": n,
                "words": f"matters from ~{inputs.human(first)} characters (est.)"} if first else mf_ev}
            why = (f"{j.get('why') or ''} Saves {info['saved_ms']:.0f} ms at {inputs.human(n)} characters, a length nobody stated"
                   + (f"; it reaches {limit:g} ms from ~{inputs.human(first)} characters" if first else "") + ".").strip()
            stall = inputs.stall_from(j, st)        # the measured threshold, in the kind's own words (a "Possible fix")
            if stall:
                info["stalls"] = stall
                held["evidence"]["possible"] = {**stall, "words": f"stalls about {inputs.ms_words(stall['ms'])} from about "
                                                f"{inputs.human(stall['from_chars'])} characters; the real size is not known"}
            elif first:
                held["evidence"]["possible"] = {"words": f"saves {limit:g} ms from about {inputs.human(first)} characters; the real size is not known"}
            return {**j, "outcome": held, "why": why}
        return {**j, "outcome": o}

    def handoff(self, f):
        from .. import handoff_text
        text = handoff_text(f)
        rx = f.get("regex") or {}
        add = [f"Engine: {rx.get('engine_label') or rx.get('engine')} ({rx.get('api')}, compiled {rx.get('compiled')})"]
        if rx.get("bound"):
            b = rx["bound"]
            add.append(f"Input bound: {b.get('n')} characters at {b.get('line')} ({b.get('text', '')})")
        if rx.get("family"):
            fam = rx["family"]
            add.append(f"Attack family: {fam.get('prefix')!r} + {fam.get('pump')!r} * n + {fam.get('suffix')!r}")
        return text + "\n" + "\n".join(add)

    def doctor(self) -> list:
        return harness.doctor()


def one_per_pattern(found: list[dict]) -> list[dict]:
    """One finding per pattern: the same pattern (text, flags, check, engine) with the same outcome in several places is one
    finding at its first site, the others listed (`regex.sites`). A shared constant used in N functions is one fix."""
    out, by = [], {}
    for f in found:
        rx, o, site = f.get("regex") or {}, f.get("outcome") or {}, f.get("site") or {}
        key = (rx.get("pattern"), rx.get("flags"), rx.get("check"), rx.get("engine"), o.get("state"), o.get("reason")) if rx.get("pattern") else None
        if key is None or key not in by:
            if key is not None:
                by[key] = f
            out.append(f)
            continue
        first = by[key]
        sites = first["regex"].setdefault("sites", [{"file": first["site"].get("file"), "line": first["site"].get("line")}])
        sites.append({"file": site.get("file"), "line": site.get("line")})
    for f in out:
        n = len((f.get("regex") or {}).get("sites") or [])
        if n > 1:
            f["title"] = f"{f['title']} ({n} places)"[:200]
    return out
