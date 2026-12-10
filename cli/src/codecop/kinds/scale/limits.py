"""Time limits a repository states for a unit of work: what stops a long run, read from its code and deployment files.

Each limit is {kind, seconds, words, file, line, default}: `default` true when the number is the platform's documented
default because the code names the platform and sets none (a setting, cited, never a constant of the rule).

  celery_task      `soft_time_limit=` / `time_limit=` on a task (`@shared_task(...)`, `@app.task(...)`, or
                   `shared_task(...)(fn)`); the soft limit raises inside the task, the hard one kills the worker
  celery_default   `CELERY_TASK_SOFT_TIME_LIMIT` / `task_time_limit` and kin in settings: every task without its own
  request          gunicorn `--timeout N` (or `-t N`, `timeout = N` in a gunicorn config), else gunicorn's default when
                   gunicorn is started with none; the worker is killed and its transaction rolled back
  route            `export const maxDuration = N` in a route file, or vercel.json `functions` (a glob over the file)
  prisma_tx        the `timeout` option of a Prisma interactive `$transaction(async (tx) => ..., {timeout})`, else
                   Prisma's documented default for an interactive transaction
  transaction      PostgreSQL `transaction_timeout` set in code or config (a whole transaction, not one statement)

Not limits of a unit: `statement_timeout` bounds one statement (each statement of a loop is short) and
`idle_in_transaction_session_timeout` only the idle time between statements; neither stops a busy loop.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
from pathlib import Path

DEFAULTS = {
    "gunicorn_default_timeout_s": 30,               # gunicorn docs: `timeout` default 30 (sync workers are killed)
    "prisma_interactive_timeout_ms": 5000,          # Prisma docs: interactive transactions, `timeout` default 5000 ms
}
SKIP_DIRS = {"node_modules", ".git", "vendor", "dist", "build", ".venv", "venv", "site-packages", "__pycache__", "coverage"}
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec|e2e|fixtures)/|(^|/)(test_[^/]*|tests?|conftest)\.py$|_test\.py$|\.(test|spec)\.[cm]?[jt]sx?$")
DEPLOY_FILE = re.compile(r"(^|/)(Dockerfile[^/]*|Procfile[^/]*|[^/]*\.sh|docker-compose[^/]*\.ya?ml|compose[^/]*\.ya?ml|fly\.toml|"
                         r"render\.ya?ml|app\.ya?ml|railway\.(?:json|toml)|Makefile|gunicorn[^/]*\.py|[^/]*\.service|supervisord?[^/]*\.conf)$")
# `--timeout 120`, `--timeout=120`, a JSON-array CMD `"--timeout", "120"`; never `--graceful-timeout`
_GUNICORN_T = re.compile(r"(?:(?<![\w-])--timeout(?:=|['\"]?\s*,?\s*['\"]?|\s+)|[\s\"']-t['\"]?\s*,?\s*)['\"]?(\d+)")
_SOFT = ("soft_time_limit",)
_HARD = ("time_limit",)
_SETTING = re.compile(r"^\s*(?:app\.conf\.|celery_app\.conf\.|CELERY_|CELERYD_)?(TASK_SOFT_TIME_LIMIT|TASK_TIME_LIMIT|task_soft_time_limit|task_time_limit)"
                      r"\s*=\s*([\d_ *+()]+)\s*(?:#.*)?$", re.M | re.I)
_TX_TIMEOUT = re.compile(r"transaction_timeout\s*(?:=|:|\bTO\b)?\s*['\"]?(\d+)\s*(ms|s|min)?\b", re.I)
_MAX_DURATION = re.compile(r"^\s*export\s+const\s+maxDuration\s*(?::\s*\w+\s*)?=\s*([\d_]+)", re.M)


def _files(root: Path, cache: dict) -> list[str]:
    if "files" not in cache:
        out = []
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if d not in SKIP_DIRS and not d.startswith(".")]
            for f in fn:
                rel = os.path.relpath(os.path.join(dp, f), root).replace(os.sep, "/")
                if not TEST_PATH.search(rel) and not f.startswith(".env"):
                    out.append(rel)
                if len(out) > 40000:
                    break
        cache["files"] = out
    return cache["files"]


def _read(root: Path, rel: str) -> str:
    try:
        p = (root / rel)
        return p.read_text(errors="replace") if p.stat().st_size < 2_000_000 else ""
    except OSError:
        return ""


def number(text: str, consts: dict | None = None) -> float | None:
    """A number written as a literal or simple arithmetic (`60 * 30`, `60_000`), or a module constant that is one."""
    try:
        node = ast.parse(str(text).strip(), mode="eval").body
    except SyntaxError:
        return None
    return _eval(node, consts or {})


def _eval(node, consts: dict) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Add, ast.Sub)):
        a, b = _eval(node.left, consts), _eval(node.right, consts)
        if a is None or b is None:
            return None
        return a * b if isinstance(node.op, ast.Mult) else a + b if isinstance(node.op, ast.Add) else a - b
    return None


def _module_consts(tree) -> dict:
    out: dict = {}
    for st in getattr(tree, "body", []):
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            v = _eval(st.value, out)
            if v is not None:
                out[st.targets[0].id] = v
    return out


def _task_call(node) -> bool:
    """`shared_task(...)`, `app.task(...)`, `celery.task(...)`: a Celery task decorator called with options."""
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    return (isinstance(f, ast.Name) and f.id in ("shared_task", "task")) or (isinstance(f, ast.Attribute) and f.attr in ("task", "shared_task"))


def _task_bare(node) -> bool:
    return (isinstance(node, ast.Name) and node.id == "shared_task") or (isinstance(node, ast.Attribute) and node.attr in ("task", "shared_task"))


def celery(root: Path, cache: dict | None = None) -> dict:
    """{"tasks": {function name: {file, line, soft, hard}}, "default": limit | None}: every Celery task the code declares
    and its own limits, and the settings' limit for tasks that state none."""
    cache = cache if cache is not None else {}
    if "celery" in cache:
        return cache["celery"]
    tasks: dict[str, dict] = {}
    default = None
    for rel in _files(root, cache):
        if not rel.endswith(".py"):
            continue
        text = _read(root, rel)
        if "task" not in text and "TIME_LIMIT" not in text.upper():
            continue
        for m in _SETTING.finditer(text):
            v = number(m.group(2))
            if v and v > 0:
                soft = "SOFT" in m.group(1).upper()
                line = text[:m.start()].count("\n") + 1
                if default is None or (soft and not default.get("soft")) or (soft == bool(default.get("soft")) and v < default["seconds"]):
                    default = {"kind": "celery_default", "seconds": v, "soft": soft, "file": rel, "line": line, "default": False,
                               "words": f"Celery {'soft ' if soft else ''}time limit for every task: {v:g} s ({rel}:{line})"}
        if "task" not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        consts = _module_consts(tree)

        def opts(call: ast.Call) -> dict:
            got = {}
            for kw in call.keywords or []:
                if kw.arg in _SOFT + _HARD:
                    v = _eval(kw.value, consts)
                    if v and v > 0:
                        got["soft" if kw.arg in _SOFT else "hard"] = v
            return got
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if _task_call(dec) or _task_bare(dec):
                        tasks[node.name] = {"file": rel, "line": dec.lineno, **(opts(dec) if isinstance(dec, ast.Call) else {})}
            elif isinstance(node, ast.Call) and _task_call(node.func) and node.args and isinstance(node.args[0], ast.Name):
                tasks[node.args[0].id] = {"file": rel, "line": node.lineno, **opts(node.func)}
    cache["celery"] = {"tasks": tasks, "default": default}
    return cache["celery"]


