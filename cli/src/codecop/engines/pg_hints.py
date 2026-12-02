"""Index statements for the shortlisted tables, found by a text search of the repository.

A Postgres table's indexes rarely sit next to its CREATE TABLE: they are spread
over later migrations. Missing one makes the agent propose an index that already
exists, and the benchmark would then "verify" a win that production already has.
This search is cheap and gives the agent a list to start from; it is told to
verify it, because a migration can also drop or replace an index.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .. import formerly
from ..discover.schema import _balanced

SKIP_DIRS = {".git", "node_modules", "target", "vendor", "dist", "build", ".venv", "venv", "__pycache__", ".codecop", formerly.OLD_OUT_DIR, ".next", "bin", "obj", ".codecop-learnings"}
SOURCE = (".sql", ".go", ".rs", ".py", ".java", ".kt", ".ts", ".js", ".rb", ".ex", ".cs", ".php", ".yaml", ".yml", ".tmpl", ".tpl")
TESTISH = re.compile(r"(^|/)(tests?|testdata|fixtures)/|(^|/)test_|_test\.|\.test\.|\.spec\.")
INDEX = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:[\w\"]+\s+)?ON\s+(?:ONLY\s+)?([\w\".]+)\s*(?:USING\s+\w+\s*)?\(",
    re.I)
VIEW = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w\".]+)", re.I)
DROP = re.compile(r"DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?([\w\".]+)", re.I)
TAIL = re.compile(r"\s*(?:INCLUDE\s*\([^)]*\)\s*)?(?:WITH\s*\([^)]*\)\s*)?(?:WHERE\s+[^;`]+?)?(?=;|`|\"\"\"|\"#|$)", re.I | re.S)


def index_statements(root: str, names: set[str], max_bytes: int = 2_000_000, views: set[str] | None = None) -> tuple[dict[str, list[dict]], dict[str, tuple]]:
    """The CREATE INDEX statements on `names` found by text search, structured: ({table: [{sql, file, line, test}]},
    {dropped index name (lower case): (file, line) of its last DROP INDEX outside test code}). Read only.
    `views`, when given, receives the names (lower case, without schema) of the views and materialized views created."""
    wanted = {n.lower() for n in names}
    found: dict[str, list[dict]] = {}
    dropped: dict[str, tuple] = {}
    seen: set[str] = set()
    base = Path(root)
    if not base.is_dir():
        return found, dropped
    for folder, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fname in sorted(files):
            if not fname.endswith(SOURCE):
                continue
            path = Path(folder) / fname
            try:
                if path.stat().st_size > max_bytes:
                    continue
                text = path.read_text(errors="replace")
            except OSError:
                continue
            upper = text.upper()
            if views is not None and "VIEW" in upper and not TESTISH.search(str(path.relative_to(base))):
                views.update(m.group(1).replace('"', "").split(".")[-1].lower() for m in VIEW.finditer(text))
            if "INDEX" not in upper:
                continue
            rel = str(path.relative_to(base))
            for m in INDEX.finditer(text):
                table = m.group(1).replace('"', "").split(".")[-1].lower()
                if table not in wanted:
                    continue
                end = _balanced(text, m.end() - 1)
                if end < 0:
                    continue
                tail = TAIL.match(text, end)
                stmt = re.sub(r"\s+", " ", text[m.start():tail.end() if tail else end]).strip()
                key = re.sub(r"\s+|CONCURRENTLY|IF NOT EXISTS", "", stmt.upper())
                if key in seen or len(stmt) > 600:
                    continue
                seen.add(key)
                found.setdefault(table, []).append({"sql": stmt, "file": rel, "line": text.count("\n", 0, m.start()) + 1,
                                                    "test": bool(TESTISH.search(rel))})
            for m in DROP.finditer(text):
                if not TESTISH.search(rel):
                    at = (rel, text.count("\n", 0, m.start()) + 1)
                    name = m.group(1).replace('"', "").split(".")[-1].lower()
                    dropped[name] = max(dropped.get(name, at), at)
    return found, dropped


def index_hints(root: str, names: set[str], limit: int = 160, max_bytes: int = 2_000_000) -> str:
    wanted = {n.lower() for n in names}
    found: dict[str, list[str]] = {}
    seen: set[str] = set()
    dropped: list[str] = []
    base = Path(root)
    if not base.is_dir():
        return "(repository not readable: search for CREATE INDEX yourself)"
    for folder, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fname in sorted(files):
            if not fname.endswith(SOURCE):
                continue
            path = Path(folder) / fname
            try:
                if path.stat().st_size > max_bytes:
                    continue
                text = path.read_text(errors="replace")
            except OSError:
                continue
            if "INDEX" not in text.upper():
                continue
            rel = str(path.relative_to(base))
            for m in INDEX.finditer(text):
                table = m.group(1).replace('"', "").split(".")[-1].lower()
                if table not in wanted:
                    continue
                end = _balanced(text, m.end() - 1)
                if end < 0:
                    continue
                tail = TAIL.match(text, end)
                stmt = re.sub(r"\s+", " ", text[m.start():tail.end() if tail else end]).strip()
                key = re.sub(r"\s+|CONCURRENTLY|IF NOT EXISTS", "", stmt.upper())
                if key in seen or len(stmt) > 600:
                    continue
                seen.add(key)
                line = text.count("\n", 0, m.start()) + 1
                found.setdefault(table, []).append(f"  {stmt}  [{rel}:{line}{', test code' if TESTISH.search(rel) else ''}]")
            for m in DROP.finditer(text):
                if not TESTISH.search(rel):
                    dropped.append(f"{m.group(1).replace(chr(34), '')} [{rel}:{text.count(chr(10), 0, m.start()) + 1}]")
    if not found:
        return "(no CREATE INDEX statement found for these tables by text search: check migrations and ORM models yourself)"
    lines, count = [], 0
    for table in sorted(found):
        lines.append(f"- {table}")
        for entry in found[table]:
            if count >= limit:
                break
            lines.append(entry)
            count += 1
    if count >= limit:
        lines.append(f"(list cut at {limit} statements)")
    if dropped:
        lines.append("Indexes dropped somewhere in the repository (an index above may be gone): " + "; ".join(sorted(set(dropped))[:40]))
    return "\n".join(lines)
