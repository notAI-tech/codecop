"""Ask the area reviewer about missing database APIs. Learn source locations, never executable rules."""
from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import file_roles
from .discover.base import is_test_path
from .discover.probes import MAX_FILE_BYTES, SKIP_DIR, TEST
from .runsonce import RUNS_ONCE_PATH
from .statedir import repo_dir

CACHE = "access_review.json"
LANGUAGES = {"python", "typescript", "go", "java", "rust"}
# File selection only. A name match cannot add a query to coverage.
SIGNAL = re.compile(r"\b(?:db|database|connection|conn|session|tx|orm|repo|store|table|repository|[\w]*[dD]b)\s*[.\[]", re.I)
_FETCH = {"fetchone", "fetchall", "fetchmany"}
_DB_API = {"sqlite3", "aiosqlite", "psycopg", "psycopg2", "pymysql", "mysqldb", "mysql.connector", "pyodbc", "oracledb"}
SETUP = re.compile(r"connect|open|database|close|commit|rollback|cursor|create_index|create_table|add_column|"
                   r"add_foreign_key|index_foreign_keys|enable_fts|vacuum|optimize|create_view|migrate|automigrate", re.I)


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:24]


def eligible(path: str) -> bool:
    return not (SKIP_DIR.intersection(Path(path).parts) or is_test_path(path) or TEST.search(path) or RUNS_ONCE_PATH.search(path)
                or Path(path).stem.lower() in {"migrations", "migration", "seeds", "backfills"})


def plan(root: Path, hints: dict, sites: list[dict], evidence: dict, excluded: set[str]) -> dict:
    """Bound by files and group common calls. Reconsider the review when evidence or parser coverage changes."""
    drivers = {eng: [f for f in by.get("import", {}).get("examples", []) if f in hints and f not in excluded]
               for eng, by in evidence.items() if eng in ("sqlite", "postgres", "mysql", "mssql", "oracle", "clickhouse")}
    drivers = {k: v for k, v in drivers.items() if v}
    if not drivers:
        return {}
    imports = {f for files in drivers.values() for f in files}
    known = defaultdict(list)
    for s in sites:
        if s.get("kind") == "call":
            known[s["file"]].append([s["line"], s.get("end_line"), s.get("sink")])
    files = [f for f in hints if f not in excluded and (f in imports or f in known or hints[f][1])]
    files.sort(key=lambda f: (bool(known.get(f)), f not in imports, -hints[f][1], f))
    # Do not buy a review for files where every method is setup or already parsed.
    chosen = [f for f in files if hints[f][2] - {str(x[2]).rsplit(".", 1)[-1] for x in known.get(f, [])}][:24]
    if not chosen:
        return {}
    context = {f: [hints[f][0], known.get(f, [])] for f in sorted(set(chosen) | imports)}
    key = digest([3, context, drivers])
    review = {"key": key, "drivers": drivers, "files": chosen, "hashes": {f: v[0] for f, v in context.items()}}
    try:
        saved = json.loads((repo_dir(root) / CACHE).read_text())
        if saved.get("key") == key and isinstance(saved.get("confirmed"), list):
            review["confirmed"] = saved["confirmed"]
    except (OSError, ValueError, AttributeError):
        pass
    return review


def hint(text: str) -> tuple[str, int, set[str]]:
    methods = {name for name in re.findall(r"\.\s*([a-zA-Z_$]\w*)\s*\(", text) if not SETUP.fullmatch(name)}
    return hashlib.sha256(text.encode()).hexdigest()[:24], sum(1 for _ in SIGNAL.finditer(text)), methods


def pending(inv: dict, fresh=False) -> bool:
    review = inv.get("access_review")
    return bool(review and (fresh or "confirmed" not in review))


