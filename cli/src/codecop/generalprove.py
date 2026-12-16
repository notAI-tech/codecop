"""Reproduce a general lead in a sandbox. Try a browser interaction for UI leads or the real
package for supported entry points. Fall back to lifting when permitted and faithful. A reviewed
failure stands on its own. A repair also needs matching controls and independent approval.

Settings: the `general_*` keys of `[hunt]` (generalhunt.SETTINGS). Spending goes through the run's budget and ledger (queue
kind `prove_general`). Answers are kept in `<out>/prove_general.json`, reused while the files they lift and cite are
unchanged.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import budget, compiled, generalgo, generalnode, scenario_memory, verification
from .observation import same

FILE = "prove_general.json"
PROMPT_VERSION = "prove-general-5"
REVIEW_VERSION = "stub-review-4"
KEY_VERSION = "prove-general-1"     # a lead's place in prove_general.json (a new prompt proves it again: _deps)
ROUTES = ("pure_function", "stubbed_io")
VERDICT_WORDS = {"proven": "failure reproduced, repair verified", "reproduced": "failure reproduced, no verified repair", "not_reproduced": "not reproduced", "could_not_build": "could not build",
                 "set_aside": "set aside (gate or review)", "not_reviewed": "measured, not reviewed yet",
                 "fix_not_proven": "bug shown, the fix did not hold",
                 "owner_question": "worth checking with the owner"}
# the leads no run of the function can show (GENERAL-HUNT design): they stay proposed, not measured
NOT_PROVED = {"async_blocking": "a blocking call on an event loop: the event-loop and calls kinds' rules measure it"}
SENTINEL = "def scenario(case):\n    return '__codecop_sentinel__'\n"
TEXT_CHARS = 1500
SPEC_KEYS = ("route", "file", "names", "more", "stand_ins", "stubbed", "prelude", "driver", "cases", "fix", "fix_words", "assumptions",
             "pinned_by_test")

_S = {"type": "string"}
SCHEMA = {"type": "object", "properties": {
    "route": {"type": "string", "enum": [*ROUTES, "package"]}, "file": _S, "names": {"type": "array", "items": _S},
    "more": {"type": "array", "items": {"type": "object", "properties": {"file": _S, "name": _S}, "required": ["file", "name"]}},
    "stand_ins": {"type": "array", "items": {"type": "object", "properties": {"name": _S, "replaces": _S, "behaves": _S},
                                             "required": ["name", "replaces"]}},
    "stubbed": {"type": "array", "items": _S}, "prelude": _S, "driver": _S,
    "cases": {"type": "array", "items": {"type": "object", "properties": {
        "case": {"type": "string", "description": "JSON text passed to scenario()"},
        "expected": {"type": "string", "description": "JSON text of the intended output (trigger cases)"},
        "intent": {"type": "string", "description": "path:line where the repository states the intended output, else none"},
        "control": {"type": "boolean"}, "why": _S}, "required": ["case"]}},
    "fix": {"type": "array", "items": {"type": "object", "properties": {"file": _S, "old": _S, "new": _S}, "required": ["old", "new"]}},
    "fix_words": _S, "assumptions": {"type": "array", "items": _S},
    "pinned_by_test": {"type": "string", "description": "Exact path:line only if an existing test asserts the trigger's disputed result. Empty for controls and unrelated tests."}, "notes": _S, "opinion": _S,
    "cannot_build": _S, "likelihood": _S}, "required": ["notes"]}
REVIEW_SCHEMA = {"type": "object", "properties": {
    "repair": {"type": "string", "enum": ["SAFE", "UNSAFE", "UNSURE", "ABSENT"]},
    **{key: {"type": "string", "enum": ["FAITHFUL", "UNFAITHFUL", "UNSURE"]} for key in ("before_fidelity", "oracle_fidelity")},
    "differences": {"type": "array", "items": {"type": "object", "properties": {
        "what": _S, "at": {"type": "string", "description": "repository path:line that shows it"},
        "effect": {"type": "string", "enum": ["create", "hide", "none"]}}, "required": ["what", "effect"]}},
    "caveats": {"type": "array", "items": _S}, "pinned_by_test": SCHEMA["properties"]["pinned_by_test"]}, "required": ["before_fidelity", "oracle_fidelity", "repair"]}

budget.register_queue_kind("prove_general", step="prove_general", label="a general lead's function run, measured and reviewed",
                           next_step="ask_agent_to_prove", items_per_call=1, cost=(0.5, 1.2))


def now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(out_dir: Path) -> dict:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        doc = None
    return doc if isinstance(doc, dict) and isinstance(doc.get("leads"), dict) else {"schema_version": 1, "leads": {}}


def save(out_dir: Path, doc: dict) -> None:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))


def key_of(ld: dict) -> str:
    raw = json.dumps([ld.get(k) for k in ("title", "function_at", "act_at", "entry_point")] + [KEY_VERSION], default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _deps(root: Path, ld: dict, rec: dict) -> str:
    """What a stored record depends on: the lead's files, the files lifted, the stand-ins cite and the fix edits, by content."""
    from . import proofdeps
    files = set(proofdeps.lead_files(ld)) | {str(ld.get("function_at") or "").rpartition(":")[0]}
    ans = rec.get("answer") or {}
    if ans.get("route") != "package":  # source_identity covers the entire package, including additions
        files.update((rec.get("built") or {}).get("files") or [])
    files.add(str(ans.get("file") or ""))
    files.update(rec.get("reads") or [])
    files |= {str(s.get("replaces") or "").rpartition(":")[0] for s in ans.get("stand_ins") or [] if isinstance(s, dict)}
    files |= {str(f.get("file") or ans.get("file") or "") for f in ans.get("fix") or [] if isinstance(f, dict)}
    files |= {str(c.get("intent") or "").rpartition(":")[0] for c in ans.get("cases") or [] if isinstance(c, dict)}
    from .exec import policy
    from .families.isolate import ENV_FILE
    # Restrict agent paths to repository files and exclude environment and key files.
    paths = proofdeps.read_files(root, files)
    safe = [f for f in paths if not ENV_FILE.search(f.lower()) and not f.lower().endswith(".env") and (Path(root) / f).is_file()]
    context = [PROMPT_VERSION, REVIEW_VERSION, policy(root)["level"], _lead_json(ld)]
    if ans.get("route") == "package" or rec.get("package_unavailable"):
        from .generalpackage import source_identity
        identity = source_identity(root, ld)
        if identity == "unavailable":
            return ""
        context.append(identity)
    return proofdeps.digest(root, safe, context)


# --- which leads ---------------------------------------------------------------------------------------------------------

