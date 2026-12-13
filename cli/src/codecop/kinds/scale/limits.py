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


# ---- limits on a whole unit of work: what stops a job, an activity, a message handler ------------------------------------
# Read for the proof list's Long run question (proofs/again.py): a unit that runs under one of these and keeps its results
# only when it finishes loses the whole run at the limit. Each unit is {kind, unit (the function's name), seconds (None when
# the number is not written where it is set), file, line, lang, words, code?}. `code`: a timeout the code puts around a call
# (asyncio.wait_for / asyncio.timeout, tokio::time::timeout, Go context.WithTimeout); it counts only when the call is a
# whole job or batch, which the question's reader decides (the wrapped function itself holds the loop). The kinds:
#
#   celery_task / celery_default   a Celery task's own time limit, or the settings' (an env-with-default value too)
#   temporal_py / temporal_go / temporal_ts   an activity's start_to_close / schedule_to_close timeout where it is
#                  executed (Python execute_activity, Go ActivityOptions + ExecuteActivity, TS proxyActivities), a child
#                  workflow's execution / run timeout
#   rq_job / rq_default   `enqueue(fn, job_timeout=)`, `@job(queue, timeout=)`; RQ_DEFAULT_TIMEOUT for an enqueued function
#   dramatiq       `@dramatiq.actor(time_limit=ms)`
#   airflow        `execution_timeout=` on a PythonOperator's callable or a `@task(execution_timeout=)`
#   ack_wait       NATS `ack_wait` / `AckWait`: a message not acked in time is delivered again (the handlers that ack)
#   visibility     SQS `VisibilityTimeout=` where messages are received: the receiving function
#   max_duration   `export const maxDuration = N` in a route file: the route's exported handlers
#   asyncio_wait_for / asyncio_timeout / tokio_timeout / go_ctx   (code) see above

# the words that name such a limit (git grep, fixed strings: one pass over the checkout)
UNIT_WORDS = ("start_to_close_timeout", "schedule_to_close_timeout", "StartToCloseTimeout", "ScheduleToCloseTimeout", "startToCloseTimeout",
              "scheduleToCloseTimeout", "execution_timeout", "WorkflowExecutionTimeout", "WorkflowRunTimeout", "job_timeout", "DEFAULT_TIMEOUT",
              "@job(", "time_limit", "TIME_LIMIT", "ack_wait", "AckWait", "ackWait", "VisibilityTimeout", "maxDuration", "wait_for(",
              "asyncio.timeout", "async_timeout", "time::timeout", "timeout(Duration", "context.WithTimeout", "context.WithDeadline",
              "defn(name", "RegisterActivityWithOptions")
UNIT_EXT = (".py", ".go", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".rs")
UNIT_SKIP = re.compile(r"(^|/)(node_modules|vendor|dist|build|examples?|samples?|docs?|migrations)/|\.d\.ts$")
KIND_WORDS = {"celery_task": "Celery task time limit", "celery_default": "Celery time limit for every task",
              "temporal_py": "Temporal activity timeout", "temporal_go": "Temporal activity timeout", "temporal_ts": "Temporal activity timeout",
              "temporal_child": "Temporal child workflow timeout", "rq_job": "RQ job timeout", "rq_default": "RQ default job timeout",
              "dramatiq": "Dramatiq time limit", "airflow": "Airflow execution_timeout", "ack_wait": "NATS ack wait",
              "visibility": "SQS visibility timeout", "max_duration": "maxDuration", "asyncio_wait_for": "asyncio.wait_for",
              "asyncio_timeout": "asyncio.timeout", "tokio_timeout": "tokio::time::timeout", "go_ctx": "context.WithTimeout"}
LANG_OF = {".py": "python", ".go": "go", ".ts": "typescript", ".tsx": "typescript", ".js": "typescript", ".mjs": "typescript",
           ".cjs": "typescript", ".rs": "rust"}
_ACTIVITY_CALLS = ("execute_activity", "start_activity", "execute_activity_method", "start_activity_method", "execute_local_activity",
                   "start_local_activity", "execute_local_activity_method", "start_local_activity_method")
_CHILD_CALLS = ("execute_child_workflow", "start_child_workflow")
_TD = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400, "milliseconds": 0.001, "weeks": 604800}


