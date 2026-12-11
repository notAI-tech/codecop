"""Worth of a model-call finding: whether it is worth doing first, read from the code the kind already reads.

Every finding stays a finding and stays counted; a lower-value one is listed after the others (heat.rank_key, the report,
the console). `assess` returns {"level": "high" | "medium" | "low", "why": "..."}: low only when a signal below matches
and nothing says the harm is serious; medium when it would be high and the finding names a doubt (doubts.py: shown, with
"May be wrong because <why>. Check: <check>"); a rule this module does not know (a rule added later) is high.

Low-value signals, each about an idiom, never a repository's names:
  script      the request is in a script a developer runs by hand: a file in a scripts/hack/playground-style folder (or a
              tools/dev folder at the root), no caller outside such folders, no route, worker or schedule reaches it, and
              no product file imports it.
  deliberate  a reply cut used as complete under a cap written as a named constant whose comment says why that size was
              chosen (a measured margin, "truncated on purpose", "short"): the author means the cut.
  config_cap  a reply cut used as complete under a cap read from configuration (an attribute, a setting, an environment
              variable) whose value the code does not write: the prompt is filled elsewhere, the reply size it asks for
              was not read, and the operator chooses the cap.
  structured  a schema-bound reply (a response format, a schema parse) under a cap of at least `worth_structured_cap_tokens`:
              a structured reply rarely reaches that.
  small_cache a prompt-cache saving under 4 x `min_gain_tokens` on a path not known to run often.
  small_fanout calls one at a time (or one embedding per request) in a loop over a literal list, a constant or a literal
              count, or over the clusters or themes of a grouping step: a few items.
  unused      the request's function is named by nothing in the product: no caller, only tests name it, or every function
              naming it is itself named by nothing (one hop). A registered function (a decorator, annotation, attribute,
              `export default`), a convention entry name (main, a route verb, a handler) and a traced entry point are not.

  wait_bounded a long wait on a model call the code chose: a long timeout set for a model server on the person's own
              machine (slow by nature; named in the function's code, not its comments).
  by_hand     a timeout finding (`TIMEOUT_RULES`) whose only known path is a command or script a person runs by hand (a
              command-line entry, script code): that person sees the wait and stops it. A server, request handler,
              worker, queue consumer, schedule or per-item batch on the path keeps it high.
  strong_doubt the finding has a strong doubt (doubts.STRONG): it more likely does not hold than holds.

Timeouts by path (`timeout_path`): no timeout at all on a served path (above) is high; on a path not read (no entry point
found) it is medium with the doubt `path_unknown`; a library default bound (timeout_waiting) carries the doubt
`library_default` naming that default (doubts.py).

  experimental the finding's rule is in `experimental_rules`: a clean hold-out has not shown that most of its findings are
              worth doing (the bar: at least 60%). Applied last, only to a finding no other signal lowers.

Never low (the conflict rule: when signals conflict, keep it high): a reply that fails or goes on with a default
(limit_fails, limit_default) for a person who waits (a route, a desktop command, a command line), except in a hand-run
script; a reasoning model's cap; a finding of high or critical severity. Of these, only high or critical severity also
stays high when the rule is experimental.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

SETTINGS = {
    # a schema-bound reply under a cap at least this large is taken as rarely cut (the structured signal)
    "worth_structured_cap_tokens": 1024,
    # folders, anywhere in a path, that hold scripts a developer runs by hand
    "worth_script_dirs": ["scripts", "script", "hack", "playground", "playgrounds", "sandbox", "scratch", "experiments", "experiment",
                          "devtools", "dev-tools", "dev_scripts"],
    # folders that hold hand-run scripts only at the repository's root (a `tools` folder inside a package is often an agent's tools)
    "worth_root_script_dirs": ["tools", "tool", "dev", "utils-dev"],
    # files read when looking for a product file that imports a script, per language (generous: an import is rare to miss)
    "worth_max_files": 20000,
    # rules whose findings a clean hold-out has not yet shown to hold up (docs/kinds.md "Experimental rules"): their findings
    # are listed after the others, lower value, still counted. A rule leaves this list when a clean hold-out shows at least
    # 60% of its findings worth doing. [] lists every rule first.
    "experimental_rules": ["limit_fails", "limit_default", "limit_cut", "reasoning_cap", "serial_calls", "batch_api",
                           "embed_one_by_one", "handler_inline", "cache_order", "cache_unused", "timeout_waiting"],
}
EXPERIMENTAL_WHY = "experimental rule: lower measured precision"

HIGH, MEDIUM, LOW = "high", "medium", "low"
LEVELS = (HIGH, MEDIUM, LOW)     # the order findings are listed in
# each low signal in a few words, for a count line ("3 more, lower value: 2 hand-run scripts, 1 small saving")
LABELS = {"script": ("hand-run script", "hand-run scripts"), "deliberate": ("deliberate cap", "deliberate caps"),
          "config_cap": ("cap from configuration", "caps from configuration"),
          "structured": ("small structured reply", "small structured replies"), "small_cache": ("small saving", "small savings"),
          "small_fanout": ("small fixed fan-out", "small fixed fan-outs"), "unused": ("uncalled function", "uncalled functions"),
          "wait_bounded": ("wait bounded elsewhere", "waits bounded elsewhere"),
          "experimental": ("experimental rule", "experimental rules"),
          "agent_wrong": ("refuted by agent", "refuted by agent"), "agent_negligible": ("negligible by agent", "negligible by agent"),
          "by_hand": ("command run by hand", "commands run by hand"), "strong_doubt": ("likely wrong", "likely wrong")}
# entry points that make a request product code: a route, a worker, a schedule, a desktop command (heat.py's basis codes)
PRODUCT_ENTRY = {"http_route", "admin_route", "middleware", "context_processor", "health_check", "consumer", "schedule", "poll_loop",
                 "job", "job_no_schedule", "workflow", "desktop_command"}
# entry points where a person waits for the reply (the routes and commands above, and a command line)
PERSON_WAITS = {"http_route", "admin_route", "middleware", "context_processor", "desktop_command", "cli"}
# entry points that make a long wait matter: a served path, a worker or a batch over items (a hang holds it)
SERVED = PRODUCT_ENTRY | {"per_item"}
# who waits (timeouts.Reader.waits) on a served path
SERVED_WAITS = {"http", "chat", "ui", "desktop"}
# entry points of a command or script a person runs by hand (heat.py's basis codes)
BY_HAND = {"cli", "script"}
TIMEOUT_RULES = ("timeout_none", "timeout_waiting")
# a reply format bound to a schema or JSON mode (the request's structured parts as the readers name them); tools alone are not
STRUCTURED = {"response_format", "format", "text_format", "parse", "output", "schema", "response_schema", "response_mime_type",
              "responseSchema", "responseMimeType", "json_schema", "output_config", "json_mode", "generationConfig.responseSchema"}
# a comment that says why a cap has its size
DELIBERATE = re.compile(r"(?i)truncat|on purpose|deliberat|intentional|margin|p9\d|percentile|measured|observed|chosen|"
                        r"\benough\b|\bshort\b|\bbrief\b|\bconcise\b|never (?:over|more than|exceed)|overrun|at most \d")
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|--)")
TRAIL = re.compile(r"(#|//)(.*)$")
CONFIG = re.compile(r"(?i)\b(config|cfg|conf|settings|options|opts|env|environ|getenv)\b|process\.env|\b(self|this)\.[A-Za-z_]\w*")
GO_FIELD = re.compile(r"\b[a-z]\w{0,2}\.[A-Za-z_]\w*")       # a Go method's receiver field (`c.maxTokens`): set when the client is built
SOURCE_EXT = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".kts", ".rb", ".php"}


def settings_of(st: dict | None) -> dict:
    out = dict(SETTINGS)
    for k, v in (st or {}).items():
        if k in out and type(v) is type(out[k]):
            out[k] = v
    return out


def assess(f: dict, root=None, st: dict | None = None) -> dict:
    """{level, why} of one finding of the llm kind (any rule; an unknown rule is high). A finding of an experimental rule
    (`experimental_rules`) that no other signal lowers is low, said as experimental; high or critical severity stays high."""
    st = {**SETTINGS, **(st or {})}
    got = _assess(f, root, st)
    lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
    rule = str(lm.get("rule") or f.get("rule") or "")
    if got["level"] == HIGH and rule in (st.get("experimental_rules") or []) and f.get("severity") not in ("high", "critical"):
        return {"level": LOW, "signal": "experimental", "why": EXPERIMENTAL_WHY}
    ds = [d for d in f.get("doubts") or [] if isinstance(d, dict) and d.get("why")]
    from .doubts import strong
    sd = strong(ds)
    if got["level"] == HIGH and sd:         # the finding more likely does not hold: listed lower, its doubt said
        return {"level": LOW, "signal": "strong_doubt", "why": str(sd["why"])}
    if got["level"] == HIGH and ds:         # a real pattern with a named doubt: shown, with what to check (a low signal wins)
        return {"level": MEDIUM, "signal": "doubt", "why": str(ds[0]["why"])}
    return got


def _assess(f: dict, root, st: dict) -> dict:
    lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
    rule = str(lm.get("rule") or f.get("rule") or "")
    if f.get("severity") in ("high", "critical"):
        return {"level": HIGH}
    root = Path(root) if root else None
    why = _script(f, lm, root, st)
    if why:
        return {"level": LOW, "signal": "script", "why": why}
    entries = _entries(f)
    why = "" if entries else _unused(f, root, st)
    if why:
        return {"level": LOW, "signal": "unused", "why": why}
    if rule in TIMEOUT_RULES and timeout_path(f) == "by_hand":
        return {"level": LOW, "signal": "by_hand",
                "why": "a command or script a person runs by hand: they see the wait and can stop it"}
    if rule in ("limit_fails", "limit_default") and entries & PERSON_WAITS:
        return {"level": HIGH}      # a failed or defaulted reply a person waits for: never lowered by the cap's look
    if rule == "limit_cut":
        for signal, why in (("deliberate", _deliberate(f, lm, root, st)), ("config_cap", _config_cap(f, lm, root))):
            if why:
                return {"level": LOW, "signal": signal, "why": why}
    if rule in ("limit_cut", "limit_default"):
        why = _structured(lm, st)
        if why:
            return {"level": LOW, "signal": "structured", "why": why}
    if rule in ("serial_calls", "embed_one_by_one", "batch_api") and (lm.get("loop") or {}).get("kind") == "fixed" and not _nested(lm, root):
        lp = lm.get("loop") or {}
        return {"level": LOW, "signal": "small_fanout",
                "why": "small fixed fan-out: the loop goes over " + (f"`{str(lp.get('over'))[:40]}`, " if lp.get("over") else "")
                       + (lp.get("kind_basis") or "a literal list or count")}
    if rule in ("serial_calls", "embed_one_by_one", "batch_api"):
        from .offline import FEW_OVER
        over = str((lm.get("loop") or {}).get("over") or "").strip()
        if FEW_OVER.search(over):
            return {"level": LOW, "signal": "small_fanout",
                    "why": f"small fan-out: the loop goes over `{over[:40]}`, the groups of a clustering or grouping step"}
    if rule == "timeout_waiting" and lm.get("local_model"):
        return {"level": LOW, "signal": "wait_bounded",
                "why": "a long timeout the code chose for a model server on the person's own machine"}
    if rule in ("cache_order", "cache_unused") and f.get("severity") == "low" and not entries & PRODUCT_ENTRY \
            and "per_item" not in entries and (f.get("heat") or {}).get("level") not in ("hot", "warm"):
        n = _gain(f, rule)
        return {"level": LOW, "signal": "small_cache",
                "why": f"small saving: about {n:,} tokens per call, on a path not known to run often" if n else
                "small saving, on a path not known to run often"}
    return {"level": HIGH}


def mark(findings: list[dict], root=None, st: dict | None = None) -> list[dict]:
    """Every finding gets `check`, `doubts` (doubts.py) and `worth`; a failure leaves the finding high (never lost, never
    lowered by an error)."""
    from .doubts import attach, add_doubt
    for f in findings:
        attach(f)
        try:
            lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
            if (lm.get("rule") or f.get("rule")) == "timeout_none" and not timeout_path(f):
                add_doubt(f, "path_unknown", "no route, worker, schedule or command was found that reaches this call, so "
                          "whether a hang holds a request or a worker, or a person running it by hand, was not read",
                          "What runs this call: a server request, a worker, queue or scheduled job, or a command someone runs "
                          "by hand?")
        except Exception:       # noqa: BLE001 -- a doubt only ranks
            pass
        try:
            f["worth"] = assess(f, root, st)
        except Exception:       # noqa: BLE001 -- worth only orders findings: an error keeps the finding first
            f["worth"] = {"level": HIGH}
    return findings


# --- signals ------------------------------------------------------------------------------------------------------------

def timeout_path(f: dict) -> str:
    """The path a timeout finding is on: "served" (a server, handler, worker, consumer, schedule or per-item batch),
    "by_hand" (only a command or script a person runs), or "" (no entry point read)."""
    lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
    entries = _entries(f)
    how = str((lm.get("waits") or {}).get("how") or "")
    if entries & SERVED or how in SERVED_WAITS:
        return "served"
    if how == "cli" or entries & BY_HAND:
        return "by_hand"
    return ""


def _entries(f: dict) -> set[str]:
    return {str(b.get("code") or "") for b in (f.get("heat") or {}).get("basis") or [] if isinstance(b, dict)}


def _in_script_dir(file: str, st: dict) -> bool:
    parts = [p.lower() for p in str(file or "").split("/")[:-1]]
    return bool(parts) and (any(p in st["worth_script_dirs"] for p in parts) or parts[0] in st["worth_root_script_dirs"])


def _script(f: dict, lm: dict, root, st: dict) -> str:
    file = str((f.get("site") or {}).get("file") or "")
    if not _in_script_dir(file, st):
        return ""
    if any(not _in_script_dir(str(c.get("file") or ""), st) for c in lm.get("callers") or [] if isinstance(c, dict)):
        return ""       # a wrapper in a scripts folder that product code calls
    if _entries(f) & PRODUCT_ENTRY:
        return ""
    if root is not None and _imported(root, file, st):
        return ""
    return f"hand-run script: in {file.rsplit('/', 1)[0]}/, and no product code calls it"


_FILES: dict = {}


def _files(root: Path, st: dict) -> list[str]:
    key = str(root)
    if key not in _FILES:
        out: list[str] = []
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if not d.startswith(".") and d not in ("node_modules", "vendor", "dist", "build", "target", "venv", ".venv")]
            for n in fns:
                if os.path.splitext(n)[1] in SOURCE_EXT:
                    out.append(os.path.relpath(os.path.join(dp, n), root).replace(os.sep, "/"))
                    if len(out) >= int(st["worth_max_files"]):
                        break
            if len(out) >= int(st["worth_max_files"]):
                break
        _FILES.clear()      # one repository at a time
        _FILES[key] = out
    return _FILES[key]


def _imported(root: Path, file: str, st: dict) -> bool:
    """A file outside the script folders imports this one (Python by module path, JS/TS by relative path)."""
    stem, ext = os.path.splitext(file.rsplit("/", 1)[-1])
    if stem in ("__init__", "index", "main", "mod"):
        return False
    if ext == ".py":
        mod = file[:-3].replace("/", ".")
        pat = re.compile(r"^\s*(from\s+[\w.]*\b" + re.escape(stem) + r"\b\s+import|import\s+[\w.]*\b" + re.escape(stem) + r"\b|from\s+[\w.]+\s+import\s+[^\n]*\b"
                         + re.escape(stem) + r"\b)", re.M)
        langs = (".py",)
    elif ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        mod = ""
        pat = re.compile(r"""(from|require\(|import\()\s*['"][^'"]*/""" + re.escape(stem) + r"""(\.[mc]?[jt]sx?)?['"]""")
        langs = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
    else:
        return False        # Go, Rust, JVM: a script folder's file is its own program (package main) or not reached
    for other in _files(root, st):
        if other == file or not other.endswith(langs) or _in_script_dir(other, st):
            continue
        try:
            text = (root / other).read_text(errors="replace")
        except OSError:
            continue
        if stem in text and (pat.search(text) or (mod and mod in text)):
            return True
    return False


def _lang_of(file: str) -> str:
    ext = os.path.splitext(file)[1]
    return {".py": "python", ".go": "go", ".rs": "rust", ".java": "java", ".kt": "java", ".kts": "java"}.get(
        ext, "typescript" if ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs") else "")


# a function the code never names but a framework or the language calls: an entry point by convention
CONVENTION = {"main", "init", "handler", "default", "GET", "POST", "PUT", "PATCH", "DELETE", "load", "loader", "action", "setup",
              "lambda_handler", "run_main"}
# a definition registered by what is written above it (a decorator, an annotation, an attribute, an export default)
REGISTERED = re.compile(r"^\s*(?:@|#\[|export\s+default\b)")
_TEXTS: dict = {}
_UNUSED: dict = {}


def _texts(root: Path, st: dict) -> dict:
    key = str(root)
    if key not in _TEXTS:
        _TEXTS.clear()
        _UNUSED.clear()
        got = {}
        for p in _files(root, st):
            try:
                got[p] = (root / p).read_text(errors="replace")
            except OSError:
                pass
        _TEXTS[key] = got
    return _TEXTS[key]


def _refs(root: Path, st: dict, name: str, home: str, span: tuple[int, int]) -> tuple[list, int]:
    """(product references as (file, line index), test references) of `name`: a word match on a line that is not a comment,
    outside the function's own definition (`home` lines `span`)."""
    from .timeouts import TESTISH as T1
    from .depends import TESTISH as T2
    pat = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
    # a definition of the name (another class's method, an override), not a use of it
    dfn = re.compile(r"(?:\bfunc\s+(?:\([^)]*\)\s*)?|\bdef\s+|\bfn\s+|\bfunction\s*\*?\s*)" + re.escape(name) + r"\b|"
                     r"^\s*(?:(?:public|private|protected|static|async|override|abstract|final|suspend|open|fun|pub)\s+)*"
                     r"(?:[\w<>\[\],.?]+\s+)?" + re.escape(name) + r"\s*(?:<[^>]*>)?\([^;]*\)\s*(?:[:\->][^={;]*)?\{\s*$")
    from .timeouts import _func
    prod, tests = [], 0
    for p, text in _texts(root, st).items():
        if name not in text:
            continue
        ls = None
        for k, x in enumerate(text.splitlines()):
            if name not in x or (p == home and span[0] <= k <= span[1]):
                continue
            code = re.split(r"\s(?://|#)\s", x)[0]
            if COMMENT.match(x) or not pat.search(code) or dfn.search(code):
                continue
            if p.endswith(".go") and re.match(r"\s+" + re.escape(name) + r"\s*\(", code):
                ls = ls if ls is not None else text.splitlines()
                if _func(ls, k, "go") is None:
                    continue        # a method in an interface type: a declaration, its calls are the uses
            if T1.search(p) or T2.search(p):
                tests += 1
            else:
                prod.append((p, k))
    return prod, tests


def _unused(f: dict, root, st: dict, hop: int = 0) -> str:
    """The function that holds the request is not called: no product code names it (none, or only tests do), or every
    function that names it is itself named by nothing. Low: the request does not run in the product as written."""
    site = f.get("site") or {}
    file, line = str(site.get("file") or ""), int(site.get("line") or 0)
    name = re.split(r"::|\.", str(site.get("symbol") or ""))[-1]
    lang = _lang_of(file)
    if root is None or not lang or not line or len(name) < 4 or name in CONVENTION or name.startswith("__"):
        return ""
    key = (file, line, name)
    if key in _UNUSED:
        return _UNUSED[key]
    _UNUSED[key] = ""       # a cycle (a calls b calls a) reads as used
    from .timeouts import _func
    root = Path(root)
    ls = _lines(root, file)
    fn = _func(ls, line - 1, lang, name) if ls else None
    if not fn and ls:
        # a body the shared reader ends early (a prompt string at column 0): the named header above the line, to the line
        hd = re.compile(r"^\s*(?:async\s+)?(?:def|func|fn|function)\s+(?:\([^)]*\)\s*)?" + re.escape(name) + r"\b")
        top = next((i for i in range(min(line - 1, len(ls) - 1), max(line - 1500, -1), -1) if hd.match(ls[i])), None)
        fn = (top, line - 1, name) if top is not None else None
    if not fn or fn[2] != name:
        return ""
    for k in range(fn[0], max(fn[0] - 8, -1), -1):      # the header and what is written right above it, up to a blank line
        if not ls[k].strip():
            break
        if REGISTERED.match(ls[k]):
            return ""
    prod, tests = _refs(root, st, name, file, (fn[0], fn[1]))
    why = ""
    if not prod:
        why = (f"called only from tests: no product code names {name}()" if tests else f"no caller: nothing in the repository names {name}()")
    elif hop < 1 and len(prod) <= 3:
        outer = []
        for p, k in prod:
            pl = _lines(root, p)
            g = _func(pl, k, _lang_of(p)) if _lang_of(p) else None
            if not g or not _unused({"site": {"file": p, "line": g[0] + 1, "symbol": g[2]}}, root, st, hop + 1):
                outer = []
                break
            outer.append(g[2])
        if outer:
            why = f"no caller: {name}() is named only in {', '.join(sorted(set(outer)))}(), which nothing calls"
    _UNUSED[key] = why
    return why


def _lines(root, file: str) -> list[str]:
    if root is None or not file:
        return []
    try:
        return (Path(root) / file).read_text(errors="replace").splitlines()
    except OSError:
        return []


def _window(lines: list[str], line: int, before: int = 40, after: int = 25) -> list[tuple[int, str]]:
    lo, hi = max(0, line - 1 - before), min(len(lines), line + after)
    return [(i + 1, lines[i]) for i in range(lo, hi)]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z]", "", s.lower())


def _cap_lines(f: dict, lm: dict, root) -> list[tuple[int, str]]:
    """Lines near the request that write its cap (by the cap's key), nearest first."""
    key = _norm(str(lm.get("cap_key") or ""))
    site = f.get("site") or {}
    lines = _lines(root, str(site.get("file") or ""))
    if not key or not lines:
        return []
    line = int(site.get("line") or 0)
    hits = [(i, x) for i, x in _window(lines, line) if key in _norm(x) and re.search(r"[:=(]", x) and not COMMENT.match(x)]
    return sorted(hits, key=lambda h: abs(h[0] - line))


def _deliberate(f: dict, lm: dict, root, st: dict) -> str:
    cap = lm.get("cap")
    if not isinstance(cap, int) or isinstance(cap, bool) or root is None:
        return ""
    site = f.get("site") or {}
    file = str(site.get("file") or "")
    lines = _lines(root, file)
    names = []
    for _, x in _window(lines, int(site.get("line") or 0)):
        for n in re.findall(r"\b([A-Z][A-Z0-9_]{2,}|(?:default|max|DEFAULT|MAX)[A-Za-z0-9_]*(?:Tokens?|TOKENS?|Limit|LIMIT|Cap|CAP))\b", x):
            if re.search(r"(?i)tok|limit|cap|max|budget", n) and n not in names:
                names.append(n)
    for n in names[:8]:
        found = _definition(Path(root), file, n, cap, st)
        if found:
            where, comment = found
            if DELIBERATE.search(comment):
                return f"cap looks deliberate: {n} = {cap}, a named constant with a comment saying why ({where})"
    return ""


def _definition(root: Path, file: str, name: str, cap: int, st: dict):
    """(file:line, the comment above and beside it) of `name = cap`, in the file, else in the repository's files that
    name it (an import of a shared constant)."""
    pat = re.compile(r"^\s*(?:export\s+)?(?:(?:pub\s+)?(?:const|static|final|val|let|var)\s+)*" + re.escape(name)
                     + r"\b\s*(?::[^=\n]+)?=\s*" + str(cap) + r"\b")
    order = [file] + [p for p in _files(root, st) if p != file]
    for i, other in enumerate(order):
        if i > 4000:
            break
        try:
            text = (root / other).read_text(errors="replace") if other != file else "\n".join(_lines(root, file))
        except OSError:
            continue
        if name not in text:
            continue
        ls = text.splitlines()
        for j, x in enumerate(ls):
            if pat.match(x):
                above = []
                k = j - 1
                while k >= 0 and len(above) < 10 and COMMENT.match(ls[k]):
                    above.append(ls[k])
                    k -= 1
                below = []
                k = j + 1
                while k < len(ls) and len(below) < 6 and COMMENT.match(ls[k]):
                    below.append(ls[k])
                    k += 1
                t = TRAIL.search(x)
                return f"{other}:{j + 1}", " ".join(above + below + ([t.group(2)] if t else []))
    return None


def _config_cap(f: dict, lm: dict, root) -> str:
    if lm.get("cap") is not None or root is None:
        return ""
    for _, x in _cap_lines(f, lm, root):
        rhs = re.split(r"[:=]", x, maxsplit=1)[-1].strip().rstrip(",;")
        if CONFIG.search(rhs) or (str((f.get("site") or {}).get("file") or "").endswith(".go") and GO_FIELD.search(rhs)):
            return f"cap from configuration ({rhs[:60]}): its value is not in the code, and the prompt is filled elsewhere"
        return ""       # the nearest line that writes the cap decides (a function's parameter: its callers choose)
    return ""


def _structured(lm: dict, st: dict) -> str:
    cap = lm.get("cap")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < int(st["worth_structured_cap_tokens"]):
        return ""
    got = [str(s) for s in lm.get("structured") or [] if str(s) in STRUCTURED]
    if not got:
        return ""
    return f"small structured reply: bound to {got[0]} under a cap of {cap:,} tokens"


LOOP_HEAD = re.compile(r"^\s*(?:for|while)\b|\.(?:forEach|map)\(|^\s*loop\s*\{")


def _nested(lm: dict, root) -> bool:
    """The call sits in another loop inside the fixed one (modes x a count): the fan-out is not small. Unknown: nested."""
    lp, call = lm.get("loop") or {}, lm.get("call") or {}
    if not call.get("line") or not lp.get("line"):
        return True
    if call.get("file") != lp.get("file"):
        return False        # the loop calls a function that sends one request (`hop`): one call per item
    lines = _lines(root, str(lp.get("file") or ""))
    a, b = int(lp.get("line") or 0), int(call.get("line") or 0)
    if not lines or not 0 < a <= b <= len(lines):
        return True
    return any(LOOP_HEAD.search(x) for x in lines[a:b - 1])


def _gain(f: dict, rule: str) -> int:
    lm = f.get("llm") or {}
    c = lm.get("cache") or {}
    after = int(lm.get("after_tokens") or 0)
    before = int(c.get("prefix_tokens") or 0)
    return max(0, after - before) if rule == "cache_order" else before