def pick(out_dir: Path, st: dict, only: list[str] | None = None) -> tuple[list[dict], dict[str, str]]:
    """The general leads to prove, best first (asked by id, worth doing, confidence), and the ones left with why."""
    from . import generalbrowser, hunt
    v = hunt.view(out_dir)
    if not v:
        return [], {}
    want = {x.strip() for x in str(st.get("general_prove_matters") or "worth_doing").split(",")}
    from . import prowner
    sc = prowner.scope(out_dir)
    left: dict[str, str] = {}
    out = []
    for ld in v["leads"]:
        if ld.get("pass") != "general" or (only and ld["id"] not in only):
            continue
        t = ld.get("taken") or {}
        if t.get("kind") and t.get("from") != "general_prover":
            left[ld["id"]] = f"measured by the {t['kind']} kind's rule"
            continue
        if ld.get("same_as"):       # the database pass's lead at the same sites: proved once, there (generalhunt.same_bug)
            left[ld["id"]] = f"the same bug as {ld['same_as']}: proved once, there"
            continue
        if ld.get("vertical") in NOT_PROVED:
            left[ld["id"]] = NOT_PROVED[ld["vertical"]]
            continue
        browser = generalbrowser.eligible(ld)
        if ld.get("proof_route") == "none" and not browser:
            left[ld["id"]] = "no proof route: the hunt says nothing a sandbox could run would show it"
            continue
        where = str(ld.get("function_at") or ld.get("act_at") or "").rpartition(":")[0]
        if not generalnode.lang_of(where) and not browser:
            left[ld["id"]] = f"no proof route for {Path(where).suffix or 'this file'} yet: supported languages are Python, TypeScript, JavaScript, Go, Rust and Java"
            continue
        if not only and (why := prowner.not_proved(sc, ld, st)):
            left[ld["id"]] = why
            continue
        if not only and "all" not in want and (ld.get("matters") or "negligible") not in want:
            left[ld["id"]] = f"rated {ld.get('matters') or 'unrated'} by the hunt ([hunt] general_prove_matters); prove it on demand: codecop prove --lead {ld['id']}"
            continue
        out.append(ld)
    out.sort(key=lambda ld: (0 if ld.get("matters") == "worth_doing" else 1, {"high": 0, "medium": 1}.get(ld.get("confidence"), 2)))
    from .prover import capped
    out, left = capped(out, left, int(st["general_max_prove_leads"]), st.get("general_plan_cap"), "[hunt] general_max_prove_leads")
    for ld in v["leads"]:
        if ld.get("pinned_by_test") and ld["id"] in left:
            left[ld["id"]] += f"; a repository test expects the current behaviour ({ld['pinned_by_test']}): a question for the owner"
    from .sizeplan import keep_leads
    out, left = keep_leads(out_dir, out, left)      # a step of the size plan: its own area's leads
    return out, left


def todo(out_dir: Path, st: dict) -> list[dict]:
    """The picked general leads with no stored record: what the general prover would pay for."""
    leads, _ = pick(out_dir, st)
    doc = load(out_dir)
    return [ld for ld in leads if not (doc["leads"].get(key_of(ld)) or {}).get("answer")]


NO_ROUTE = "No general verification budget reserved. No supported entry point was found in this inventory."


def has_route(out_dir: Path) -> bool:
    """Allow proof budget for snippets, package-only languages and browsers."""
    from .discover.base import is_test_path
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError):
        return True
    files = [str(x.get("file") or "") for k in ("entry_points", "call_sites", "outbound_calls") for x in inv.get(k) or []
             if isinstance(x, dict) and x.get("kind") != "test"]
    files = [f for f in files if f and not is_test_path(f)]
    from .generalbrowser import eligible
    return not files or any(generalnode.lang_of(f) or eligible({"function_at": f + ":1"}) for f in files)


def queue_items(out_dir: Path, st: dict) -> list[dict]:
    """The general prover's budget items, one per lead, planned and kept first with the replica prover's, best first
    across both (budget.lead_score): with a stored pass, each picked lead with no stored record; before it answers,
    `[hunt] general_prove_plan_leads` leads (at most general_max_prove_leads)."""
    from . import generalhunt
    if not generalhunt.on(st) or not st.get("general_prove") or not int(st["general_max_prove_leads"]):
        return []
    why = "reproduce the failure and review the test, then verify any proposed repair"
    if generalhunt.answered(out_dir):
        return [budget.item("prove_general", ld["id"], label=f"proof of general lead {ld['id']}: {str(ld.get('title') or '')[:80]}",
                            path=True, score=budget.lead_score(i, ld), why=why) for i, ld in enumerate(todo(out_dir, st))]
    if not has_route(out_dir):
        return []           # its leads stay proposed, not measured; the hunt still runs (NO_ROUTE, said in the plan)
    n = min(int(st["general_prove_plan_leads"]), int(st["general_max_prove_leads"]))
    return [budget.item("prove_general", f"general-{i}", label="proof of a general lead rated worth doing (known once it answers)",
                        path=True, score=budget.lead_score(i), why=why) for i in range(1, n + 1)]


# --- the spec: lift, gates -----------------------------------------------------------------------------------------------

def _json(text):
    try:
        return True, json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return False, None


def _texts(root: Path, ans: dict) -> tuple[dict, list[str]]:
    """The fixed files' texts (each `old` must occur exactly once) and the problems."""
    from .discover.base import read_text
    from .families.isolate import ENV_FILE
    texts, problems = {}, []
    for r in ans.get("fix") or []:
        f = str(r.get("file") or ans.get("file") or "")
        path = (Path(root) / f).resolve()
        if Path(root).resolve() not in path.parents or ENV_FILE.search(path.as_posix().lower()) or path.name.endswith(".env"):
            problems.append("fix: invalid source path")
            continue
        src = texts.get(f) if f in texts else read_text(path)
        if src is None:
            problems.append(f"fix: {f} does not exist")
            continue
        n = src.count(str(r.get("old") or "\0"))
        if n != 1:
            problems.append(f"fix: the old text occurs {n} times in {f}, not once: {str(r.get('old'))[:120]!r}")
            continue
        texts[f] = src.replace(str(r["old"]), str(r.get("new") or ""))
    return texts, problems


def _snippet(code: str, prelude: str, driver: str) -> str:
    lines = code.splitlines()
    future = [ln for ln in lines if ln.startswith("from __future__")]
    rest = [ln for ln in lines if not ln.startswith("from __future__")]
    return "\n".join(future + ["", prelude.strip(), "", *rest, "", driver.strip(), ""])


def _defined(code: str) -> set[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    out = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, (ast.Assign, ast.AnnAssign)):
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                out |= {x.id for x in ast.walk(t) if isinstance(x, ast.Name)}
    return out