def prompt(inv: dict, out_dir: Path | None) -> str:
    review = inv["access_review"]
    files = set(review["files"])
    known = defaultdict(set)
    for s in inv["call_sites"]:
        if s["file"] in files and not s.get("access_method"):
            known[s["file"]].add(s["line"])
    leads = defaultdict(set)
    if out_dir:
        from . import census
        for row in (census.load(out_dir) or {}).get("items", []):
            if row.get("kind") == "db" and not row.get("via") and row.get("file") in files:
                leads[row["file"]].add(row["line"])
    listing = [{"file": f, "parsed_lines": sorted(known[f])[:80], "unverified_census_lines": sorted(leads[f]-known[f])[:40]}
               for f in review["files"]]
    return """
## Independent database API review (database_calls array)
Trace the imported driver through assigned handles and helper arguments. Inspect the files for actual
relational data reads and writes that the parser missed. Check beyond the census samples too. Include
table selectors, aliases and bulk operations. Exclude schema/maintenance/connection methods, metadata,
tests, local collections, caches, HTTP calls and application wrappers whose execution is elsewhere.
For Python DB-API cursors report execute or executemany once. Skip fetchone, fetchmany and fetchall that consume those results.
For chained calls report only the terminal database operation. Only high-confidence calls directly to the library. Never guess from a method name.
Group by file, library, engine, method and operation. Give exact method name and the 1-based lines
containing that method token for each verified invocation. Use an engine from the listed imports.
For driver_file give the listed import file that establishes the handle. Return [] if none.
For sqlite-utils writes of a variable or batch, trace one representative row. Give sample_columns
with each field name, Python type and line of its literal string key in the same file. Include key
columns, omit fields removed before writing, and separate groups with different shapes. Never give
values. Use [] if unknown, for literal rows, and for other libraries and operations.
Driver imports: """ + json.dumps(review["drivers"]) + "\nFiles: " + json.dumps(listing)


def _prepared_receiver(call, receiver) -> bool:
    """For Rust, the SQL belongs to prepare(), not the later call that binds its parameters."""
    from .discover.rust import callee_of

    if receiver is None or receiver.type != "identifier":
        return False
    child = call
    while child.parent and child.parent.type != "function_item":
        if child.parent.type == "block":
            prior = child.prev_named_sibling
            while prior:
                if prior.type == "let_declaration":
                    pattern = prior.child_by_field_name("pattern")
                    if pattern and pattern.text == receiver.text:
                        value = prior.child_by_field_name("value")
                        while value:
                            if value.type == "try_expression":
                                value = value.named_child(0)
                                continue
                            target = callee_of(value) if value.type == "call_expression" else None
                            if target is None:
                                return False
                            if target.name in {"prepare", "prepare_cached"}:
                                return True
                            value = target.receiver
                        return False
                prior = prior.prev_named_sibling
        child = child.parent
    return False