def dur_words(seconds: float | None) -> str:
    """"1 hour", "30 minute", "90 s": the limit as the question says it ("a 1 hour limit")."""
    if not seconds or seconds <= 0:
        return ""
    s = float(seconds)
    if s >= 3600 and s % 3600 == 0:
        return f"{s / 3600:g} hour"
    if s >= 3600:
        return f"{s / 3600:.1f} hour".replace(".0 ", " ")
    if s >= 120 and s % 60 == 0:
        return f"{s / 60:g} minute"
    return f"{s:g} s"


def _grep(root: Path, words: tuple) -> list[str]:
    """Tracked and untracked source files (not ignored) that name one of `words` (git grep; a walk where git fails)."""
    import subprocess
    try:
        got = subprocess.run(["git", "-C", str(root), "grep", "--untracked", "-I", "-l", "-F", *[x for w in words for x in ("-e", w)], "--",
                              *[f"*{e}" for e in UNIT_EXT]], capture_output=True, text=True, timeout=60)
        if got.returncode in (0, 1):
            return [p for p in got.stdout.splitlines() if p and not UNIT_SKIP.search(p) and not TEST_PATH.search(p)]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return [rel for rel in _files(root, {}) if rel.endswith(UNIT_EXT) and not UNIT_SKIP.search(rel) and any(w in _read(root, rel) for w in words)]


def _consts_py(tree) -> dict:
    """Module constants that are numbers or timedeltas, in seconds for a timedelta."""
    out: dict = {}
    for st in getattr(tree, "body", []):
        if isinstance(st, (ast.Assign, ast.AnnAssign)):
            tgt = st.targets[0] if isinstance(st, ast.Assign) and len(st.targets) == 1 else getattr(st, "target", None)
            if isinstance(tgt, ast.Name) and st.value is not None:
                v = secs_py(st.value, out)
                if v is not None:
                    out[tgt.id] = v
    return out


def _env_default(node) -> float | None:
    """`os.getenv("X", 1800)`, `int(os.environ.get("X", "1800"))`, `__get_int("X", 1800)`: the default number."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("int", "float") and node.args:
        return _env_default(node.args[0])
    if isinstance(node, ast.Call) and len(node.args) >= 2 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        d = node.args[1]
        if isinstance(d, ast.Constant) and isinstance(d.value, (int, float, str)) and not isinstance(d.value, bool):
            try:
                return float(str(d.value).replace("_", ""))
            except ValueError:
                return None
    return None


def secs_py(node, consts: dict | None = None) -> float | None:
    """Seconds from a number, simple arithmetic, a module constant or `timedelta(...)`; None when it is not written here."""
    consts = consts or {}
    v = _eval(node, consts)
    if v is not None:
        return v
    if isinstance(node, ast.Call):
        f = node.func
        n = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        if n == "timedelta":
            tot = 0.0
            if node.args:
                x = _eval(node.args[0], consts)
                if x is None:
                    return None
                tot += x * 86400
            for kw in node.keywords:
                x = _eval(kw.value, consts)
                if x is None or kw.arg not in _TD:
                    return None
                tot += x * _TD[kw.arg]
            return tot or None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        a, b = secs_py(node.left, consts), secs_py(node.right, consts)
        return a * b if a is not None and b is not None else None
    return None


def _callee(node) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split(".")[-1] or None
    return None


# the kinds whose unit is a function of the very file that states the limit (a decorator, a handler that acks, a route)
HERE = ("celery_task", "celery_default", "dramatiq", "ack_wait", "visibility", "max_duration")


def _unit(kind: str, unit: str, seconds, rel: str, line: int, lang: str, **more) -> dict:
    s = float(seconds) if isinstance(seconds, (int, float)) and seconds > 0 else None
    w = f"{KIND_WORDS.get(kind, kind)}{' ' + dur_words(s) if s else ''} ({rel}:{line})"
    return {"kind": kind, "unit": unit, "seconds": s, "file": rel, "line": int(line), "lang": lang, "words": w,
            **({"here": True} if kind in HERE or more.get("batch") else {}), **more}


_ENV_SETTING = re.compile(r"^\s*(?:app\.conf\.|celery_app\.conf\.|CELERY_|CELERYD_)?(TASK_SOFT_TIME_LIMIT|TASK_TIME_LIMIT|task_soft_time_limit|"
                          r"task_time_limit)\s*(?::\s*[\w\[\]., ]+)?=\s*(.+)$", re.M | re.I)
_RQ_DEFAULT = re.compile(r"(?:RQ_DEFAULT_TIMEOUT|['\"]DEFAULT_TIMEOUT['\"])\s*[:=]\s*(\d[\d_]*)")


def _parse(text: str):
    """ast.parse without the warnings a repository's own strings raise (an invalid escape); None when it does not parse."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return ast.parse(text)
        except (SyntaxError, ValueError):
            return None