def _touches(code: str, names: set[str]) -> list[str]:
    """Where driver or prelude code rebinds or changes a lifted name: `X = ...`, `def X`, `X.attr = ...`, `setattr(X, ...)`."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"does not parse: {e.msg} (line {e.lineno})"]
    out = []
    for n in ast.walk(tree):
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AnnAssign, ast.AugAssign)) else []
        for t in targets:
            base = t
            while isinstance(base, (ast.Attribute, ast.Subscript)):
                base = base.value
            if isinstance(base, ast.Name) and base.id in names and isinstance(t, (ast.Attribute, ast.Subscript)):
                out.append(f"sets {ast.unparse(t)} (line {n.lineno})")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("setattr", "delattr") and n.args \
                and isinstance(n.args[0], ast.Name) and n.args[0].id in names:
            out.append(f"{n.func.id}({n.args[0].id}, ...) (line {n.lineno})")
    out += [f"defines {x}" for x in sorted(_defined(code) & names)]
    return out


def _settings_value(name: str, at: str, text: str) -> bool:
    """A framework's settings object (Django's `django.conf.settings`) stood in for at a value of the settings module: the
    module never names `settings` itself, its values are its upper-case assignments. Only that name, only a file of a
    settings module (settings.py or a settings/ package), only a line that assigns such a value."""
    path, _, line = at.rpartition(":")
    parts = Path(path).with_suffix("").parts
    if name != "settings" or not path.endswith(".py") or "settings" not in parts or not line.isdigit():
        return False
    rows = text.splitlines()
    n = int(line)
    return 0 < n <= len(rows) and bool(re.match(r"\s*[A-Z][A-Z0-9_]*\s*(:[^=]*)?=(?!=)", rows[n - 1]))


def build(root: Path, ans: dict, st: dict) -> tuple[dict, list[str]]:
    """The two snippets (the code as it is, and fixed) and the gates' problems. Gates: a known route; the file and names;
    every stand-in cites a line that exists and names it; at least one trigger case with an intended output and one
    control; every case and output parses; the fix's old text occurs once, in a lifted file, and changes the lifted code;
    the driver defines scenario() and never rebinds or changes a lifted name."""
    from .heat import cited
    from .lift import lift
    problems = []
    if ans.get("route") not in ROUTES:
        problems.append(f"route must be one of {', '.join(ROUTES)}")
    file, names = str(ans.get("file") or ""), [str(n) for n in ans.get("names") or [] if n]
    if not file or not names:
        return {}, problems + ["file and names are required"]
    stand = []
    stubbed = {str(x) for x in ans.get("stubbed") or []}
    lang = generalnode.lang_of(file) or "python"
    if lang in compiled.IMAGES:
        return {}, [f"{lang} requires the package route"]
    for s in ans.get("stand_ins") or []:
        name, at = str(s.get("name") or ""), str(s.get("replaces") or "")
        got = cited(root, at)
        if "." in name and (lang == "go" or name.split(".")[0] in {m.split(".")[0] for m in stubbed}) and \
                all(p.isidentifier() for p in name.split(".")):
            # a name of a module the prelude stands in for (`stubbed`): the lifted import line reads it, nothing to leave out;
            # in Go, a third-party `alias.Name` (renamed alias_Name) or a repository `pkg.Name`
            if not got:
                problems.append(f"stand-in {name}: its cite {at!r} is not a line of the repository")
            if lang == "go":
                stand.append(name)
            continue
        if not name.replace("$", "_").isidentifier():
            problems.append(f"stand-in {name!r} is not a name")
        elif not got:
            problems.append(f"stand-in {name}: its cite {at!r} is not a line of the repository")
        else:
            from .discover.base import read_text
            text = read_text(Path(root) / got.rpartition(':')[0]) or ""
            if not re.search(rf"\b{re.escape(name)}\b", text) and not _settings_value(name, got, text):
                problems.append(f"stand-in {name}: {got} is in a file that never names it")
        stand.append(name)
    cases = ans.get("cases") or []
    trig = [c for c in cases if not c.get("control")]
    if not any(c.get("expected") not in (None, "") for c in trig) or not any(c.get("control") for c in cases):
        problems.append("at least one trigger case with `expected` and one control case are needed")
    if len(cases) > int(st["general_max_cases"]):
        problems.append(f"{len(cases)} cases, more than [hunt] general_max_cases ({int(st['general_max_cases'])})")
    for i, c in enumerate(cases):
        if not _json(c.get("case"))[0] or (c.get("expected") not in (None, "") and not _json(c.get("expected"))[0]):
            problems.append(f"case {i}: `case` or `expected` is not JSON text")
    more = [(str(m.get("file") or ""), str(m.get("name") or "")) for m in ans.get("more") or [] if isinstance(m, dict)]
    kw = dict(max_lines=int(st["general_lift_max_lines"]), max_depth=3, more=more, stand_ins=stand)
    node = lang == "node"
    side = {"node": generalnode, "go": generalgo}.get(lang)
    lift_of = (lambda texts=None: side.lift(root, ans, st, stand, texts)) if side else \
        (lambda texts=None: lift(root, file, names, texts=texts, **kw))
    defined, touches, snippet = (side.defined, side.touches, side.snippet) if side else (_defined, _touches, _snippet)
    old = lift_of()
    if "cannot" in old:
        return {}, problems + [f"the code could not be lifted: {old['cannot']} {old.get('why') or ''}".strip()]
    texts, fp = _texts(root, ans)
    problems += fp
    outside = sorted(set(texts) - set(old["spans"]))
    if outside:
        problems.append(f"the fix edits {', '.join(outside)}, which the run does not lift")
    new = lift_of(texts) if texts else old
    if "cannot" in new:
        return {}, problems + [f"the fixed code could not be lifted: {new['cannot']} {new.get('why') or ''}".strip()]
    if texts and new["sha256"] == old["sha256"]:
        problems.append("the fix does not change the lifted code")
    lifted = defined(old["code"]) - set(stand)
    driver, prelude = str(ans.get("driver") or ""), str(ans.get("prelude") or "")
    if "scenario" not in defined(driver):
        problems.append("the driver defines no scenario(case)")
    for where, code in (("driver", driver), ("prelude", prelude)):
        problems += [f"the {where} changes the repository's code: {t}" for t in touches(code, lifted)]
    imports = sorted((set(old["imports"]) | set(new["imports"])) - stubbed)
    if node:
        problems += generalnode.packages_problem(imports)
    if lang == "go":
        problems += generalgo.packages_problem({**old["third_party"], **new["third_party"]}, stand, stubbed)
    return {"old": snippet(old["code"], prelude, driver), "new": snippet(new["code"], prelude, driver) if texts else None, "imports": imports,
            "lines": old["lines"], "files": sorted(old["spans"]), "spans": old["spans"], "sha_old": old["sha256"],
            "sha_new": new["sha256"], "lang": lang}, problems


# --- the measurement ------------------------------------------------------------------------------------------------------

def _value(text: str):
    try:
        return json.loads(json.dumps(ast.literal_eval(text)))
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return text


_ADDR = re.compile(r"0x[0-9a-fA-F]+")       # an object's address in a repr: not an output


def measure(ex, built: dict, cases: list[dict], ref: str) -> dict:
    """Two exec-container runs of op diff_pair, each against a sentinel (every output): the code as it is, then the code as
    fixed. Each version runs in a process of its own: two preludes in one process share sys.modules, so a stubbed module
    the code imports when it is called would be the other version's, with the other version's fakes and data.
    {ok, code, exc, rows, verdict, seconds}."""
    values = [_json(c.get("case"))[1] for c in cases]
    node, go = built.get("lang") == "node", built.get("lang") == "go"
    plan = {"func": "scenario", "params": [{"name": "case"}], "inputs": [{"a": [v]} for v in values], "examples": len(cases),
            "text_chars": TEXT_CHARS, **({"typescript": True} if node else {})}

    def run(code: str, tag: str) -> dict:
        if built.get("package"):
            from . import generalpackage
            return generalpackage.execute(ex, built, tag, plan, ref)
        if go:      # one program per run: each call of it is a process of its own (exec_harness/parent.go)
            return ex.run(op="diff_pair", plan=plan, snippet=code, imports=[], proof_level="snippet", purpose="exec",
                          ref=f"{ref}:{tag}", finding=ref, lang="go")
        return ex.run(op="diff_pair", plan=plan, snippet=generalnode.SENTINEL if node else SENTINEL,
                      extra_files={generalnode.SNIPPET_OLD if node else "codecop_snippet_old.py": code}, imports=built["imports"],
                      proof_level="snippet", purpose="exec", ref=f"{ref}:{tag}", finding=ref, lang="node" if node else "python")
    runs = {}
    for tag, code in (("before", built["old"]), ("after", built["new"])):
        if tag == "after" and code is None:
            break
        r = run(code, tag)
        runs[tag] = {k: r.get(k) for k in ("ok", "reason", "code", "exc", "seconds")} | {"audit": (r.get("ran") or {}).get("audit")}
        if not r.get("ok"):
            if tag == "after":
                break  # retain a complete baseline even if compiling/running the patch failed
            return {"ok": False, "reason": r.get("reason") or "", "code": r.get("code") or "", "exc": r.get("exc") or "", "runs": runs,
                    **({"detail": r["detail"]} if r.get("detail") else {})}
        runs[tag]["data"] = (r.get("result") or {}).get("data") or {}
    before = {int(e["i"]): e for e in runs["before"]["data"].get("examples") or []}
    after = {int(e["i"]): e for e in runs.get("after", {}).get("data", {}).get("examples") or []}

    def complete(outputs):
        return all(isinstance((outputs.get(i) or {}).get("old"), dict) and "text" in outputs[i]["old"]
                   for i in range(len(cases)))

    if not complete(before):
        return {"ok": False, "reason": "incomplete baseline", "code": "missing_output"}
    compared = "after" in runs and complete(after)

    def out(e: dict):
        return ("raised " + e["old"]["text"]) if e.get("old_raised") else (generalnode.value if node or go or built.get("lang") in compiled.IMAGES else _value)((e.get("old") or {}).get("text") or "")
    def normalized(value):
        return json.loads(_ADDR.sub("0x", json.dumps(value, default=str)))

    rows, long_, after_long = [], 0, 0
    for i, c in enumerate(cases):
        b, a = before.get(i) or {}, after.get(i) or {}
        long_ += int(b.get("old_chars") or 0) > TEXT_CHARS
        after_long += int(a.get("old_chars") or 0) > TEXT_CHARS
        out_b, out_a = out(b), out(a) if compared else None
        exp = _json(c.get("expected"))[1] if c.get("expected") not in (None, "") else None
        rows.append({"i": i, "control": bool(c.get("control")), "case": values[i], "expected": exp, "before": out_b, "after": out_a,
                     "differs": compared and not same(normalized(out_b), normalized(out_a))})
    trig = [r for r in rows if not r["control"] and cases[r["i"]].get("expected") not in (None, "")]
    ctrl = [r for r in rows if r["control"]]
    compared = compared and not after_long
    v = {"repair_attempted": built["new"] is not None, "trigger_cases": len(trig), "control_cases": len(ctrl),
         "wrong_before": sum(not same(r["before"], r["expected"]) for r in trig),
         "wrong_after": sum(not same(r["after"], r["expected"]) for r in trig) if compared else None,
         "controls_changed": sum(r["differs"] for r in ctrl) if compared else None,
         "too_long": long_}
    v["bug_shown"] = v["wrong_before"] > 0
    v["fixed"] = v["bug_shown"] and v["wrong_after"] == 0
    v["same"] = bool(ctrl) and compared and v["controls_changed"] == 0
    v["proven"] = v["fixed"] and v["same"] and not long_
    return {"ok": True, "rows": rows, "verdict": v, "runs": {k: {x: y for x, y in r.items() if x != "data"} for k, r in runs.items()},
            "seconds": round(sum(float(r.get("seconds") or 0) for r in runs.values()), 1)}


def numbers(m: dict) -> tuple[str, str]:
    v = (m or {}).get("verdict") or {}
    if not v.get("trigger_cases"):
        return "", ""
    n = v["trigger_cases"]
    if v.get("wrong_after") is None:
        return f"{v['wrong_before']} of {n} trigger cases wrong", "repair not measured"
    return (f"{v['wrong_before']} of {n} trigger cases wrong", f"{v['wrong_after']} of {n} wrong; "
            f"{v['controls_changed']} of {v['control_cases']} controls changed")


# --- the calls ------------------------------------------------------------------------------------------------------------

def _lead_json(ld: dict) -> str:
    keep = ("vertical", "title", "why", "trigger", "proof_sketch", "function_at", "function", "act_at", "entry_point", "more_at", "library",
            "inputs", "outside_calls", "expected", "actual", "proof_route", "pinned_by_test")
    return json.dumps({k: ld[k] for k in keep if ld.get(k) not in (None, "", [])}, indent=1, ensure_ascii=False)


def prove_prompt(ld: dict, st: dict, repair: str = "", root: Path | None = None) -> str:
    from .prover import handlers
    from .rank import load_prompt
    text = load_prompt("prove_general")
    if lang_of_lead(ld) in ("node", "go"):
        text = (generalnode if lang_of_lead(ld) == "node" else generalgo).prompt(text)
    return text.replace("{tool_calls}", str(int(st["general_prove_tool_calls"]))) \
        .replace("{lead}", _lead_json(ld)).replace("{repair}", repair).replace("{handlers}", handlers(root))


def lang_of_lead(ld: dict) -> str:
    return generalnode.lang_of(str(ld.get("function_at") or ld.get("act_at") or "").rpartition(":")[0])


def engine_of(ld: dict, rec: dict) -> str:
    if (rec.get("answer") or {}).get("route") == "browser":
        return "chromium"
    return generalnode.lang_of(str((rec.get("answer") or {}).get("file") or "")) or lang_of_lead(ld) or "python"


def _repair_text(answer: dict, problems: str) -> str:
    keep = {k: answer.get(k) for k in SPEC_KEYS if answer.get(k) not in (None, "", [])}
    return ("\n## Your previous run did not pass\nThe lift, the checker or the sandbox said:\n```\n" + problems[:3000] + "\n```\nYour "
            "previous answer is below. Read the code again where the message points, fix the run (stay faithful to the code: do not "
            "add or drop protections, and do not change the intended outputs to fit) and return the whole answer again.\n```json\n"
            + json.dumps(keep, ensure_ascii=False)[:24000] + "\n```\n")


def spec_text(answer: dict) -> str:
    """The run as the reviewer reads it (never the measurement)."""
    spec = {k: answer.get(k) for k in ("route", "file", "names", "more", "stand_ins", "stubbed", "cases", "fix", "fix_words", "assumptions", "pinned_by_test")
            if answer.get(k) not in (None, "", [])}
    parts = ["spec:\n```json\n" + json.dumps(spec, indent=1, ensure_ascii=False)[:20000] + "\n```"]
    ext, fence = {"rust": ("rs", "rust"), "java": ("java", "java"), "node": ("ts", "typescript"), "go": ("go", "go")}.get(generalnode.lang_of(str(answer.get("file") or "")), ("py", "python"))
    for k in ("prelude", "driver"):
        if answer.get(k):
            parts.append(f"{k}.{ext}:\n```{fence}\n{str(answer[k])[:12000]}\n```")
    if answer.get("notes"):
        parts.append("notes (the other agent's claims):\n```\n" + str(answer["notes"])[:3000] + "\n```")
    return "\n\n".join(parts)


def review_prompt(ld: dict, answer: dict, st: dict, root: Path | None = None) -> str:
    from .prover import handlers
    from .rank import load_prompt
    return load_prompt("stub_review").replace("{tool_calls}", str(int(st["general_review_tool_calls"]))) \
        .replace("{lead}", _lead_json(ld)).replace("{spec}", spec_text(answer)).replace("{handlers}", handlers(root))


# errors a correct program does not raise on an ordinary input: in a control case of the code as it is, a stand-in or the
# driver lacks what the code reads (the harness broke, not the code), so the run cannot judge the lead
HARNESS_ERRORS = re.compile(r"\b(AttributeError|NameError|ImportError|ModuleNotFoundError|UnboundLocalError|TypeError|ReferenceError|"
                            r"NilPointerError)\b")


def harness_broken(rows: list[dict]) -> list[dict]:
    """The control cases where the code as it is raised such an error (raised, or its name returned as data)."""
    def said(v) -> str:
        return v if isinstance(v, str) else json.dumps(v, default=str)
    return [r for r in rows if r.get("control") and HARNESS_ERRORS.search(said(r.get("before")))]


def _broken_text(rows: list[dict]) -> str:
    return (f"the code as it is raised in {len(rows)} control case(s), so a stand-in or the driver lacks what the code reads: "
            + "; ".join(f"case {r['i']} {json.dumps(r['case'], default=str)[:160]}: {json.dumps(r['before'], default=str)[:160]}"
                        for r in rows[:4]))


def has_intent(root: Path, ans: dict) -> bool:
    """Every trigger case cites where the repository states its intended output (a line that exists)."""
    from .heat import cited
    trig = [c for c in ans.get("cases") or [] if not c.get("control") and c.get("expected") not in (None, "")]
    return bool(trig) and all(cited(root, c.get("intent")) for c in trig)


def spec_hash(answer: dict) -> str:
    raw = json.dumps([{k: answer.get(k) for k in SPEC_KEYS + ("prelude", "driver")}, REVIEW_VERSION], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def review_of(output: dict | None, root: Path) -> dict:
    from .heat import cited
    from .prover import review_of as base
    rv = base(output, root)
    # Never let uncertainty about the driver become a question about product intent.
    rv.pop("after_fidelity")
    before, oracle = rv["before_fidelity"], rv["oracle_fidelity"]
    if before == "FAITHFUL" and oracle == "UNFAITHFUL" and not any(
            d["at"] and d["effect"] != "none" for d in rv["differences"]):
        oracle = rv["oracle_fidelity"] = "UNSURE"
    rv["verdict"] = oracle if before == "FAITHFUL" else before
    rv["repair"] = (output or {}).get("repair") if isinstance(output, dict) else None
    rv["pinned_by_test"] = cited(root, (output or {}).get("pinned_by_test")) if isinstance(output, dict) else ""
    return rv


def _ask(runner, purse, prompt: str, schema: dict, root: Path, tier: str, rec: dict, items: int = 1, lead: dict | None = None):
    from .prover import _ask as ask
    return ask(runner, purse, prompt, schema, root, tier, "prove_general", rec, items=items, lead=lead)


def prove_one(ld: dict, root: Path, out_dir: Path, runner, purse, st: dict, rec: dict | None, review_runner=None, log=None) -> dict:
    """One lead: ask (or reuse) the run, lift and gate it, measure it, repair once on a lift, gate or sandbox error, review it
    when the bug shows. Returns the lead's record: {answer, built, gates, measured, review, verdict, why, cost_usd, ...}."""
    from .agent import AgentError
    from . import generalbrowser, generalpackage
    from .exec import Exec
    say = log or (lambda t: None)
    rec = dict(rec or {})
    rec.setdefault("cost_usd", 0.0)
    rec["lead"] = ld["id"]
    previous = rec.pop("comparison", None) or {}
    ex = Exec.of(Path(root), Path(out_dir))
    from .exec import allows
    if not allows(ex.level, "snippet") and not (rec.get("measured") or {}).get("ok"):
        # a level that runs no repository code (a hosted prove job, a fork, [exec] level = replay): nothing asked, nothing spent
        rec.update(verdict="could_not_build", why=f"the exec level is {ex.level}: the function run needs snippets ([exec] level)")
        return rec
    if not rec.get("answer") and generalbrowser.eligible(ld):
        rec = generalbrowser.run(ld, root, out_dir, runner, purse, st, rec, log=say, review_runner=review_runner) or rec
        browser = rec.get("browser") or {}
        status = browser.get("status")
        if status in ("reproduced", "not_reproduced", "not_reviewed", "set_aside"):
            rec.update(answer={"route": "browser"}, verdict=status, why=browser.get("why") or browser.get("before"))
            rec.update(_flags(rec))
            return rec
        say(f"prove {ld['id']}: browser unavailable ({browser.get('why')})")
        site = str(ld.get("function_at") or ld.get("act_at") or "").rpartition(":")[0]
        if not lang_of_lead(ld) or ld.get("proof_route") == "none" or site.endswith((".jsx", ".tsx")):
            rec.update(verdict="could_not_build", why=browser.get("why") or "browser unavailable")
            return rec
    models = set(filter(None, (rec.get("model") or "").split(", ")))
    if not rec.get("answer") or not (rec.get("measured") or {}).get("ok"):
        repair, attempts = "", max(int(st["general_prove_attempts"]), 1)
        package = generalpackage.eligible(ex, Path(root), ld)
        package_only = lang_of_lead(ld) in compiled.IMAGES
        if package_only and not package:
            why = ("Package checks require the functions execution level" if not allows(ex.level, "function") else
                   "No supported package root for this source file")
            rec.update(verdict="could_not_build", why=why, package_unavailable=why)
            return rec
        for n in range(attempts):
            if not rec.get("answer") or n:
                try:
                    prompt = prove_prompt(ld, st, repair, Path(root))
                    if package:
                        prompt = prompt.partition("## How the sandbox runs it")[0] + generalpackage.prompt(root, ld)
                        prompt += verification.planning(root, out_dir, ld, reads=rec.setdefault("reads", []))
                    out, cost, model = _ask(runner, purse, prompt, SCHEMA, root, st["general_prove_tier"], rec,
                                            items=0 if repair else 1, lead=ld)
                except AgentError as e:
                    if n == 0:
                        rec.update(verdict="could_not_build", why=f"the prover was not asked or stopped: {str(e)[:200]}")
                        return rec
                    say(f"prove {ld['id']}: the repair call was not made ({str(e)[:120]})")
                    break
                rec["cost_usd"] = round(rec["cost_usd"] + cost, 4)
                models.add(model)
                rec["model"] = ", ".join(sorted(m for m in models if m))
                rec["calls"] = int(rec.get("calls") or 0) + 1
                rec["answer"] = out or {}
                rec.pop("measured", None)
            ans = rec["answer"]
            if ans.get("cannot_build"):
                if package and not package_only and n + 1 < attempts:
                    rec["package_unavailable"] = str(ans["cannot_build"])[:300]
                    package = False
                    repair = _repair_text(ans, "Real package unavailable. Try the isolated route only if faithful.")
                    continue
                rec.update(verdict="could_not_build", why="the prover: " + str(ans["cannot_build"])[:300])
                return rec
            m = None
            if package_only and ans.get("route") != "package":
                built, problems = {}, ["Use the package route for this language"]
            elif ans.get("route") == "package":
                built, problems, m = generalpackage.run(ex, Path(root), ld, ans, st, say)
                if problems or not m.get("ok"):
                    reason = m.get("package_note") or m.get("code") or m.get("reason") or "sandbox error"
                    rec["package_unavailable"] = (problems or [reason])[0][:300]
                    # Keep the package route for mistakes in a generated test. Missing dependencies
                    # or an unsupported package can still justify an isolated fallback.
                    package = (package_only or m.get("code") == "target_not_reached"
                               or (m.get("code") == "import_failed" and bool(m.get("detail")))
                               or (lang_of_lead(ld) == "node" and m.get("code") in ("dependency_missing", "import_failed"))
                               or bool(problems and not problems[0].startswith("package unavailable")))
                    if m.get("package_note"):
                        # Preserve setup diagnostics without triggering a driver retry.
                        m["detail"] = m["package_note"]
            else:
                built, problems = build(Path(root), ans, st)
                if problems and ans.get("fix"):
                    # A bad patch must never prevent exercising the unmodified code.
                    baseline, errors = build(Path(root), {**ans, "fix": []}, st)
                    if not errors:
                        baseline["repair_problem"] = problems[0][:200]
                        built, problems = baseline, []
            if ans.get("route") == "package" and not problems and m.get("ok"):
                rec.pop("package_unavailable", None)
            rec["built"] = {k: built[k] for k in ("lines", "files", "imports", "sha_old", "sha_new", "repair_problem", "generated_metadata") if k in built}
            rec["gates"] = {"passed": not problems, "problems": problems[:12]}
            if not problems:
                if m is None:
                    m = measure(ex, built, ans.get("cases") or [], f"{ans.get('file')}:{(ans.get('names') or [''])[0]}:{ld['id']}")
                rec["measured"] = m
                broke = harness_broken(m.get("rows") or []) if m.get("ok") else []
                if broke and n + 1 < attempts:    # the harness, not the code: the repair call gets the cases
                    problems = [_broken_text(broke) + ". Fix the prelude, stand-ins or driver (not the code, the fix or the cases)."]
                    say(f"prove {ld['id']}: attempt {n + 1}: the code as it is raised in {len(broke)} control case(s); repair asked")
                    repair = _repair_text(ans, "\n".join(problems))
                    continue
                if m.get("ok"):
                    break  # prioritize reviewing the failure over spending another call fixing a patch
                if m.get("code") == "go_target_excluded":
                    rec.update(verdict="could_not_build", why=m.get("detail") or "Go target excluded by build constraints")
                    return rec
                if m.get("reason") in ("exec_level", "budget_reached") or m.get("code") in ("runtime_not_available", "level"):
                    rec.update(verdict="could_not_build", why=f"the exec container did not run it: {m.get('reason')} {m.get('code')}".strip())
                    return rec
                problems = [f"the sandbox: {m.get('reason')} {m.get('code')} {m.get('exc') or ''}".strip()
                            + (f": {m['detail']}" if m.get("detail") else "")]
            if n + 1 < attempts:
                say(f"prove {ld['id']}: attempt {n + 1} did not pass ({problems[0][:120]})")
            repair = _repair_text(ans, "\n".join(problems))
        if not rec.get("gates"):
            rec.update(verdict="could_not_build", why=rec.get("package_unavailable") or "The test could not be built.")
            return rec
        if not rec["gates"].get("passed"):
            rec.update(verdict="set_aside" if rec.get("built") else "could_not_build",
                       why="a gate failed: " + "; ".join(rec["gates"]["problems"])[:400])
            return rec
        if not (rec.get("measured") or {}).get("ok"):
            m = rec.get("measured") or {}
            rec.update(verdict="could_not_build", why=f"the run stopped in the sandbox: {m.get('reason')} {m.get('code')} {m.get('detail') or m.get('exc') or ''}".strip()[:400])
            return rec
    v = rec["measured"]["verdict"]
    if v.get("too_long"):
        rec.update(verdict="could_not_build", why=f"{v['too_long']} output(s) longer than {TEXT_CHARS} characters: not compared")
        return rec
    broke = harness_broken(rec["measured"].get("rows") or [])
    if broke:
        rec.update(verdict="could_not_build", why=_broken_text(broke)[:300] + ": not judged")
        return rec
    if any(c.get("control") and c.get("expected") not in ("", None) and not same(r["before"], r["expected"])
           for c, r in zip(rec["answer"].get("cases") or [], rec["measured"].get("rows") or [])):
        rec.update(verdict="set_aside", why="The unmodified code failed the expected control. Check the test setup.")
        return rec
    if not v.get("bug_shown"):
        rec.update(verdict="not_reproduced", why="every trigger case gave the intended output: the sandbox did not show the bug")
        return rec
    h = spec_hash(rec["answer"])
    if (rec.get("review") or {}).get("hash") != h:
        rec.pop("review", None)
        if st.get("general_review", True) and review_runner is not None:
            try:
                out, cost, model = _ask(review_runner, purse, review_prompt(ld, rec["answer"], st, Path(root)), REVIEW_SCHEMA, root,
                                        st["general_review_tier"], rec, items=0, lead=ld)
                rec["cost_usd"] = round(rec["cost_usd"] + cost, 4)
                rec["calls"] = int(rec.get("calls") or 0) + 1
                rec["review"] = {**review_of(out, Path(root)), "hash": h, "model": model, "cost_usd": round(cost, 4), "version": REVIEW_VERSION}
            except AgentError as e:
                say(f"prove {ld['id']}: the review was not asked ({str(e)[:120]})")
    from . import basereplay, changed
    judged = judge(ld, rec, Path(root))
    base = (changed.ACTIVE or {}).get("base")
    if base and judged.get("reproduced") and judged["answer"].get("route") == "package":
        signature = hashlib.sha256(json.dumps(["base-v2", spec_hash(judged["answer"]), judged["measured"].get("rows")],
                                              sort_keys=True).encode()).hexdigest()[:16]
        if previous.get("base") == base and previous.get("signature") == signature and previous.get("origin") != "unknown":
            judged["comparison"] = previous
        else:
            judged["comparison"] = {**basereplay.compare(root, base, ex, ld, judged, st, say), "signature": signature}
        say(f"prove {ld['id']}: merge base {base[:10]} · {judged['comparison']['origin']}")
    return judged


