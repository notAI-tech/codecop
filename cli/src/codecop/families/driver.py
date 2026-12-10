"""The agent writes a driver program; CodeCop checks it and runs it under the isolation contract.

An agent asked to write a long statement paraphrases it (few variants come back identical); an agent asked to
write the program that builds it copies the builder's pure code verbatim, and the program's output is exact.
So for a run-time-built site the agent is asked, in order:

  1. a minimal standalone program in the site's language (Go, Rust or Python), standard library only, that copies the
     functions, constants and tables building the statement and prints one JSON line {"condition", "sql"} per variant
     the code supports; CodeCop refuses any program that imports outside an allowlist (no network, files, processes,
     unsafe code) and runs it under isolate.run: basis "builder evaluated";
  2. only when no driver is possible (the text depends on data the code reads at run time), the statements themselves:
     basis "written by the agent", unverified until a stronger basis gives the same text.

Sites are asked by heat (measured executions where a pull placed the site, then request-path code, then the rest)
inside the run budget (budget.Run). Each answer is stored in families_evaluated.json (`drivers`) and never paid twice.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..sqlcut import for_prompt
from . import isolate, model

PROMPT_VERSION = "families-driver-1"
LANGS = {"go": "go", "rust": "rust", "python": "python"}
GO_ALLOW = {"fmt", "strings", "strconv", "sort", "slices", "maps", "unicode", "unicode/utf8", "bytes", "math", "errors", "time",
            "regexp", "encoding/json", "encoding/hex", "crypto/sha256", "crypto/md5", "crypto/sha1", "hash/fnv", "cmp",
            "text/template", "math/bits", "iter", "os"}
GO_OS_OK = re.compile(r"\bos\.(Stdout|Stderr|Exit)\b")
PY_ALLOW = {"json", "re", "itertools", "string", "textwrap", "enum", "dataclasses", "typing", "collections", "functools",
            "datetime", "math", "hashlib", "uuid", "decimal", "sys", "__future__", "operator", "copy"}
RUST_DENY = re.compile(r"\bstd::(net|process|fs|os|env|thread|ffi)\b|\bunsafe\b|\bextern\s+crate\b|\binclude(_str|_bytes)?!|"
                       r"\benv!|\bcommand\b\s*::|\basm!")
SCHEMA = {
    "type": "object",
    "properties": {
        "language": {"type": "string", "enum": ["go", "rust", "python", "none"]},
        "program": {"type": "string", "description": "the whole driver program, one file; empty when no driver is possible"},
        "no_driver_reason": {"type": "string"},
        "statements": {"type": "array", "items": {"type": "object", "properties": {"condition": {"type": "string"}, "sql": {"type": "string"}},
                                                   "required": ["condition", "sql"]},
                       "description": "only when no driver is possible: the complete statements, most common first"},
    },
    "required": ["language", "program"],
}
DEFAULTS = {"max_sql_chars": 60_000, "model": "sonnet", "max_call_usd": 1.0, "max_statements": 50, "cost_low": 0.20, "cost_high": 0.40}


def prompt(site: dict, lang: str, sql_chars: int) -> str:
    sql = for_prompt(site.get("sql") or "", sql_chars, "families.driver.max_sql_chars") or "(no text: the statement is passed in or assembled elsewhere)"
    return f"""You are resolving a database statement that code builds at run time. The repository root is the current directory; use Read, Grep and Glob only.