def _py_units(rel: str, text: str, out: list, names: dict, defaults: dict) -> None:
    tree = _parse(text)
    if tree is None:
        return
    consts = _consts_py(tree)
    for m in _ENV_SETTING.finditer(text):           # a Celery default, an env value with a default number included
        try:
            v = number(m.group(2).split("#")[0]) or _env_default(ast.parse(m.group(2).split("#")[0].strip(), mode="eval").body)
        except SyntaxError:
            v = None
        if v and v > 0:
            soft = "SOFT" in m.group(1).upper()
            cur = defaults.get("celery")
            if cur is None or (soft and not cur.get("soft")):
                defaults["celery"] = {"seconds": v, "soft": soft, "file": rel, "line": text[:m.start()].count("\n") + 1}
    m = _RQ_DEFAULT.search(text)
    if m and "rq" not in defaults:
        defaults["rq"] = {"seconds": float(m.group(1).replace("_", "")), "file": rel, "line": text[:m.start()].count("\n") + 1}
    lines = text.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fname = _callee(node.func) or ""
            kws = {k.arg: k.value for k in node.keywords if k.arg}
            if fname in _ACTIVITY_CALLS + _CHILD_CALLS and node.args:
                keys = ("start_to_close_timeout", "schedule_to_close_timeout") if fname in _ACTIVITY_CALLS else ("execution_timeout", "run_timeout")
                k = next((k for k in keys if k in kws), None)
                a0 = node.args[0]       # a registered name ("redteam.execute") is kept whole until the names are known
                n = a0.value if isinstance(a0, ast.Constant) and isinstance(a0.value, str) else _callee(a0)
                if k and n:
                    out.append(_unit("temporal_py" if fname in _ACTIVITY_CALLS else "temporal_child", n, secs_py(kws[k], consts), rel,
                                     node.lineno, "python", setting=k))
            elif "job_timeout" in kws and fname.startswith(("enqueue", "schedule")) and node.args and isinstance(node.args[0], (ast.Name, ast.Attribute)):
                out.append(_unit("rq_job", _callee(node.args[0]) or "", secs_py(kws["job_timeout"], consts), rel, node.lineno, "python"))
            elif fname.startswith("enqueue") and node.args and isinstance(node.args[0], (ast.Name, ast.Attribute)) and "job_timeout" not in kws:
                out.append({"kind": "rq_enqueued", "unit": _callee(node.args[0]) or "", "file": rel, "line": node.lineno})
            elif fname.endswith("Operator") and "execution_timeout" in kws and "python_callable" in kws:
                n = _callee(kws["python_callable"])
                if n:
                    out.append(_unit("airflow", n, secs_py(kws["execution_timeout"], consts), rel, node.lineno, "python"))
            elif fname == "wait_for" and node.args and isinstance(node.args[0], ast.Call) and not _in_loop_py(tree, node):
                inner = node.args[0]
                t = kws.get("timeout") or (node.args[1] if len(node.args) > 1 else None)
                s = secs_py(t, consts) if t is not None else None
                if _callee(inner.func) == "gather":
                    fn = _enclosing_py(tree, node)
                    if fn is not None:      # a batch: the function that builds the gathered tasks holds the loop
                        out.append(_unit("asyncio_wait_for", fn.name, s, rel, node.lineno, "python", code=True, batch=True))
                else:
                    n = _callee(inner.func)
                    if n:
                        out.append(_unit("asyncio_wait_for", n, s, rel, node.lineno, "python", code=True))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                dn = _callee(dec.func) if isinstance(dec, ast.Call) else _callee(dec)
                kws = {k.arg: k.value for k in dec.keywords if k.arg} if isinstance(dec, ast.Call) else {}
                if dn in ("shared_task", "task") or (isinstance(dec, (ast.Call, ast.Attribute)) and dn == "task"):
                    if "execution_timeout" in kws:
                        out.append(_unit("airflow", node.name, secs_py(kws["execution_timeout"], consts), rel, dec.lineno, "python", here=True))
                        continue
                    got = {k: secs_py(kws[k], consts) for k in ("soft_time_limit", "time_limit") if k in kws}
                    v = got.get("soft_time_limit") or got.get("time_limit")
                    if got:
                        out.append(_unit("celery_task", node.name, v, rel, dec.lineno, "python"))
                    else:
                        out.append({"kind": "celery_plain", "unit": node.name, "file": rel, "line": dec.lineno})
                elif dn == "actor" and "time_limit" in kws:
                    ms = secs_py(kws["time_limit"], consts)
                    out.append(_unit("dramatiq", node.name, ms / 1000.0 if ms else None, rel, dec.lineno, "python"))
                elif dn == "job" and "timeout" in kws:
                    out.append(_unit("rq_job", node.name, secs_py(kws["timeout"], consts), rel, dec.lineno, "python", here=True))
                elif dn == "defn" and isinstance(dec, ast.Call) and isinstance(kws.get("name"), ast.Constant):
                    names[str(kws["name"].value)] = node.name
        elif isinstance(node, ast.AsyncWith) and not _in_loop_py(tree, node):
            for item in node.items:
                c = item.context_expr
                if isinstance(c, ast.Call) and _callee(c.func) in ("timeout", "timeout_at") and c.args:
                    s = secs_py(c.args[0], consts)
                    for st in node.body:        # the awaited calls the block runs: each a candidate whole unit
                        for sub in ast.walk(st):
                            if isinstance(sub, ast.Await) and isinstance(sub.value, ast.Call):
                                n = _callee(sub.value.func)
                                if n:
                                    out.append(_unit("asyncio_timeout", n, s, rel, node.lineno, "python", code=True))
    if re.search(r"ack_wait\s*=", text) or "VisibilityTimeout" in text:
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            seg = "\n".join(lines[fn.lineno - 1:getattr(fn, "end_lineno", fn.lineno)])
            if re.search(r"\.ack\(\s*\)", seg) and re.search(r"ack_wait\s*=", text):
                m = re.search(r"ack_wait\s*=\s*([\d_.]+(?:\s*\*\s*[\d_.]+)*|\w+)", text)
                v = number(m.group(1), consts) if m else None
                out.append(_unit("ack_wait", fn.name, v, rel, text[:m.start()].count("\n") + 1 if m else fn.lineno, "python"))
            vm = re.search(r"VisibilityTimeout\s*=\s*([\d_.]+(?:\s*\*\s*[\d_.]+)*|\w+)", seg)
            if vm and "receive_message" in seg:
                out.append(_unit("visibility", fn.name, number(vm.group(1), consts), rel, fn.lineno + seg[:vm.start()].count("\n"), "python"))