def judge(ld: dict, rec: dict, root: Path) -> dict:
    """The verdict of a measured record that showed the bug: never proven without the reviewer's FAITHFUL; a repository test
    that pins the behaviour makes it a question for the owner."""
    from .heat import cited
    v, rv = rec["measured"]["verdict"], rec.get("review") or {}
    # Only an exact test reference pins the disputed result. Agents sometimes describe unrelated
    # controls in this field. The independent reviewer sees the raw claim and checks the contract.
    def pin(value):
        return cited(root, value) if re.fullmatch(r"[^\s:]+:\d+", str(value or "").strip()) else ""
    pinned = rv.get("pinned_by_test") or pin((rec.get("answer") or {}).get("pinned_by_test")) or pin(ld.get("pinned_by_test"))
    rec.pop("intent_at", None)
    rec.pop("owner", None)
    rec.pop("pinned_by_test", None)
    if not rv:
        rec.update(verdict="not_reviewed", why="measured; the stand-in review did not run (budget, or [hunt] general_review off)")
    elif rv.get("before_fidelity") == "FAITHFUL" and rv.get("oracle_fidelity") == "UNSURE" and not pinned:
        rec.update(verdict="owner_question", owner="intent",
                   why="The reviewer confirmed the execution path but could not establish the expected result.")
    elif rv["verdict"] != "FAITHFUL" and not (pinned and rv.get("before_fidelity") == "FAITHFUL"):
        first = next((d for d in rv["differences"] if d["effect"] != "none"), (rv["differences"] or [{}])[0])
        rec.update(verdict="set_aside", why=f"the review said {rv['verdict']}" + (f": {first.get('what', '')[:240]}" if first else ""))
    elif pinned:
        for case, row in zip((rec.get("answer") or {}).get("cases") or [], rec["measured"].get("rows") or []):
            if not row.get("control") and not same(row.get("before"), row.get("expected")):
                rec["intent_at"] = pin(case.get("intent"))
                break
        rec.update(verdict="owner_question", pinned_by_test=pinned, owner="test",
                   why=f"The reviewer cited {pinned}. Verify what it actually asserts before accepting or dismissing this mismatch.")
    elif not has_intent(root, rec.get("answer") or {}):
        # the intended output is the prover's own unless the repository states it: a question for the owner, never a bug
        rec.update(verdict="owner_question", owner="intent",
                   why="measured and reviewed, but no trigger case cites a line of the repository that states its intended output "
                       "(code, test, docstring or schema constraint): intended or a bug?")
    elif not v.get("repair_attempted", True):
        rec.update(verdict="reproduced", why="Failure reproduced against the repository contract. No repair was measured.")
    elif rv.get("repair") != "SAFE" and v.get("repair_attempted"):
        rec.update(verdict="reproduced", why="Failure reproduced. The reviewer did not approve the proposed repair.")
    elif v.get("repair_attempted") and v.get("wrong_after") is None:
        rec.update(verdict="fix_not_proven", why="Failure reproduced. The repair did not produce comparable results.")
    elif v.get("proven"):
        rec.update(verdict="proven", why="Failure reproduced. The repair passed every trigger and control and the independent review.")
    else:
        rec.update(verdict="fix_not_proven", why="bug shown; the fix " + ("did not remove it" if not v.get("fixed") else "changed a control's output"))
    rec.update(_flags(rec))
    return rec