Call site: {site['file']}:{site['line']} (function {site.get('symbol') or '?'}), engine {site.get('engine') or '?'}. The SQL as far as a static tool resolved it («expr» marks a part only known at run time):
```
{sql}
```
Do NOT write SQL yourself. Write a minimal standalone {lang.capitalize()} program, one file, standard library only, no network, no files, no environment, no processes, no database, that reproduces the string-building of this call site by copying the needed pure functions, constants, types and tables from the repository VERBATIM (rename nothing, simplify nothing), and calls them for every variant the code supports: every value of each enum or kind it branches on, each optional filter on and off where it changes the statement. Bind markers stay as the code writes them. For each variant print one JSON line to standard output: {{"condition": "<the choice in code terms, e.g. family = agent, live = nil>", "sql": "<the complete statement>"}}.
{'Go: package main, func main.' if lang == 'go' else 'Rust: fn main, compiled with plain rustc (no crates; write the JSON by hand with a small escape function).' if lang == 'rust' else 'Python 3.12: run as a script.'}
Answer with language "{lang}" and the program. Only if no program can reproduce it (the text depends on data read at run time, from a database, a file or a request), answer language "none", say why in no_driver_reason, and give the complete statements (at most 6, most common first, binds as the code writes them) in statements."""


def check_program(lang: str, program: str) -> str:
    """'' when the program may run; else why it is refused."""
    if not program.strip():
        return "empty program"
    if lang == "go":
        imports = set(re.findall(r'^\s*(?:\w+\s+)?"([^"]+)"\s*$', "\n".join(re.findall(r"import\s*\(([^)]*)\)", program, re.S)), re.M)) | \
            set(re.findall(r'^import\s+(?:\w+\s+)?"([^"]+)"', program, re.M))
        bad = sorted(i for i in imports if i not in GO_ALLOW)
        if bad:
            return "imports " + ", ".join(bad)
        if "os" in imports and re.search(r"\bos\.(?!Stdout\b|Stderr\b|Exit\b)\w+", program):
            return "uses os beyond Stdout/Stderr/Exit"
        if re.search(r"\bunsafe\b|//go:linkname|\bsyscall\b|\bgo\s+func\b|\bimport\s+\"C\"", program):
            return "unsafe, cgo, linkname or goroutines"
        return ""
    if lang == "python":
        mods = set(re.findall(r"^\s*import\s+([\w.]+)", program, re.M)) | set(re.findall(r"^\s*from\s+([\w.]+)\s+import", program, re.M))
        bad = sorted(m for m in mods if m.split(".")[0] not in PY_ALLOW)
        if bad:
            return "imports " + ", ".join(bad)
        if re.search(r"\b(open|exec|eval|compile|__import__|getattr\s*\(\s*__builtins__|globals|breakpoint)\s*\(", program):
            return "uses open/exec/eval/__import__"
        if re.search(r"\bsys\.(?!stdout\b|stderr\b|exit\b|argv\b)\w+", program):
            return "uses sys beyond stdout/stderr/exit"
        return ""
    if lang == "rust":
        m = RUST_DENY.search(program)
        if m:
            return "uses " + m.group(0)
        if re.search(r"^\s*(?:use|extern)\s+(?!std\b|core\b|alloc\b|self\b|super\b|crate\b)\w+", program, re.M):
            return "uses a crate outside the standard library"
        return ""
    return f"no runner for {lang}"


RUN = {"go": ("main.go", "printf 'module driver\\ngo 1.24\\n' > go.mod && go build -o /work/prog . && /work/prog"),
       "rust": ("main.rs", "rustc -O --edition 2021 -o /work/prog main.rs && /work/prog"),
       "python": ("main.py", "python3 -B -s -S main.py")}


def run_driver(lang: str, program: str, out_dir: Path | None, ref: str, settings: dict | None = None) -> dict:
    """{ok, statements: [{condition, sql}], refused?, audit, stderr}"""
    why = check_program(lang, program)
    if why:
        return {"ok": False, "refused": why, "statements": []}
    images = {**isolate.DEFAULTS["images"], "rust": "codecop-isolated-rust:1", **((settings or {}).get("images") or {})}
    name, script = RUN[lang]
    r = isolate.run({name: program}, script, image=images[lang], out_dir=out_dir, purpose="driver", ref=ref,
                    settings=(settings or {}).get("isolate"))
    stmts = []
    for line in r["stdout"].splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict) and isinstance(o.get("sql"), str) and o["sql"].strip():
            stmts.append({"condition": str(o.get("condition") or "")[:300], "sql": o["sql"]})
    return {"ok": r["accepted"] and bool(stmts), "statements": stmts if r["accepted"] else [], "audit": r["audit"],
            "exit": r["exit"], "stderr": r["stderr"][-800:], **({} if r["accepted"] else {"refused": "audit"})}


def heat_order(sites: list[dict], match_doc: dict | None) -> list[dict]:
    """Hottest first: measured executions of the site (or of its function), request-path code, then the rest."""
    load = {}
    for eng in ((match_doc or {}).get("engines") or {}).values():
        for sid, row in (eng.get("sites") or {}).items():
            load[sid] = load.get(sid, 0) + int(row.get("executions") or 0)
    by_fn: dict[tuple, int] = {}
    for s in sites:
        by_fn[(s["file"], s.get("symbol"))] = by_fn.get((s["file"], s.get("symbol")), 0) + load.get(s["id"], 0)

    def key(s: dict):
        role = s.get("role") or ""
        return (-(load.get(s["id"], 0) or by_fn.get((s["file"], s.get("symbol")), 0)), 0 if role in ("app", "job") else 1,
                -int(s.get("origin_count") or 0), s["file"], s["line"])
    return sorted(sites, key=key)


def ask(out_dir: Path, root: Path, sites: list[dict], *, runner, run=None, settings: dict | None = None, log=lambda m: None,
        workers: int = 4) -> dict:
    """Ask the agent for a driver for each site (in the given order, normally heat_order) until the budget is spent.
    Stores every answer in families_evaluated.json: `drivers` (the call) and `sites` (the variants it gave)."""
    from concurrent.futures import ThreadPoolExecutor

    from .build import EVALUATED, load
    cfg = {**DEFAULTS, **(settings or {})}
    path = Path(out_dir) / EVALUATED
    doc = load(path, {}) or {}
    doc.setdefault("sites", [])
    doc.setdefault("drivers", [])
    done = {d["site_id"] for d in doc["drivers"] if d.get("prompt_version") == PROMPT_VERSION}
    todo = [s for s in sites if s["id"] not in done and LANGS.get(s.get("language") or "")]
    wrapped = run.wrap(runner, "families") if run is not None else runner
    import threading
    lock = threading.Lock()

    def one(s: dict) -> dict | None:
        if run is not None and not run.can_pay(float(cfg["cost_low"])):
            return None
        lang = LANGS[s["language"]]
        rec = {"site_id": s["id"], "file": s["file"], "line": s["line"], "language": lang, "prompt_version": PROMPT_VERSION}
        try:
            if run is not None:
                run.tell("families", 1, (float(cfg["cost_low"]), float(cfg["cost_high"])))
            res = wrapped.run(prompt(s, lang, int(cfg["max_sql_chars"])), SCHEMA, Path(root), model=cfg["model"],
                              max_budget_usd=float(cfg["max_call_usd"]))
        except Exception as e:          # AgentError, budget reached, usage limit: recorded, never fatal
            rec.update(error=str(e)[:300])
            return rec
        out = res.output or {}
        rec.update(cost_usd=round(res.cost_usd, 4), turns=res.turns, seconds=round(res.duration_s, 1), answered=out.get("language"))
        variants: list[dict] = []
        unbuilt: list[dict] = []
        if out.get("language") in RUN and out.get("program"):
            got = run_driver(out["language"], out["program"], out_dir, s["id"], cfg)
            rec.update(driver_ran=got["ok"], refused=got.get("refused", ""), statements=len(got["statements"]),
                       exit=got.get("exit"), audit_accepted=(got.get("audit") or {}).get("accepted"))
            if got["ok"]:
                variants = [{"sql": x["sql"], "basis": "evaluated", "condition": x["condition"], "source": "driver"}
                            for x in got["statements"][: int(cfg["max_statements"])]]
            else:
                unbuilt.append({"condition": "agent-written driver", "reason": "driver_refused" if got.get("refused") else "driver_failed",
                                "detail": got.get("refused") or got.get("stderr", "")[-200:], "source": "driver"})
            prog_dir = Path(out_dir) / "families_drivers"
            prog_dir.mkdir(exist_ok=True)
            (prog_dir / f"{s['id']}.{ {'go': 'go', 'rust': 'rs', 'python': 'py'}[out['language']] }").write_text(out["program"])
        elif out.get("statements"):
            variants = [{"sql": x["sql"], "basis": "agent", "condition": x.get("condition", ""), "source": "agent"}
                        for x in out["statements"][:6] if x.get("sql")]
            rec["no_driver_reason"] = (out.get("no_driver_reason") or "")[:300]
        with lock:
            rows = {r["site_id"]: r for r in doc["sites"]}
            row = rows.get(s["id"])
            if row is None:
                row = {"site_id": s["id"], "variants": [], "unbuilt": []}
                doc["sites"].append(row)
            row["variants"] = [v for v in row["variants"] if v.get("source") not in ("driver", "agent")] + variants
            row["unbuilt"] = [u for u in row["unbuilt"] if u.get("source") != "driver"] + unbuilt
            doc["drivers"].append(rec)
            path.write_text(json.dumps(doc, indent=1))
        log(f"{s['file']}:{s['line']} {rec.get('answered')} ran={rec.get('driver_ran')} n={rec.get('statements', len(variants))} ${rec.get('cost_usd', 0)}")
        return rec

    with ThreadPoolExecutor(max(1, workers)) as ex:
        list(ex.map(one, todo))
    return doc


def planned_ids(fams: list[dict]) -> set[str]:
    return {f["site"]["id"] for f in fams if any((v.get("valid") or {}).get("planned") and v.get("exact") for v in f["variants"])}


def needs_agent(fams: list[dict]) -> list[str]:
    """Sites whose family has no exact statement that plans: what the agent is asked about."""
    ok = planned_ids(fams)
    return [f["site"]["id"] for f in fams if f["site"]["kind"] == "site" and f["site"]["id"] not in ok]


_ = model  # the variants this module writes are model.variant records once build.build merges them