def _enclosing_py(tree, target):
    best = None
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= target.lineno <= getattr(n, "end_lineno", n.lineno):
            if best is None or n.lineno >= best.lineno:
                best = n
    return best


def _in_loop_py(tree, target) -> bool:
    """Whether a statement sits inside a loop of its function (a per-item timeout, not a limit on the whole)."""
    fn = _enclosing_py(tree, target)
    for n in ast.walk(fn if fn is not None else tree):
        if isinstance(n, (ast.For, ast.AsyncFor, ast.While)) and n.lineno < target.lineno <= getattr(n, "end_lineno", n.lineno):
            return True
    return False


GO_FUNC = re.compile(r"^func\s+(?:\(\s*\w+\s+\*?[\w.\[\]]+\s*\)\s*)?(\w+)\s*(?:\[[^\]]*\])?\(", re.M)
_GO_DUR = re.compile(r"(StartToCloseTimeout|ScheduleToCloseTimeout|WorkflowExecutionTimeout|WorkflowRunTimeout)\s*:\s*([^,}\n]+)")
_GO_EXEC = re.compile(r"\bExecute(?:Local)?Activity\(\s*\w+\s*,\s*([\w.\"]+)")
_GO_CHILD = re.compile(r"\bExecuteChildWorkflow\(\s*\w+\s*,\s*([\w.\"]+)")
_GO_REG = re.compile(r"RegisterActivityWithOptions\(\s*[\w.]*?(\w+)\s*,\s*activity\.RegisterOptions\{\s*Name:\s*([\w.]+|\"[^\"]+\")")
_GO_CONST = re.compile(r"^\s*(?:const\s+|var\s+)?(\w+)\s*(?:time\.Duration\s*)?=\s*([^\n/]+)", re.M)
_GO_CTX = re.compile(r"(\w+)\s*,\s*\w+\s*:?=\s*context\.With(?:Timeout|Deadline)\(\s*\w+\s*,\s*([^)\n]+(?:\([^)]*\))?[^)\n]*)\)")
_GO_LOOP = re.compile(r"\bfor\b[^{\n]*\{")