# --- the finding ----------------------------------------------------------------------------------------------------------

def _flags(rec: dict) -> dict:
    return {"reproduced": rec.get("verdict") in ("proven", "reproduced", "fix_not_proven"),
            "repair_verified": rec.get("verdict") == "proven"}


def _observation(row: dict) -> str:
    """Show a differing field rather than two identical prefixes of large JSON results."""
    if not row:
        return ""
    actual, expected = row["before"], row["expected"]
    field = ""
    if isinstance(actual, dict) and isinstance(expected, dict):
        for key, value in expected.items():
            if key in actual and not same(actual[key], value):
                field = f" for {json.dumps(key)[:36]}"
                actual, expected = actual[key], value
                break
    def short(value):
        text = json.dumps(value)
        return text if len(text) <= 48 else text[:46] + "…"
    a, b = short(actual), short(expected)
    if a == b:
        return f"The results differ{field}. See the trigger in the run details. "
    trigger = f"Input {short(row['case'])}. " if "case" in row else ""
    return f"{trigger}Observed {a}{field}. The scenario assumed {b}. "


def finding_of(ld: dict, rec: dict) -> dict:
    """The lead's finding in the transaction kind's stage, as the replica prover's (existing labels only; scenario `general`):
      proven            fixed / verified: a Correctness bug
      fix_not_proven    blocked / fix_results_differ (a control changed) or no_gain_measured (not fixed)
      owner_question    not_judged / transaction.test_pins_it: a question for the owner (a check), never a bug
      not_reviewed      not_judged / measured_not_reviewed
      not_reproduced    nothing_to_gain / transaction.not_reproduced
      set_aside, could_not_build   not_judged / transaction.claimed: proposed, not measured, with the reason."""
    from .kinds import finding, measure, outcome, proof, sameness
    m = rec.get("measured") or {}
    v = m.get("verdict") or {}
    verdict = rec.get("verdict") or "could_not_build"
    state, reason = {"proven": ("fixed", "verified"), "not_reviewed": ("not_judged", "measured_not_reviewed"),
                     "not_reproduced": ("nothing_to_gain", "transaction.not_reproduced"),
                     "owner_question": ("not_judged", "transaction.intent_not_stated" if rec.get("owner") == "intent" else "transaction.test_pins_it"),
                     "reproduced": ("blocked", "review_fix_not_proven" if v.get("repair_attempted") else "no_variant_proposed"),
                     "fix_not_proven": ("blocked", "fix_results_differ" if v.get("fixed") else "no_gain_measured")}.get(
        verdict, ("not_judged", "transaction.claimed"))
    ans = rec.get("answer") or {}
    before, after = numbers(m) if m.get("ok") else ("", "")
    browser = rec.get("browser") or {}
    web = ans.get("route") == "browser"
    if web:
        before, after = browser.get("before", ""), "repair not measured"
    ev = {**_flags(rec), "prover": VERDICT_WORDS.get(verdict, verdict), "why": str(rec.get("why") or "")[:400]}
    if before:
        ev["before"], ev["after"] = before, after
    if web and browser.get("review"):
        ev["review"] = browser["review"].get("verdict")
    if rec.get("review"):
        ev["review"] = rec["review"]["verdict"]
    if (rec.get("gates") or {}).get("problems"):
        ev["gates"] = rec["gates"]["problems"][:3]
    if rec.get("comparison"):
        ev["change_origin"] = rec["comparison"]["origin"]
    if m.get("target_execution"):
        ev["target_execution"] = m["target_execution"]
    if rec.get("scenario_replayed"):
        ev["scenario_replayed"] = True
    if verdict == "owner_question":
        row = next((r for r in m.get("rows") or [] if not r.get("control") and not same(r.get("before"), r.get("expected"))), {})
        observation = _observation(row)
        if rec.get("owner") == "test":
            test, intent = rec.get("pinned_by_test"), rec.get("intent_at")
            refs = f"Compare {test} with {intent}" if intent and intent != test else f"Check {test}"
            ev["check"] = f"{refs}. {observation}Which result is intended? Run the test and cite the assertion."
        else:
            ref = next((d["at"] for d in rec.get("review", {}).get("differences", []) if d.get("at")), "")
            ev["check"] = observation + "Which result is intended? " + (f"Check {ref} and cite the contract." if ref else "Cite a test or contract.")
    measured = bool(m.get("ok")) and v.get("trigger_cases")
    measures = [measure("wrong_results", "cases", v["wrong_before"], v["wrong_after"], of=v["trigger_cases"])] if measured and verdict != "owner_question" else []
    comparison = sameness("same_output", v.get("same"), compared=v.get("control_cases"), differed=v.get("controls_changed"),
                    basis="the control inputs give the same output with the fix") if measured and v.get("wrong_after") is not None else None
    route = ans.get("route")
    measured = measured or (web and bool(browser.get("artifacts")))
    statements = {"package": "real package", "browser": "browser interaction"}.get(route, "lifted")
    p = proof(source="sandbox" if measured else "claimed", measures=measures, same=comparison,
              level=("function" if route in ("package", "browser") else "snippet") if measured else "",
              runtime={"engine": "chromium" if web else engine_of(ld, rec), "version": "render sandbox" if web else "exec container",
                       "settings": {"network": "none"}} if measured else None,
              schedule={"statements": statements, "stand_ins": ", ".join(str(s.get("name")) for s in ans.get("stand_ins") or [])[:200],
                        "cases": "1 trigger, 1 control" if web else f"{v.get('trigger_cases', 0)} trigger, {v.get('control_cases', 0)} control"} if measured else None,
              inputs={"family": "the trigger and control cases the prover wrote", "typical": "stated per case",
                      "observed": "not measured in production"})
    at = ld.get("act_at") or ld.get("function_at") or ld.get("entry_point") or ":0"
    file, _, line = str(at).rpartition(":")
    assumptions = ([str(ans["likelihood"]).strip()[:300]] if str(ans.get("likelihood") or "").strip() else []) \
        + [str(a)[:200] for a in ans.get("assumptions") or []][:8] + [c for c in (rec.get("review") or {}).get("caveats") or []][:4]
    run_doc = {**_flags(rec), **({"comparison": rec["comparison"]} if rec.get("comparison") else {}), **({"browser": browser} if browser else {}),
               **({"package_unavailable": rec["package_unavailable"]} if rec.get("package_unavailable") else {}), "lead": ld["id"], "verdict": verdict, "route": ans.get("route"), "engine": engine_of(ld, rec),
               "files": files_of(ans), "rows": (m.get("rows") or [])[:40], "notes": str(ans.get("notes") or "")[:3000],
               "gates": rec.get("gates"), "lifted": rec.get("built"),
               "review": {k: x for k, x in (rec.get("review") or {}).items() if k in ("verdict", "before_fidelity", "oracle_fidelity", "repair", "differences", "caveats", "model", "pinned_by_test")},
               "cost_usd": rec.get("cost_usd"), "model": rec.get("model")}
    o = outcome("transaction", state, reason, source="sandbox" if measured else "claimed", evidence=ev)
    return finding("transaction", id=f"general-{key_of(ld)[:10]}", title=str(ld.get("title") or "")[:200],
                   site={"file": file, "line": int(line) if line.isdigit() else 0, "symbol": str(ld.get("function") or "")[:80]},
                   outcome=o, proof=p, harm="correctness", severity="high" if state == "fixed" else "medium" if state == "blocked" else "low",
                   confidence="medium", summary=str(ld.get("why") or "")[:300],
                   fix={"change": "general_fix", "after": str(ans.get("fix_words") or "")[:400]} if ans.get("fix_words") and verdict == "proven" else None,
                   extra={"scenario": "general", "engine": engine_of(ld, rec), "statements": statements, "source": "hunt",
                          **({"evidence": {"artifacts": browser["artifacts"]}} if web and browser.get("artifacts") else {}), "hunt": ld["id"],
                          "vertical": ld.get("vertical") or "", "assumptions": assumptions[:10], "general": run_doc})