def calls(text: str, language: str, file: str):
    """The method token must be part of a real call, excluding comments, strings and declarations."""
    if language == "python":
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                receiver = node.func.value
                if node.func.attr in _FETCH:
                    # The result may be consumed on a later line with no overlap with the SQL.
                    origin = receiver.func if isinstance(receiver, ast.Call) else receiver
                    if isinstance(origin, ast.Attribute) and origin.attr in {"cursor", "execute", "executemany"}:
                        continue
                if isinstance(receiver, (ast.Dict, ast.DictComp, ast.List, ast.Set, ast.Constant)):
                    continue
                if isinstance(receiver, ast.Name) and receiver.id in {"cache", "requests", "httpx", "os", "json"}:
                    continue
                yield node.func.end_lineno, node.func.attr, node.lineno, node.end_lineno, node.col_offset, node.end_col_offset
        return
    from tree_sitter import Parser
    from .discover import go, java, rust, typescript
    ts = typescript.LANG_TSX if file.endswith(("tsx", "jsx")) else typescript.LANG_TS
    lang = {"typescript": ts, "go": go.LANG, "java": java.LANG, "rust": rust.LANG}[language]
    stack = [Parser(lang).parse(text.encode()).root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type == "method_invocation":
            method = node.child_by_field_name("name")
        elif node.type == "call_expression":
            fn = node.child_by_field_name("function")
            method = fn and (fn.child_by_field_name("property") or fn.child_by_field_name("field"))
        else:
            continue
        if method and not node.has_error:
            if (language == "rust" and method.text.startswith((b"execute", b"query"))
                    and _prepared_receiver(node, fn.child_by_field_name("value"))):
                continue
            yield (method.start_point[0] + 1, method.text.decode(), node.start_point[0] + 1,
                   node.end_point[0] + 1, node.start_point[1], node.end_point[1])


def _column_literals(tree):
    """Names with key or field-list evidence. Exclude incidental messages and string values."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = node.keys
        elif isinstance(node, ast.DictComp) and isinstance(node.key, ast.Name):
            keys = [cmp.comparators[0] for gen in node.generators for cond in gen.ifs for cmp in ast.walk(cond)
                    if isinstance(cmp, ast.Compare) and len(cmp.ops) == 1 and isinstance(cmp.ops[0], (ast.Eq, ast.In))
                    and isinstance(cmp.left, ast.Name) and cmp.left.id == node.key.id]
        elif isinstance(node, ast.Subscript):
            keys = [node.slice]
        elif isinstance(node, ast.keyword) and node.arg in ("pk", "hash_id", "column_order", "columns"):
            keys = [node.value]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "pop", "setdefault"):
            keys = node.args[:1]
        elif isinstance(node, (ast.For, ast.comprehension)):
            keys = [node.iter]
        else:
            continue
        for key in keys:
            for item in key.elts if isinstance(key, (ast.List, ast.Tuple, ast.Set)) else (key,):
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    yield item.lineno, item.value


def _sample(group, literals):
    """Keep only a complete, source-cited sample. Unsupported fields invalidate the whole row."""
    columns = group.get("sample_columns")
    if (group["engine"] != "sqlite" or group["operation"] != "write"
            or group["library"].replace("-", "_") != "sqlite_utils"
            or not isinstance(columns, list) or not 1 <= len(columns) <= 64):
        return ()
    result = {}
    for col in columns:
        if not isinstance(col, dict):
            return ()
        key, typ, line = col.get("name"), col.get("type"), col.get("line")
        if (not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z_]\w{0,79}", key) or key in result
                or type(line) is not int or (line, key) not in literals or typ not in ("str", "int", "float", "bytes", "bool")):
            return ()
        result[key] = (typ, line)
    return tuple((k, *v) for k, v in result.items())


def apply(root: Path, inv: dict, answers: list | None = None) -> int:
    from .discover import LANG_BY_EXT
    from .reconstruction_check import source_path
    from .rank import site_role
    review = inv.get("access_review") or {}
    claims = review.get("confirmed") if answers is None else answers
    if not isinstance(claims, list) or not review:
        return 0
    excluded = file_roles.tests(inv)
    for f in {path for files in review["drivers"].values() for path in files}:
        expected = review["hashes"][f]
        try:
            path = source_path(root, f)
            if not path or f in excluded or hashlib.sha256(path.read_text(errors="replace").encode()).hexdigest()[:24] != expected:
                return 0
        except OSError:
            return 0
    by_file = defaultdict(list)
    for group in claims[:128]:
        if not isinstance(group, dict):
            continue
        f, method = group.get("file"), group.get("method")
        if (not isinstance(group.get("lines"), list) or not isinstance(group.get("engine"), str)
                or not isinstance(group.get("library"), str) or f not in review["files"] or f in excluded
                or not eligible(f) or group.get("operation") not in ("read", "write")
                or not isinstance(method, str) or not re.fullmatch(r"[\w$]{1,80}", method) or SETUP.fullmatch(method)
                or not re.fullmatch(r"[\w./@-]{1,80}", str(group.get("library") or ""))
                or group.get("driver_file") not in review["drivers"].get(group.get("engine"), [])):
            continue
        by_file[f].append(group)
    existing = [s for s in inv["call_sites"] if not s.get("access_method")]
    new = {}
    conflicts = set()
    samples = {}
    fields = ("file", "method", "operation", "engine", "driver_file", "library")
    for f, groups in by_file.items():
        language = LANG_BY_EXT[Path(f).suffix]
        try:
            path = source_path(root, f)
            if not path:
                continue
            text = path.read_text(errors="replace")
            if hashlib.sha256(text.encode()).hexdigest()[:24] != review["hashes"][f]:
                continue
            literals = set()
            if language == "python" and any(g.get("sample_columns") for g in groups):
                literals = set(_column_literals(ast.parse(text)))
            actual = defaultdict(list)
            for ln, name, *span in calls(text, language, f):
                actual[ln, name].append(span)
        except (OSError, SyntaxError, RecursionError, ValueError):
            continue
        spans = [(s["line"], s.get("end_line") or s["line"]) for s in existing if s["file"] == f]
        for group in groups:
            method = group["method"]
            if language == "python" and method in _FETCH and group["library"].lower() in _DB_API:
                continue  # a DB-API cursor can also be bound to an arbitrary local name
            samples[id(group)] = _sample(group, literals)
            for line in (group.get("lines") or [])[:256]:
                if type(line) is not int or len(actual[line, method]) != 1:
                    continue
                start, end, col, last = actual[line, method][0]
                if any(a <= end and start <= b for a, b in spans):
                    continue
                # Chained methods share an expression start. Keep the outermost cited operation.
                key = (f, start, col)
                if key in new:
                    previous = new[key][0]
                    if any(previous[k] != group[k] for k in ("operation", "engine", "library")):
                        conflicts.add(key)
                    if new[key][2:] >= (end, last):
                        continue
                new[key] = (group, line, end, last)
    accepted = []
    confirmed = defaultdict(list)
    for key in sorted(new.keys()-conflicts):
        group, line, end, _ = new[key]
        f = group["file"]
        sample = samples[id(group)]
        confirmed[tuple(group[k] for k in fields), sample].append(line)
        method, op = group["method"], group["operation"]
        sid = digest(["access", f, line, method, op, group["engine"], review["hashes"][f]])[:12]
        site = dict(id=sid, stable_id=sid, file=f, line=line, end_line=end, kind="call",
                    language=LANG_BY_EXT[Path(f).suffix], sink=method, symbol="", expr=method, sql=None,
                    resolution="unresolved", statement="unknown", engine=group["engine"], engine_basis="agent",
                    flags=[], tables=[], writes=[], known_sink=True, is_test=False, in_loop=False,
                    access_method={k: group[k] for k in ("library", "operation", "driver_file")},
                    sql_hash="", parse_ok=False, role_basis="path", origins=[], origin_count=0)
        if sample:
            site["sample_columns"] = {key: typ for key, typ, _ in sample}
        site["role"] = site_role(site)
        accepted.append(site)
    inv["call_sites"][:] = existing + accepted
    review["confirmed"] = []
    for (values, sample), lines in confirmed.items():
        record = {**dict(zip(fields, values)), "lines": lines}
        if sample:
            record["sample_columns"] = [dict(name=k, type=t, line=n) for k, t, n in sample]
        review["confirmed"].append(record)
    if answers is not None:
        if "summary" in inv:
            from .discover import summarize
            counts = summarize(inv["call_sites"], [], 0, 0, [])
            inv["summary"].update({k: v for k, v in counts.items() if k.startswith(("sites", "by_")) or k == "flags"})
        target = repo_dir(root) / CACHE
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", dir=target.parent, delete=False, encoding="utf-8") as tmp:
                json.dump({"key": review["key"], "confirmed": review["confirmed"]}, tmp)
            Path(tmp.name).replace(target)
        except OSError:
            pass
    return len(accepted)