def go_secs(expr: str, consts: dict | None = None) -> float | None:
    """Seconds from `30 * time.Minute`, `time.Hour`, `2*time.Hour + 30*time.Minute`, a package constant; None otherwise."""
    e = " ".join(str(expr).split()).rstrip(",")
    if consts and e in consts:
        return consts[e]
    total = 0.0
    parts = [p.strip() for p in e.split("+")]
    for p in parts:
        m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)\s*\*\s*)?(?:time\.Duration\(\s*(\d+)\s*\)\s*\*\s*)?time\.(Hour|Minute|Second|Millisecond)(?:\s*\*\s*(\d+(?:\.\d+)?))?", p)
        if not m:
            m2 = re.fullmatch(r"(\w+)\s*\*\s*time\.(Hour|Minute|Second|Millisecond)", p)
            if m2 and consts and m2.group(1) in consts:
                total += consts[m2.group(1)] * {"Hour": 3600, "Minute": 60, "Second": 1, "Millisecond": 0.001}[m2.group(2)]
                continue
            return None
        k = float(m.group(1) or m.group(2) or m.group(4) or 1)
        total += k * {"Hour": 3600, "Minute": 60, "Second": 1, "Millisecond": 0.001}[m.group(3)]
    return total or None


def _brace_end(text: str, start: int) -> int:
    i = text.find("{", start)
    if i < 0:
        return len(text)
    depth, n, in_s = 0, len(text), None
    while i < n:
        c = text[i]
        if in_s:
            if c == "\\":
                i += 2
                continue
            if c == in_s:
                in_s = None
        elif c in "\"'`":
            in_s = c
        elif c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _go_funcs(text: str) -> list[tuple]:
    """(name, start offset, end offset) of each func of a Go file."""
    out = []
    for m in GO_FUNC.finditer(text):
        out.append((m.group(1), m.start(), _brace_end(text, m.end() - 1)))
    return out