def files_of(ans: dict) -> dict:
    """The run as text files (the console shows them on the lead)."""
    out = {}
    if ans.get("prelude"):
        out["prelude"] = str(ans["prelude"])
    if ans.get("driver"):
        out["driver"] = str(ans["driver"])
    if ans.get("cases"):
        out["cases"] = json.dumps(ans["cases"], indent=1, ensure_ascii=False)
    if ans.get("fix"):
        out["fix"] = "\n\n".join(f"# {f.get('file') or ans.get('file')}\n- " + str(f.get("old")).replace("\n", "\n- ") + "\n+ "
                                 + str(f.get("new")).replace("\n", "\n+ ") for f in ans["fix"] if isinstance(f, dict))
    if ans.get("stand_ins"):
        out["stand_ins"] = "\n".join(f"{s.get('name')}: replaces {s.get('replaces')}; {s.get('behaves') or ''}" for s in ans["stand_ins"]
                                     if isinstance(s, dict))
    return {k: v[:12000] for k, v in out.items()}


# --- the stage ------------------------------------------------------------------------------------------------------------

def run(root: Path, out_dir: Path, runner, st: dict, *, only: list[str] | None = None, fresh: bool | set[str] = False, review_runner=None,
        log=None) -> dict:
    """Prove the picked general leads (agent calls side by side up to general_prove_parallel; the exec container runs as
    exec.py allows), write prove_general.json, the findings into the transaction kind's stage and each lead's `taken`/`proof`
    into hunt.json. Returns prove_general.json."""
    from .prover import Purse
    from .verdicts import wants_fresh
    say = log or (lambda t: None)
    root, out_dir = Path(root), Path(out_dir)
    leads, left = pick(out_dir, st, only)
    doc = load(out_dir)
    doc.update(schema_version=1, prompt_version=PROMPT_VERSION, review_version=REVIEW_VERSION)
    purse = Purse(float(st["general_prove_budget_usd"]), float(st["general_prove_call_usd"]))
    lock = threading.Lock()

    def one(ld: dict) -> None:
        k = key_of(ld)
        with lock:
            prev = doc["leads"].get(k)
        target = (ld.get("function_at") or ld.get("act_at") or "").rpartition(":")[0]
        refresh = wants_fresh(fresh, ref=ld["id"], label=k, file=target)
        replay = not prev and not refresh
        if replay:
            prev = scenario_memory.recall(root, ld)
        if prev and (refresh or prev.get("browser") or not prev.get("deps") or prev["deps"] != _deps(root, ld, prev)):
            prev = None
        if prev and replay:
            prev["scenario_replayed"] = True
            say(f"prove {ld['id']}: rerunning a saved package scenario")
        t0 = time.monotonic()
        try:
            rec = prove_one(ld, root, out_dir, runner, purse, st, prev, review_runner=review_runner or runner, log=say)
        except Exception as e:      # noqa: BLE001 -- one lead must not lose the others
            rec = {**(prev or {}), "lead": ld["id"], "verdict": "could_not_build", "why": f"internal error: {type(e).__name__}: {str(e)[:200]}"}
        rec.update(_flags(rec))
        rec.update(seconds=round(time.monotonic() - t0, 1), at=now())
        if rec.get("answer"):
            rec["deps"] = _deps(root, ld, rec)
            scenario_memory.remember(root, ld, rec)
        with lock:
            doc["leads"][k] = rec
            save(out_dir, doc)
        say(f"prove {ld['id']}: {VERDICT_WORDS.get(rec.get('verdict'), rec.get('verdict'))} ({str(rec.get('why') or '')[:140]}), "
            f"est. ${float(rec.get('cost_usd') or 0):.2f}")
    with ThreadPoolExecutor(max(int(st["general_prove_parallel"]), 1)) as ex:
        list(ex.map(one, leads))
    from .prover import merged_left
    doc["left"] = merged_left(doc.get("left"), left, leads, only)
    doc["cost_usd"] = round(purse.spent, 4)
    save(out_dir, doc)
    attach(out_dir, doc)
    return doc