def task_limit(name: str, root: Path, cache: dict) -> dict | None:
    """The limit of the Celery task `name` (its own, else the settings' default); None when it is not a task or no
    limit is stated."""
    c = celery(root, cache)
    t = c["tasks"].get(name)
    if not t:
        return None
    if t.get("soft") or t.get("hard"):
        v = t.get("soft") or t["hard"]
        both = f"soft {t['soft']:g} s, hard {t['hard']:g} s" if t.get("soft") and t.get("hard") else f"{v:g} s"
        return {"kind": "celery_task", "seconds": v, "file": t["file"], "line": t["line"], "default": False,
                "words": f"Celery task {name}: {both} ({t['file']}:{t['line']})"}
    return dict(c["default"]) if c["default"] else None


def request(root: Path, cache: dict, cfg: dict | None = None) -> dict | None:
    """The request limit of a Python web worker: gunicorn's `--timeout` where the deployment starts it; gunicorn's own
    default when it is started with none; None when gunicorn is not started anywhere."""
    if "request" in cache:
        return cache["request"]
    cfg = {**DEFAULTS, **(cfg or {})}
    best, seen = None, None
    for rel in _files(root, cache):
        if not DEPLOY_FILE.search(rel):
            continue
        text = _read(root, rel)
        conf = re.search(r"gunicorn[^/]*\.py$", rel) is not None
        for i, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if conf:
                m = re.match(r"\s*timeout\s*=\s*([\d_ *]+)", line)
                v = number(m.group(1)) if m else None
            elif re.search(r"gunicorn", line, re.I):
                seen = seen or (rel, i)
                m = _GUNICORN_T.search(line)
                v = float(m.group(1)) if m else None
            else:
                continue
            if v and (best is None or v > best["seconds"]):
                best = {"kind": "request", "seconds": v, "file": rel, "line": i, "default": False,
                        "words": f"gunicorn kills a request's worker after {v:g} s ({rel}:{i})"}
    if best is None and seen:
        v = float(cfg["gunicorn_default_timeout_s"])
        best = {"kind": "request", "seconds": v, "file": seen[0], "line": seen[1], "default": True,
                "words": f"gunicorn kills a request's worker after {v:g} s: its default, no --timeout given ({seen[0]}:{seen[1]})"}
    cache["request"] = best
    return best