def _go_units(rel: str, text: str, out: list, names: dict, pkg_consts: dict) -> None:
    for name, a, b in _go_funcs(text):
        body = text[a:b]
        line0 = text[:a].count("\n") + 1
        durs = list(_GO_DUR.finditer(body))
        if durs:
            for m in _GO_EXEC.finditer(body):
                # the activity options set nearest before this call (a function may set several)
                before = [d for d in durs if d.start() < m.start() and d.group(1) in ("StartToCloseTimeout", "ScheduleToCloseTimeout")]
                before = before or [d for d in durs if d.group(1) in ("StartToCloseTimeout", "ScheduleToCloseTimeout")]
                if before:
                    s = go_secs(before[-1].group(2), pkg_consts)
                    out.append(_unit("temporal_go", m.group(1).strip('"').split(".")[-1], s, rel, line0 + body[:m.start()].count("\n"), "go"))
            durs = [(d.group(1), d.group(2)) for d in durs]
            cs = [go_secs(d[1], pkg_consts) for d in durs if d[0] in ("WorkflowExecutionTimeout", "WorkflowRunTimeout")]
            for m in _GO_CHILD.finditer(body):
                if cs:
                    out.append(_unit("temporal_child", m.group(1).strip('"').split(".")[-1], max((x for x in cs if x), default=None), rel,
                                     line0 + body[:m.start()].count("\n"), "go"))
        loops = [(lm.start(), _brace_end(body, lm.end() - 1)) for lm in _GO_LOOP.finditer(body)]
        for m in _GO_CTX.finditer(body):
            if any(s0 < m.start() < e0 for s0, e0 in loops):
                continue        # a timeout per item of a loop: a limit on one call, not on the whole
            ctx = m.group(1)
            after = body[m.end():]
            for cm in re.finditer(r"(?:\b\w+\.)?(\w+)\(\s*" + re.escape(ctx) + r"\b", after):
                out.append(_unit("go_ctx", cm.group(1), go_secs(m.group(2), pkg_consts), rel, line0 + body[:m.start()].count("\n"), "go", code=True))
                break       # the first call the bounded context is handed to
        if re.search(r"\.Ack\(\s*\)", body) and pkg_consts.get("__ack__"):
            w = pkg_consts["__ack__"]
            out.append(_unit("ack_wait", name, w[0], w[1], w[2], "go"))
    for m in _GO_REG.finditer(text):
        names[m.group(2).strip('"').split(".")[-1]] = m.group(1)


def _go_pkg_consts(root: Path, rel: str, cache: dict) -> dict:
    """The Go package's duration constants (its folder's files), and its NATS AckWait if one is set there."""
    d = os.path.dirname(rel)
    key = ("gopkg", d)
    if key in cache:
        return cache[key]
    out: dict = {}
    try:
        names = sorted(f for f in os.listdir(root / d if d else root) if f.endswith(".go") and not f.endswith("_test.go"))
    except OSError:
        names = []
    texts = [((f"{d}/{f}" if d else f), _read(root, f"{d}/{f}" if d else f)) for f in names[:200]]
    for _ in range(2):      # constants built from constants
        for _f, t in texts:
            for m in _GO_CONST.finditer(t):
                if m.group(1) not in out:
                    v = go_secs(m.group(2), out)
                    if v:
                        out[m.group(1)] = v
    for f, t in texts:
        m = re.search(r"\bAckWait\s*[:(]\s*([^,\n)}]+(?:\))?)", t)
        if m:
            out["__ack__"] = (go_secs(m.group(1), out), f, t[:m.start()].count("\n") + 1)
            break
    cache[key] = out
    return out


_TS_PROXY = re.compile(r"(?:const|let|var)\s*\{([^}]*)\}\s*=\s*proxy(?:Local)?Activities\b[^(]*\(\s*\{([^}]*)\}", re.S)
_TS_MAXDUR = re.compile(r"^\s*export\s+const\s+maxDuration\s*(?::\s*\w+\s*)?=\s*([\d_]+)", re.M)


def ts_secs(value: str) -> float | None:
    """Seconds from a Temporal TS duration: '10 minutes', '1h', '30s', or a number of milliseconds."""
    v = str(value).strip().strip("'\"`")
    if re.fullmatch(r"[\d_]+(?:\.\d+)?", v):
        return float(v.replace("_", "")) / 1000.0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?|d|days?)", v, re.I)
    if not m:
        return None
    u = m.group(2).lower()
    mult = 0.001 if u.startswith("ms") or u.startswith("milli") else 1 if u.startswith("s") else 60 if u.startswith("m") else 3600 if u.startswith("h") else 86400
    return float(m.group(1)) * mult