def attach(out_dir: Path, doc: dict | None = None) -> int:
    """The stored general proofs into the transaction kind's stage file (scenario `general`, replacing earlier ones) and
    into hunt.json (`taken`, `proof`, or `not_proved` with why). No spend; run after any stage that rewrites either."""
    from . import hunt
    from .kinds import pipeline
    doc = doc or load(out_dir)
    h = hunt.load(out_dir)
    if not h or not any(ld.get("pass") == "general" for ld in h["leads"]):
        return 0
    stage = pipeline.load(out_dir, "transaction") or {"schema_version": 1, "kind": "transaction", "generated_at": now(), "sites": 0,
                                                       "candidates": [], "asked": 0, "findings": []}
    found = [f for f in stage.get("findings") or [] if f.get("scenario") != "general"]
    n = 0
    for ld in h["leads"]:
        if ld.get("pass") != "general":
            continue
        rec = doc["leads"].get(key_of(ld)) if not ld.get("same_as") else None     # a duplicate shows once, at its twin
        ld.pop("not_proved", None)
        if not rec or not rec.get("verdict"):
            if (ld.get("taken") or {}).get("from") == "general_prover":
                ld.pop("taken", None)
                ld.pop("proof", None)
            if ld["id"] in (doc.get("left") or {}) and not ld.get("taken"):
                ld["not_proved"] = doc["left"][ld["id"]]
            continue
        f = finding_of(ld, rec)
        found.append(f)
        n += 1
        ld["taken"] = {"kind": "transaction", "candidate": f["id"], "scenario": "general", "from": "general_prover"}
        ld.pop("not_taken", None)
        ev = f["outcome"].get("evidence") or {}
        ld["proof"] = {**_flags(rec), **({"browser": rec["browser"]} if rec.get("browser") else {}), "verdict": rec["verdict"], "words": VERDICT_WORDS.get(rec["verdict"], rec["verdict"]), "why": str(rec.get("why") or "")[:300],
                       "mode": (rec.get("answer") or {}).get("route"), "engine": engine_of(ld, rec), "review": ev.get("review"),
                       "before": ev.get("before", ""), "after": ev.get("after", ""), "assumptions": f.get("assumptions") or [],
                       "cost_usd": rec.get("cost_usd"), "finding": f["id"], "pinned_by_test": rec.get("pinned_by_test") or "",
                       "files": {k: v[:6000] for k, v in files_of(rec.get("answer") or {}).items()}}
    stage["findings"] = found
    stage["summary"] = pipeline.summary(found, int(stage.get("sites") or 0))
    pipeline.save(out_dir, "transaction", stage)
    hunt.save(out_dir, h)
    return n