def route(root: Path, route_file: str, cache: dict) -> dict | None:
    """`export const maxDuration` in the route's file, else a vercel.json `functions` entry whose glob matches it."""
    text = _read(root, route_file)
    m = _MAX_DURATION.search(text)
    if m:
        v = number(m.group(1))
        line = text[:m.start()].count("\n") + 1
        if v:
            return {"kind": "route", "seconds": v, "file": route_file, "line": line, "default": False,
                    "words": f"the route's maxDuration: {v:g} s ({route_file}:{line})"}
    try:
        doc = json.loads(_read(root, "vercel.json") or "{}")
    except ValueError:
        doc = {}
    for glob, spec in ((doc.get("functions") or {}) if isinstance(doc, dict) else {}).items():
        if isinstance(spec, dict) and spec.get("maxDuration") and fnmatch.fnmatch(route_file, glob.lstrip("./")):
            v = float(spec["maxDuration"])
            return {"kind": "route", "seconds": v, "file": "vercel.json", "line": 1, "default": False,
                    "words": f"vercel.json maxDuration for {glob}: {v:g} s"}
    return None


def prisma_timeout(args_text: str, where: str, cfg: dict | None = None) -> dict:
    """The limit of a Prisma interactive transaction from the text of its call's arguments."""
    cfg = {**DEFAULTS, **(cfg or {})}
    m = re.search(r"\btimeout\s*:\s*([\d_ *]+)", args_text or "")
    v = number(m.group(1)) if m else None
    if v:
        return {"kind": "prisma_tx", "seconds": v / 1000.0, "file": where.rsplit(":", 1)[0], "line": int(where.rsplit(":", 1)[1]),
                "default": False, "words": f"the interactive transaction's timeout: {v / 1000.0:g} s ({where})"}
    ms = float(cfg["prisma_interactive_timeout_ms"])
    return {"kind": "prisma_tx", "seconds": ms / 1000.0, "file": where.rsplit(":", 1)[0], "line": int(where.rsplit(":", 1)[1]),
            "default": True, "words": f"the interactive transaction's timeout: {ms / 1000.0:g} s, Prisma's default (no timeout option) ({where})"}


def transaction_timeout(root: Path, cache: dict) -> dict | None:
    """PostgreSQL `transaction_timeout` the application sets (code, config, a connection string)."""
    if "txt" in cache:
        return cache["txt"]
    got = None
    for rel in _files(root, cache):
        if not re.search(r"\.(py|[cm]?[jt]sx?|go|rb|ya?ml|toml|json|ini|conf|sql)$", rel):
            continue
        text = _read(root, rel)
        if "transaction_timeout" not in text:
            continue
        m = _TX_TIMEOUT.search(text)
        if m:
            v = float(m.group(1)) * {"ms": 0.001, "s": 1, "min": 60}.get((m.group(2) or "ms").lower(), 0.001)
            line = text[:m.start()].count("\n") + 1
            if v > 0:
                got = {"kind": "transaction", "seconds": v, "file": rel, "line": line, "default": False,
                       "words": f"PostgreSQL transaction_timeout {v:g} s ({rel}:{line})"}
                break
    cache["txt"] = got
    return got