def _ts_units(rel: str, text: str, out: list) -> None:
    for m in _TS_PROXY.finditer(text):
        opts = m.group(2)
        lm = re.search(r"\b(startToCloseTimeout|scheduleToCloseTimeout)\s*:\s*([^,\n}]+)", opts)
        if not lm:
            continue
        s = ts_secs(lm.group(2))
        line = text[:m.start()].count("\n") + 1
        for n in re.findall(r"(\w+)\s*(?:[,:]|$)", m.group(1)):
            out.append(_unit("temporal_ts", n, s, rel, line, "typescript"))
    m = _TS_MAXDUR.search(text)
    if m:
        v = number(m.group(1))
        line = text[:m.start()].count("\n") + 1
        for n in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            if re.search(r"function\s+%s\b|const\s+%s\b" % (n, n), text):
                out.append(_unit("max_duration", n, v, rel, line, "typescript"))
    am = re.search(r"\back_?[wW]ait\s*:\s*(?:nanos\(\s*([\d_]+)\s*\)|([\d_]+))", text)
    if am:
        ms = float((am.group(1) or "0").replace("_", "")) / 1000.0 if am.group(1) else None
        for fm in re.finditer(r"(?:async\s+)?function\s+(\w+)|(?:const|let)\s+(\w+)\s*=\s*async", text):
            n = fm.group(1) or fm.group(2)
            body = text[fm.start():_brace_end(text, fm.end())]
            if re.search(r"\.ack\(\s*\)", body):
                out.append(_unit("ack_wait", n, ms, rel, text[:am.start()].count("\n") + 1, "typescript"))


_RS_TIMEOUT = re.compile(r"\b(?:tokio::time::)?timeout\(\s*(Duration::from_(secs|millis|secs_f64|mins)\(\s*([\d_.]+)\s*\)|[\w:]+)\s*,\s*"
                         r"(?:self\.)?(?:[\w:]+::)?(\w+)\s*\(")


def _rs_units(rel: str, text: str, out: list) -> None:
    if "timeout(" not in text:
        return
    for m in _RS_TIMEOUT.finditer(text):
        before = text[max(0, text.rfind("\n", 0, m.start()) - 400):m.start()]
        if re.search(r"\bfor\s+\w+\s+in\b[^\n]*\{[^}]*$", before):
            continue        # inside a loop: a limit on one call
        s = None
        if m.group(2):
            s = float(m.group(3).replace("_", "")) * {"secs": 1, "millis": 0.001, "secs_f64": 1, "mins": 60}[m.group(2)]
        out.append(_unit("tokio_timeout", m.group(4), s, rel, text[:m.start()].count("\n") + 1, "rust", code=True))


def units(root: Path, extra: list[str] | None = None, cache: dict | None = None) -> list[dict]:
    """Every unit of work the repository puts under a whole-unit time limit, from the files that name one (git grep)
    and `extra` (files whose decorators to read: the proof list's changed and nearby files). A Celery task with no limit
    of its own gets the settings' default; an enqueued RQ function with none gets RQ_DEFAULT_TIMEOUT."""
    cache = cache if cache is not None else {}
    if "units" in cache:
        return cache["units"]
    root = Path(root)
    files = list(dict.fromkeys(_grep(root, UNIT_WORDS) + [p for p in extra or [] if p.endswith(UNIT_EXT)]))
    out: list[dict] = []
    names: dict = {}
    defaults: dict = {}
    for rel in files[:3000]:
        text = _read(root, rel)
        if not text:
            continue
        lang = LANG_OF.get(os.path.splitext(rel)[1])
        if lang == "python":
            _py_units(rel, text, out, names, defaults)
        elif lang == "go":
            _go_units(rel, text, out, names, _go_pkg_consts(root, rel, cache))
        elif lang == "typescript":
            _ts_units(rel, text, out)
        elif lang == "rust":
            _rs_units(rel, text, out)
    final = []
    for u in out:
        if u["kind"] == "celery_plain":
            d = defaults.get("celery")
            if d:
                final.append(_unit("celery_default", u["unit"], d["seconds"], d["file"], d["line"], "python", at=f"{u['file']}:{u['line']}"))
            continue
        if u["kind"] == "rq_enqueued":
            d = defaults.get("rq")
            if d:
                final.append(_unit("rq_default", u["unit"], d["seconds"], d["file"], d["line"], "python", at=f"{u['file']}:{u['line']}"))
            continue
        if u["unit"] in names:      # a registered activity name: the function that runs it
            u["unit"] = names[u["unit"]]
        u["unit"] = str(u["unit"]).split(".")[-1]
        if u["unit"]:
            final.append(u)
    seen, uniq = set(), []
    for u in final:
        k = (u["kind"], u["unit"], u["file"], u["line"])
        if k not in seen:
            seen.add(k)
            uniq.append(u)
    cache["units"] = uniq
    return uniq
