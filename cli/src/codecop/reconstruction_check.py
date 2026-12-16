"""Source checks for a representative read. Execution and equivalence remain sandbox questions."""
from __future__ import annotations

import re
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from . import engines, proofdeps, sqlinfo
from .agent_tools import MAX_FILE_BYTES, SKIP_DIRS
from .discover.base import is_test_path

_BIND = re.compile(r"\{(\w+):([^{}]+)\}")


def source_path(root: Path, rel: str, *, allow_tests: bool = False) -> Path | None:
    """Tests may be supporting dependencies, never primary source evidence."""
    try:
        root = root.resolve()
        if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
            return None
        path = (root / rel).resolve()
        if not path.is_relative_to(root):
            return None
        for name in (rel, path.relative_to(root).as_posix()):
            parts = Path(name.lower()).parts
            if set(parts) & SKIP_DIRS or (not allow_tests and is_test_path(name)) or any(
                p.startswith(".env") or p.endswith((".env", ".key", ".pem")) for p in parts
            ):
                return None
        if path.is_file() and path.stat().st_size <= MAX_FILE_BYTES:
            return path
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _source(root: Path, site: dict, evidence: list[str], *, test_files: frozenset[str] = frozenset()) -> str:
    """Read bounded context around exact, repository-local citations, including the actual site."""
    if not isinstance(evidence, list) or len(evidence) > 64 or f"{site['file']}:{site['line']}" not in evidence:
        return ""
    if site.get("is_test") or site.get("role") == "test" or site["file"] in test_files or not source_path(root, site["file"]):
        return ""
    loaded, excerpts = {}, []
    for cite in evidence:
        if not isinstance(cite, str):
            return ""
        rel, _, number = cite.rpartition(":")
        if not number.isdecimal() or len(number) > 9:
            return ""
        path = source_path(root, rel, allow_tests=True)
        if path is None:
            return ""
        if path not in loaded:
            loaded[path] = path.read_text(encoding="utf-8", errors="replace").splitlines()
        lines, i = loaded[path], int(number) - 1
        if i < 0 or i >= len(lines) or not lines[i].strip():
            return ""
        # Check every location, but only application code can establish a table or predicate.
        resolved = path.relative_to(root.resolve()).as_posix()
        if rel in test_files or resolved in test_files or is_test_path(rel) or is_test_path(resolved):
            continue
        excerpts.extend(line[:2048] for line in lines[max(0, i - 2):i + 3]
                        if not line.lstrip().startswith(("#", "//", "--", "/*")))
    return "\n".join(excerpts)


def _filters(tree) -> set[str]:
    return {c.name.lower() for clause in tree.find_all(exp.Where, exp.Having) for c in clause.find_all(exp.Column)
            if c.name and not sqlinfo.PARAM_NAME.match(c.name) and not c.name.startswith("$")}


def _names(source: str) -> set[str]:
    # Match ORM names and builders (OrderLineModel, orderLinesTable) to physical names (order_lines).
    names = set()
    for word in re.findall(r"\w+", source):
        names.update(proofdeps._forms(word))
        names.update(proofdeps._forms(re.sub(r"(Model|Table)$", "", word)))
    return names


def _validate(site, candidate, definitions, engine, source):
    sql = candidate.get("baseline_sql") or ""
    if not sql or len(sql) > 65536 or "«" in sql or "»" in sql:
        return "missing or incomplete SQL"
    params = candidate.get("params") or []
    if isinstance(params, list):
        values = {p["name"]: p["value"] for p in params}
        if len(values) != len(params):
            return "duplicate parameter"
    else:
        values = params
    for name, typ in _BIND.findall(sql):
        if not typ.strip() or not isinstance(values, dict) or name not in values:
            return "missing parameter"
    # Parse the whole answer, including any trailing statement. The discovery parser tolerates
    # incomplete templates and multiple statements, which are inappropriate for a reconstruction.
    text = _BIND.sub("0", sql)
    if re.search(r"[{}]", sqlinfo.code_only(text)):
        return "untyped parameter"
    trees = sqlglot.parse(sqlinfo.parsable_for(text, engine), read=engine)
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        return "expected one SELECT"
    tree = trees[0]
    if not tree.find(exp.Select) or tree.find(exp.DDL, exp.DML, exp.Into, exp.Lock, exp.Command):
        return "expected read-only SELECT"
    if tree.find(exp.Placeholder, exp.Parameter) or any(c.name.startswith("$") for c in tree.find_all(exp.Column)):
        return "untyped parameter"
    canonical = engines.get(engine).canonical_table

    def key(name):
        return canonical(name).lower()

    tables = {key(".".join(part.name for part in ref.parts)) for scope in traverse_scope(tree)
              for _, ref in scope.selected_sources.values()
              if isinstance(ref, exp.Table) and isinstance(ref.this, exp.Identifier)}
    declared = {key(t) for t in candidate.get("tables") or []}
    known = {key(d["name"]) for d in definitions if d.get("name")}
    if not tables or not tables <= declared or not declared <= known or (not candidate.get("variants") and tables != declared):
        return "unknown or undeclared table"
    fixed = {key(t) for t in site.get("tables") or [] if t and not any(x in t for x in ("«", "»", "?", "…"))}
    if not fixed <= tables:
        return "missing site table"
    names = _names(source)
    if any(not proofdeps._forms(t) & names for t in tables - fixed):
        return "table absent from cited source"
    template = site.get("sql") or ""
    static, _ = sqlinfo._parse_tree(template, engine)
    if static is not None:
        if static.find(exp.Where) and not tree.find(exp.Where) and not re.search(r"«(?:if\(|optional:|where or 1)", template, re.I):
            return "missing WHERE"
        if static.find(exp.Count) and not tree.find(exp.Count):
            return "missing COUNT"
    required = _filters(static) if static is not None else set()
    filters = _filters(tree)
    if not required <= filters:
        return "missing site predicate"
    if filters and not required and not any(proofdeps._forms(f) & names for f in filters):
        return "filter absent from cited source"
    return ""


def check(root: Path, site: dict, candidate: dict, definitions: list[dict], engine: str, evidence: list[str], *, test_files: frozenset[str] = frozenset()) -> str:
    """Return an empty string on success, otherwise a reason to leave this site unresolved."""
    try:
        source = _source(root, site, evidence, test_files=test_files)
        if not source:
            return "invalid source citation"
        return _validate(site, candidate, definitions, engine, source)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, IndexError, AttributeError, sqlglot.errors.SqlglotError):
        return "invalid reconstruction"
