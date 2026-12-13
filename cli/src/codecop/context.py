"""One context layer, built once per scan from the readers that exist (`context.json`, beside inventory.json).

The facts a verdict turns on, each read once and kept with where it was read: `{value, basis, at, reader}`, `at` a
`path:line` of the repository. The gate (ctxgate.py) checks shown items and owner questions against them; the review
gets them as a block of facts for the files it reads.

  engines   the database engines and the file that shows each (inventory)
  files     a file's role when the code says it: client (a "use client" module), migration, seed or script (runsonce)
  entries   per HTTP entry point, the length cap on every text field of its request body (pydantic Field / constr)
  loops     per loop (file:line), how many items it sees: a framework list's page size or no pagination (pagesize.py),
            a literal batch size passed to the call it iterates, a cap on every call path (scale/longrun.input_cap)
  tables    primary key, unique keys (each with its line and a partial key's WHERE; inventory tables and the migration
            readers of ctxread.py) and row-level security (SQL files, SQL run by migration code)
  locks     lines that take a row or advisory lock, per file
  handlers  global error handlers (errorhandlers.py)
  intent    active decision notes of the learnings store
  unknown   what a check asked for and no reader established: never a reason to drop an item, never a bound

Nothing here runs repository code: the readers parse with `ast` and read text.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path

FILE = "context.json"
VERSION = 3
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_USE_CLIENT = re.compile(r"""^\s*['"]use client['"]\s*;?\s*$""")
_BATCH_CALL = re.compile(r"\b(\w*(?:batch|limit|take|top|first|page|chunk)\w*)\(\s*(\d{1,6})\s*\)", re.I)
_RLS_ON = re.compile(r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([\w.\"]+)\s+(ENABLE|FORCE)\s+ROW\s+LEVEL\s+SECURITY", re.I)
_POLICY = re.compile(r"CREATE\s+POLICY\s+(\"?[\w ]+\"?)\s+ON\s+([\w.\"]+)", re.I)
_RLS_OFF = re.compile(r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([\w.\"]+)\s+(?:DISABLE|NO\s+FORCE)\s+ROW\s+LEVEL\s+SECURITY", re.I)
_LOCK = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE)\b|\bpg_(?:try_)?advisory(?:_xact)?_lock\b|\bLOCK\s+TABLE\b|"
                   r"select_for_update\(|with_for_update\(|lockForUpdate\(|\.setLock\(|forUpdate\(", re.I)
_MAX_TEXT = 400_000


def fact(value, basis: str, at: str | None, reader: str, **more) -> dict:
    return {"value": value, "basis": basis, "at": at, "reader": reader, **more}


_TEXTS: dict[tuple[str, str], str] = {}


def _read(root: Path, rel: str) -> str:
    key = (str(root), rel)
    if key in _TEXTS:
        return _TEXTS[key]
    try:
        p = (root / rel).resolve()
        text = "" if root.resolve() not in p.parents or p.stat().st_size > _MAX_TEXT else p.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        text = ""
    _TEXTS[key] = text
    return text


_TREES: dict[tuple[str, str], object] = {}


def _tree(root: Path, rel: str):
    """The parsed module (None: unreadable or not Python), once per file and build."""
    key = (str(root), rel)
    if key not in _TREES:
        try:
            _TREES[key] = ast.parse(_read(root, rel))
        except (SyntaxError, ValueError):
            _TREES[key] = None
    return _TREES[key]


def _load(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- readers

def file_role(root: Path, rel: str, is_test: bool = False) -> dict | None:
    """client, migration, seed or script, with the line that says it; None when the code does not say."""
    from .runsonce import RUNS_ONCE_PATH
    if rel.endswith(JS_EXT):
        for i, line in enumerate(_read(root, rel).splitlines()[:5], 1):
            if _USE_CLIENT.match(line):
                return fact("client", "code", f"{rel}:{i}", "use_client_directive")
            if line.strip() and not line.strip().startswith(("//", "/*", "*")):
                break
    if is_test:
        return fact("test", "code", f"{rel}:1", "inventory")
    if RUNS_ONCE_PATH.search(rel):
        low = rel.lower()
        role = "seed" if "seed" in low else "migration" if "migrat" in low else "script"
        return fact(role, "code", f"{rel}:1", "runsonce")
    return None


def _annotation_str(node) -> bool:
    s = ast.unparse(node) if node is not None else ""
    return bool(re.search(r"(^|\[|\s|\|)str($|\]|\s|\|)", s)) or "constr(" in s or "StringConstraints(" in s


def _max_length(node) -> int | None:
    """max_length=N of a Field(...) / constr(...) / StringConstraints(...) call anywhere in the expression."""
    for n in ast.walk(node) if node is not None else []:
        if isinstance(n, ast.Call):
            for kw in n.keywords:
                if kw.arg == "max_length" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
                    return kw.value.value
    return None


def _module_file(root: Path, here: str, module: str, level: int = 0) -> str | None:
    parts = module.split(".") if module else []
    if level:
        base = Path(here).parent
        for _ in range(level - 1):
            base = base.parent
        cands = [base.joinpath(*parts)]
    else:
        cands = [Path(*parts)] if parts else []
        for anc in Path(here).parents:      # a package below the repository root (backend/<pkg>/...)
            if str(anc) != ".":
                cands.append(anc.joinpath(*parts))
    for c in cands:
        for rel in (f"{c}.py", f"{c}/__init__.py"):
            if (root / rel).is_file():
                return rel
    return None


def _class_in(root: Path, rel: str, tree, name: str, depth: int = 0):
    """(file, ClassDef) of `name` defined in `rel` or imported into it (one hop)."""
    for n in tree.body:
        if isinstance(n, ast.ClassDef) and n.name == name:
            return rel, n
    if depth:
        return None
    for n in tree.body:
        if isinstance(n, ast.ImportFrom) and any((a.asname or a.name) == name for a in n.names):
            orig = next(a.name for a in n.names if (a.asname or a.name) == name)
            other = _module_file(root, rel, n.module or "", n.level)
            tree2 = _tree(root, other) if other else None
            return _class_in(root, other, tree2, orig, depth + 1) if tree2 is not None else None
    return None


def body_caps(root: Path, ep: dict) -> dict | None:
    """The text cap of an HTTP entry point's request (FastAPI): every text field of its body models and every text
    parameter has a max_length. {value: the largest, at, fields}; value None when a text field has none."""
    rel = str(ep.get("file") or "")
    if not rel.endswith(".py"):
        from .zodcaps import body_caps as zod_caps      # TypeScript / JavaScript: the zod schema the route names
        return zod_caps(root, ep)
    text = _read(root, rel)
    if "pydantic" not in text and "fastapi" not in text:
        return None
    tree = _tree(root, rel)
    if tree is None:
        return None
    name = str(ep.get("symbol") or "").split(".")[-1]
    fn = next((n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name), None)
    if fn is None:
        return None
    path_params = set(re.findall(r"\{(\w+)", str(ep.get("name") or "")))
    fields, open_ = [], []
    args = fn.args.args + fn.args.kwonlyargs
    defaults = dict(zip([a.arg for a in fn.args.args][::-1], fn.args.defaults[::-1])) | \
        {a.arg: d for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if d is not None}
    for a in args:
        ann = a.annotation
        if ann is None or a.arg in path_params or a.arg in ("self", "request"):
            continue
        src = ast.unparse(ann) + " " + (ast.unparse(defaults[a.arg]) if a.arg in defaults else "")
        if "Depends(" in src or "Header(" in src or "Cookie(" in src or "Path(" in src:
            continue
        if _annotation_str(ann):
            cap = _max_length(ann) or _max_length(defaults.get(a.arg))
            (fields if cap else open_).append((a.arg, cap, f"{rel}:{a.lineno}"))
            continue
        model = re.match(r"^(?:Annotated\[)?(\w+)", src)
        got = _class_in(root, rel, tree, model.group(1)) if model else None
        if not got:
            continue
        mrel, cls = got
        for st in cls.body:
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and _annotation_str(st.annotation):
                cap = _max_length(st.annotation) or _max_length(st.value)
                (fields if cap else open_).append((f"{a.arg}.{st.target.id}", cap, f"{mrel}:{st.lineno}"))
    if not fields and not open_:
        return None
    if open_:
        return fact(None, "code", open_[0][2], "pydantic_field", unit="chars", open=[f for f, _, _ in open_])
    top = max(fields, key=lambda f: f[1])
    return fact(top[1], "code", top[2], "pydantic_field", unit="chars", fields={f: c for f, c, _ in fields})


def loop_cap(root: Path, loop: dict, state: dict | None = None, deep: bool = True) -> dict | None:
    """How many items the loop sees, as the code states it: {value (None: every row), at, ...}; None when nothing does."""
    from . import pagesize
    page = pagesize.drf_list(root, loop) or pagesize.drf_nested(root, loop)
    if page:
        return fact(page[0], "code" if page[0] else "config", page[2] if len(page) > 2 else None, "pagesize", words=page[1])
    m = _BATCH_CALL.search(str(loop.get("over") or ""))
    if m and int(m.group(2)) >= 1:
        return fact(int(m.group(2)), "code", f"{loop.get('file')}:{loop.get('line')}", "literal_batch", words=f"{m.group(1)}({m.group(2)})")
    try:        # a bound on the read it iterates, or a literal list from every caller (ctxread.py)
        from .ctxread import loop_bound
        got = loop_bound(root, loop, (state if state is not None else {}).setdefault("ctxread", {}))
    except Exception:       # noqa: BLE001 -- not read: unknown
        got = None
    if got and got.get("value"):
        return got
    try:
        from .kinds.scale.longrun import input_cap
        got = input_cap(root, loop, state) if deep and loop.get("file") and loop.get("line") else None
    except Exception:       # noqa: BLE001 -- not read: unknown
        got = None
    if got and got.get("rows"):
        return fact(int(got["rows"]), "code", f"{got.get('file')}:{got.get('line')}", "longrun.input_cap", words=str(got.get("name") or ""))
    return None


def _py_sql_texts(text: str):
    """(sql text, line) run by a Python migration's forward code: RunSQL's first argument, and the strings a function
    run by RunPython (not its reverse) passes to execute(); `for t in NAMES:` over a module tuple or a literal list of names is expanded."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    consts = {}
    for n in tree.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            v = n.value
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                consts[n.targets[0].id] = [v.value]
            elif isinstance(v, (ast.Tuple, ast.List)) and v.elts and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in v.elts):
                consts[n.targets[0].id] = [e.value for e in v.elts]
    forward, reverse = set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, (ast.Attribute, ast.Name)):
            fname = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id
            if fname == "RunPython":
                kw = {k.arg: k.value for k in n.keywords}
                first = n.args[0] if n.args else kw.get("code")
                second = n.args[1] if len(n.args) > 1 else kw.get("reverse_code")
                if isinstance(first, ast.Name):
                    forward.add(first.id)
                if isinstance(second, ast.Name):
                    reverse.add(second.id)
            elif fname == "RunSQL":
                first = n.args[0] if n.args else next((k.value for k in n.keywords if k.arg == "sql"), None)
                for s in _render(first, {}, consts):
                    yield s, n.lineno

    def body(stmts, env):
        env = dict(env)
        for st in stmts:
            names = consts.get(st.iter.id) if isinstance(st, ast.For) and isinstance(st.iter, ast.Name) else \
                [e.value for e in st.iter.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)] \
                if isinstance(st, ast.For) and isinstance(st.iter, (ast.List, ast.Tuple)) else None
            if names and isinstance(st.target, ast.Name):
                for v in names:
                    yield from body(st.body, {**env, st.target.id: [v]})
                continue
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                got = _render(st.value, env, consts)
                if got:
                    env[st.targets[0].id] = got
            if isinstance(st, (ast.If, ast.With, ast.Try, ast.For, ast.While)):
                for name in ("body", "orelse", "finalbody"):
                    yield from body(getattr(st, name, None) or [], env)
                continue
            for n in ast.walk(st):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "execute" and n.args:
                    for s in _render(n.args[0], env, consts):
                        yield s, n.lineno

    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in forward and n.name not in reverse:
            yield from body(n.body, {})


def _render(node, env: dict, consts: dict) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id in consts and len(consts[node.id]) == 1:
        return consts[node.id]
    if isinstance(node, ast.JoinedStr):
        outs = [""]
        for part in node.values:
            if isinstance(part, ast.Constant):
                outs = [o + str(part.value) for o in outs]
            elif isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name):
                vals = env.get(part.value.id) or (consts.get(part.value.id) if len(consts.get(part.value.id) or []) == 1 else None)
                outs = [o + v for o in outs for v in vals or ["\x00"]]     # not known here: matches no table name
            else:
                outs = [o + "\x00" for o in outs]
        return outs
    return []


def rls(root: Path, files: list[str]) -> dict[str, dict]:
    """table -> {enabled, forced, policies: [{name, at}]}: SQL files (supabase_sql) and SQL a migration's code runs."""
    out: dict[str, dict] = {}

    def table(name: str) -> dict:
        return out.setdefault(name.replace('"', "").split(".")[-1].lower(), {"enabled": None, "forced": None, "policies": []})

    def scan(sql: str, at: str) -> None:
        for m in _RLS_ON.finditer(sql):
            table(m.group(1))["enabled" if m.group(2).upper() == "ENABLE" else "forced"] = at
        for m in _RLS_OFF.finditer(sql):
            t = table(m.group(1))
            t["enabled"] = t["forced"] = None
        for m in _POLICY.finditer(sql):
            table(m.group(2))["policies"].append({"name": m.group(1).strip('"'), "at": at})
    try:
        from .discover import supabase_sql
        p = supabase_sql.load(root)
        for t in p.rls:
            table(t)["enabled"] = p.defined_at.get(t) or ""
        for (t, _), pol in p.policies.items():
            table(t)["policies"].append({"name": pol.name, "at": pol.defined_at})
    except Exception:       # noqa: BLE001 -- the SQL files' reader: its part is unknown
        pass
    from .runsonce import RUNS_ONCE_PATH
    for rel in files:
        if not RUNS_ONCE_PATH.search(rel) or rel.endswith(".sql"):
            continue
        text = _read(root, rel)
        if "ROW LEVEL SECURITY" not in text.upper() and "CREATE POLICY" not in text.upper():
            continue
        if rel.endswith(".py"):
            for sql, line in _py_sql_texts(text):
                scan(sql, f"{rel}:{line}")
        else:
            for m in re.finditer(r"(`[^`]*`|'[^']*'|\"[^\"]*\")", text):
                scan(m.group(1), f"{rel}:{text.count(chr(10), 0, m.start()) + 1}")
    for t in out.values():      # an "enabled" with no line (a SQL file's table): its policies' line
        if t["enabled"] == "" and t["policies"]:
            t["enabled"] = t["policies"][0]["at"]
    return out


def _migration_files(root: Path, limit: int = 20000) -> list[str]:
    """Code files on a migration, seed or backfill path (runsonce), not SQL files (supabase_sql reads those)."""
    import os
    from .discover.supabase_sql import SKIP_DIRS
    from .runsonce import RUNS_ONCE_PATH
    out, seen = [], 0
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith("."))
        for n in sorted(names):
            seen += 1
            if seen > limit:
                return out
            rel = Path(d, n).relative_to(root).as_posix()
            if n.endswith((".py", ".rb", ".js", ".ts", ".go", ".java", ".kt", ".ex", ".exs", ".php", ".cs")) and RUNS_ONCE_PATH.search(rel):
                out.append(rel)
    return out


# --------------------------------------------------------------------------- building

def _hash(out_dir: Path) -> str:
    h = hashlib.sha256()
    try:        # a loop the patterns add later is read when asked for (ctxgate.loop_cap)
        h.update((out_dir / "inventory.json").read_bytes())
    except OSError:
        h.update(b"-")
    return h.hexdigest()[:16]


def _scope_key() -> str:
    """'' for a full scan; a --changed-since scan's base and head: its context holds only the loops the change reaches."""
    from . import changed
    a = changed.ACTIVE
    return f"{a.get('base') or ''}..{a.get('head') or ''}" if a is not None else ""


def _in_scope(pattern: dict) -> bool:
    """A loop pattern this scan reads the size of: every one, unless a --changed-since scan leaves it out (none of its
    member call sites in scope and its loop in no file in scope). A loop left out is read when a check asks for it."""
    from . import changed
    if changed.ACTIVE is None:
        return True
    files = set(changed.ACTIVE.get("scope_files") or ())
    return any(changed.keeps(m.get("site_id")) for m in pattern.get("members") or []) \
        or any(lp.get("file") in files for lp in pattern.get("loops") or [])


def build(root, out_dir) -> dict:
    """Every section from the readers; each one that fails is left out and named under `unknown`."""
    root, out_dir = Path(root), Path(out_dir)
    _TREES.clear()
    _TEXTS.clear()
    inv = _load(out_dir / "inventory.json") or {}
    pats = _load(out_dir / "patterns.json") or {}
    unknown: list[dict] = []
    ctx = {"version": VERSION, "commit": (inv.get("repo") or {}).get("commit") or "", "inventory_hash": _hash(out_dir), "scope": _scope_key(),
           "engines": [], "files": {}, "entries": {}, "loops": {}, "tables": {}, "locks": {}, "handlers": [], "intent": [], "unknown": unknown}

    def section(name, fn):
        try:
            fn()
        except Exception as e:      # noqa: BLE001 -- one reader that fails leaves its facts unknown, never the scan
            unknown.append({"fact": name, "about": "", "why": f"reader failed: {type(e).__name__}"})

    def engines():
        for ev in inv.get("version_evidence") or []:
            ctx["engines"].append(fact(ev.get("engine"), "config", ev.get("source"), "discover"))
        for eng, how in (inv.get("engine_evidence") or {}).items():
            if not any(e["value"] == eng for e in ctx["engines"]):
                ex = next((v.get("examples") or [] for v in (how or {}).values() if isinstance(v, dict)), [])
                ctx["engines"].append(fact(eng, "config", f"{ex[0]}:1" if ex else None, "discover"))

    sites = inv.get("call_sites") or []
    loops = [lp for p in pats.get("patterns") or [] if _in_scope(p) for lp in (p.get("loops") or [])[:1] if lp.get("file")]
    files = sorted({str(s.get("file")) for s in sites if s.get("file")} | {str(lp["file"]) for lp in loops}
                   | {str(e.get("file")) for e in inv.get("entry_points") or [] if e.get("file")})
    tests = {str(s.get("file")) for s in sites if s.get("is_test")}

    def roles():
        for rel in files:
            got = file_role(root, rel, rel in tests)
            if got:
                ctx["files"][rel] = {"role": got}

    def entries():
        for ep in inv.get("entry_points") or []:
            if ep.get("kind") != "http" or not ep.get("name"):
                continue
            cap = body_caps(root, ep)
            if cap is None:
                continue
            ctx["entries"][str(ep["name"])] = {"text_cap": cap}
            if cap["value"] is None:
                unknown.append({"fact": "text_chars", "about": f"entry:{ep['name']}", "why": f"no max_length on {', '.join(cap['open'])}"})

    def loop_facts():
        state: dict = {}
        for lp in loops:
            key = f"{lp['file']}:{lp.get('line')}"
            got = loop_cap(root, lp, state)
            ctx["loops"][key] = {"items": got}
            if not got:
                unknown.append({"fact": "items", "about": f"file:{lp['file']}", "why": f"nothing bounds the loop at {key}"})

    def tables():
        from . import ctxread
        for t in inv.get("tables") or []:
            name = str(t.get("name") or "").lower().split(".")[-1]
            if not name or t.get("test_only"):
                continue
            at = (t.get("defined_at") or [None])[0]
            rec = ctx["tables"].setdefault(name, {})
            basis = "code" if t.get("name_basis") == "orm" else "migration"
            if t.get("primary_key"):
                rec["primary_key"] = fact(t["primary_key"], basis, at, "inventory")
            ux = [ix for ix in t.get("indexes") or [] if ix.get("unique") and not ix.get("primary") and ix.get("columns")]
            if ux:      # each key with its own line and, for a partial one, its WHERE
                rec["uniques"] = fact([ix["columns"] for ix in ux], basis, ux[0].get("at") or at, "inventory",
                                      keys=[{"columns": ix["columns"], "where": ix.get("where") or "", "at": ix.get("at") or at} for ix in ux])
        st: dict = {}
        models = sorted({str(a).rsplit(":", 1)[0] for t in inv.get("tables") or [] for a in t.get("defined_at") or []
                         if str(a).rsplit(":", 1)[0].endswith(JS_EXT)})       # Sequelize models: their `indexes`
        for name, keys in ctxread.uniques(root, ctxread.migration_files(root, st) + models, st).items():
            rec = ctx["tables"].setdefault(name, {})
            old = rec.get("uniques") or fact([], "migration", keys[0]["at"], keys[0]["reader"], keys=[])
            for k in keys:
                if not any(o["columns"] == k["columns"] and (o.get("where") or "") == k["where"] for o in old["keys"]):
                    old["value"].append(k["columns"])
                    old["keys"].append({x: k[x] for x in ("columns", "where", "at")})
            rec["uniques"] = old
        for name, r in rls(root, _migration_files(root)).items():
            if r["enabled"] or r["forced"] or r["policies"]:
                ctx["tables"].setdefault(name, {})["rls"] = fact(
                    {"enabled": bool(r["enabled"]), "forced": bool(r["forced"]), "policies": [p["name"] for p in r["policies"]]},
                    "migration", r["forced"] or r["enabled"] or (r["policies"][0]["at"] if r["policies"] else None), "rls",
                    policies=r["policies"][:6])

    def locks():
        for rel in files:
            text = _read(root, rel)
            hits = [f"{rel}:{text.count(chr(10), 0, m.start()) + 1}" for m in _LOCK.finditer(text)][:20]
            if hits:
                ctx["locks"][rel] = hits

    def handlers():
        from .errorhandlers import found
        for line in found(root):
            at, _, says = line.partition(": ")
            ctx["handlers"].append(fact(says, "code", at, "errorhandlers"))

    def intent():
        from . import learnings as L
        st = L.reader(root, out_dir)
        for e in (st.entries() if st is not None else []):
            if e.get("status") == "active" and e.get("kind") in ("decision", "caveat", "ruled_out"):
                ctx["intent"].append(fact(str(e.get("title") or "")[:200], "learning", str(e.get("id") or ""), "learnings",
                                          about=e.get("about") or []))

    for name, fn in (("engines", engines), ("files", roles), ("entries", entries), ("loops", loop_facts), ("tables", tables),
                     ("locks", locks), ("handlers", handlers), ("intent", intent)):
        section(name, fn)
    return ctx


_MEMO: dict[str, tuple[str, dict]] = {}


def get(root, out_dir, write: bool = True) -> dict | None:
    """context.json when it was built from the inventory and patterns as they are now, else built again (and written).
    None without an inventory."""
    if not root or not out_dir or not (Path(out_dir) / "inventory.json").exists():
        return None
    out_dir = Path(out_dir)
    st = (out_dir / "inventory.json").stat()
    stamp = f"{st.st_mtime_ns}:{st.st_size}:{_scope_key()}"
    got = _MEMO.get(str(out_dir))
    if got and got[0] == stamp:
        return got[1]
    h = _hash(out_dir)
    doc = _load(out_dir / FILE)
    if not isinstance(doc, dict) or doc.get("inventory_hash") != h or doc.get("version") != VERSION \
            or (doc.get("scope") or "") != _scope_key():
        doc = build(root, out_dir)
        if write:
            (out_dir / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))
    _MEMO[str(out_dir)] = (stamp, doc)
    return doc


def facts_for(ctx: dict | None, files: list[str], tables: list[str], most: int = 12) -> list[str]:
    """The facts about these files and tables, one line each, for the review's brief."""
    if not ctx:
        return []
    out = []
    for f in files:
        r = ((ctx.get("files") or {}).get(f) or {}).get("role")
        if r:
            out.append(f"{f} runs as {r['value']} ({r['at']})")
        for at in ((ctx.get("locks") or {}).get(f) or [])[:3]:
            out.append(f"a lock is taken at {at}")
    for t in tables:
        rec = (ctx.get("tables") or {}).get(str(t).split(".")[-1].lower()) or {}
        if rec.get("uniques"):
            out.append(f"{t} unique keys {rec['uniques']['value'][:4]} ({rec['uniques']['at']})")
            out += [f"{t} unique {k['columns']} where {k['where']} ({k['at']})" for k in (rec["uniques"].get("keys") or []) if k.get("where")][:2]
        if rec.get("rls"):
            out.append(f"{t} row-level security {rec['rls']['value']} ({rec['rls']['at']})")
    for h in (ctx.get("handlers") or [])[:2]:
        out.append(f"error handler: {h['value'][:100]} ({h['at']})")
    return out[:most]