def record_of(out_dir: Path, lead_id: str) -> dict | None:
    """One general lead's run (spec, lift, gates, review, rows) for `codecop prove --show G1` and MCP."""
    from . import hunt
    ld = next((x for x in (hunt.load(out_dir) or {}).get("leads") or [] if x.get("id") == lead_id and x.get("pass") == "general"), None)
    rec = load(out_dir)["leads"].get(key_of(ld)) if ld else None
    return {"lead": ld, **rec} if rec else None


def lines(out_dir: Path) -> list[str]:
    """Each general lead's proof as plain lines (CLI and MCP)."""
    from . import hunt
    doc = load(out_dir)
    h = hunt.load(out_dir)
    general = [ld for ld in (h or {}).get("leads") or [] if ld.get("pass") == "general" and not ld.get("same_as")]
    if not general:
        return []
    out = [f"General prover (est. ${float(doc.get('cost_usd') or 0):.2f} last run). Failure reproduction and repair verification are judged separately."]
    view = {ld["id"]: ld for ld in (hunt.view(out_dir) or {}).get("leads") or []}
    for ld in general:
        rec = doc["leads"].get(key_of(ld))
        if rec:
            b, a = numbers(rec.get("measured") or {}) if (rec.get("measured") or {}).get("ok") else ("", "")
            label = VERDICT_WORDS.get(rec.get("verdict"), rec.get("verdict"))
            final = view.get(ld["id"], {}).get("outcome") or {}
            if _flags(rec)["reproduced"] and not final.get("repair_verified"):
                if final.get("reproduced"):
                    label = VERDICT_WORDS["reproduced"]
                elif final.get("state") == "not_judged":
                    label = "failure measured, final review pending"
                else:
                    label = "set aside by final review"
            route = (rec.get("answer") or {}).get("route") or "no run"
            out.append(f"  {ld['id']:<4} {label} ({route}): {ld.get('title')}")
            if (rec.get("browser") or {}).get("before"):
                out.append("       " + rec["browser"]["before"])
            if rec.get("verdict") == "owner_question":
                out.append("       " + finding_of(ld, rec)["outcome"]["evidence"]["check"])
            elif b:
                out.append(f"       {b} · {a}" if a == "repair not measured" else f"       before {b}  ->  after {a}")
            why = rec.get("why") if label == VERDICT_WORDS.get(rec.get("verdict")) else final.get("reason")
            review = rec.get("review") or (rec.get("browser") or {}).get("review") or {}
            out.append(f"       {str(why or '')[:220]}  (review: {review.get('verdict') or 'none'}, "
                       f"est. ${float(rec.get('cost_usd') or 0):.2f})")
        elif ld["id"] in (doc.get("left") or {}):
            out.append(f"  {ld['id']:<4} not proved: {doc['left'][ld['id']]}: {ld.get('title')}")
    return out
