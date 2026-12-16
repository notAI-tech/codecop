"""Read a small sample for onboarding. Never execute code or search outside selected checkouts.

This pass suggests questions. A missing definition here is evidence to ask, never proof of a missing table.
"""
from __future__ import annotations

import json
import re
import tomllib
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from .discover import DOLLAR_TAG, LANG_BY_EXT, list_files, schema
from .discover.base import is_test_path, trim
from .proofs import scope
from .sqlinfo import fallback_tables

_MAX_BYTES = 8 * 1024 * 1024
_MAX_FILE = 256 * 1024
_MAX_FILES = 1200
_QUERY = re.compile(r"""(?P<quote>"{3}|'{3}|["'`])\s*(?P<sql>(?:SELECT|WITH|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+.{1,4096}?)(?P=quote)""", re.I | re.S)
_IDENT = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_MODEL = re.compile(r"""\b(?:__tablename__|db_table)\s*=\s*['"]([\w.]+)['"]""")


def _read(root: Path, rel: str) -> str:
    path = root / rel
    try:
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            return ""
        if path.stat().st_size > _MAX_FILE:
            return ""
        return path.read_text("utf-8", errors="replace")
    except (OSError, RuntimeError):
        return ""


def _description(root: Path) -> str:
    for path in ("pyproject.toml", "package.json", "Cargo.toml"):
        raw = _read(root, path)
        if not raw:
            continue
        try:
            data = json.loads(raw) if path.endswith(".json") else tomllib.loads(raw)
            if path.endswith(".toml"):
                data = data.get("project" if path.startswith("py") else "package")
            description = data.get("description")
            if isinstance(description, str) and description.strip():
                return trim("".join(c if c.isprintable() else " " for c in description), 120)
        except (ValueError, AttributeError, RecursionError):
            continue
    return ""


def _name(raw: str) -> str:
    if raw.lower().startswith(("information_schema.", "pg_catalog.", "system.")):
        return ""
    name = raw.lower().split(".")[-1]
    if _IDENT.fullmatch(name) and not name.startswith(("sqlite_", "pg_")):
        return name
    return ""


def source_files(root: Path) -> list[str]:
    return [f for f in list_files(root) if not is_test_path(f) and
            (Path(f).suffix in LANG_BY_EXT or f.endswith(".sql"))]


def _sample(root: Path, definitions_only: bool = False) -> dict:
    files = source_files(root)
    # Read migrations before queries so a truncated sample misses fewer local definitions.
    files.sort(key=lambda f: (not f.endswith(".sql"), "migrat" not in f, f))
    languages = Counter(LANG_BY_EXT.get(Path(f).suffix, "sql") for f in files)
    tables, sites, read = {}, [], 0
    remaining = _MAX_BYTES
    partial = len(files) > _MAX_FILES
    for rel in files[:_MAX_FILES]:
        text = _read(root, rel)
        if not text:
            partial = True
            continue
        remaining -= len(text.encode("utf-8"))
        if remaining < 0:
            partial = True
            break
        ext = Path(rel).suffix
        read += 1
        if "create" in text.lower():
            for table in schema.find_tables(rel, text):
                if name := _name(table.name):
                    tables[name] = {"name": name, "columns": table.columns}
            for view in schema.find_views(rel, text):
                if name := _name(view["name"]):
                    tables.setdefault(name, {"name": name})
        if ext == ".py":
            for model in _MODEL.findall(text):
                if name := _name(model):
                    tables.setdefault(name, {"name": name})
        if definitions_only:
            continue
        if ext == ".sql":
            # PostgreSQL seeds can hold long prose or scripts in $tag$...$tag$.
            # Hide those bodies before splitting on semicolons or looking for SQL identifiers.
            if "$" in text:
                text = re.sub("(" + DOLLAR_TAG.pattern + r").*?\1", "''", text, flags=re.S)
            statements = re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.S).split(";")
        else:
            statements = (m["sql"] for m in _QUERY.finditer(text))
        for sql in statements:
            if len(sql) > 4096 or not re.match(r"\s*(?:select|with|insert\s+into|update|delete\s+from)\b", sql, re.I):
                continue
            # FOR UPDATE OF and FOR UPDATE SKIP LOCKED do not reference tables named of or skip.
            sql = re.split(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b", sql, maxsplit=1, flags=re.I)[0]
            names = [n for raw in fallback_tables(sql)[0] if (n := _name(raw))]
            if names:
                sites.append({"sql": sql, "tables": names})
    return {"tables": tables, "sites": sites, "languages": languages, "partial": partial, "read": read}


def _dependencies(root: Path, siblings: Sequence[Path]):
    """Explicit path dependencies are suggestions. Do not open those checkouts here."""
    selected = {p.resolve() for p in siblings}
    for filename in ("package.json", "pyproject.toml", "Cargo.toml"):
        raw = _read(root, filename)
        if not raw:
            continue
        try:
            manifest = json.loads(raw) if filename.endswith(".json") else tomllib.loads(raw)
            deps = manifest.get("dependencies", {})
            if filename == "pyproject.toml":
                deps = manifest.get("tool", {}).get("uv", {}).get("sources", {})
            for spec in deps.values():
                path = spec.get("path") if isinstance(spec, dict) else spec
                if not isinstance(path, str):
                    continue
                match = re.fullmatch(r"(?:file:|link:)?(\.\./[A-Za-z0-9_][A-Za-z0-9_.-]{0,79})/?", path)
                if match and root.parent / Path(match[1]).name not in selected:
                    yield filename, match[1]
        except (ValueError, AttributeError, RecursionError):
            continue


def discover(root: Path, siblings: Sequence[Path] = ()) -> dict:
    root = root.resolve()
    sample = _sample(root)
    tables, sites, languages = sample["tables"], sample["sites"], sample["languages"]
    refs = Counter(t for s in sites for t in s["tables"])
    missing = set(refs) - set(tables)
    partial = sample["partial"]
    for path in siblings:
        if not missing:
            break
        other = _sample(path.resolve(), definitions_only=True)
        missing.difference_update(other["tables"])
        partial |= other["partial"]
    gaps = [t for t, _ in refs.most_common() if t in missing]
    questions = []
    if gaps:
        examples = ", ".join(gaps[:3])
        questions.append({"key": "schema_source", "text": f"I found queries for {examples} but no definitions in this pass. "
                          "Which checkout defines them? Enter a path or 'external'.", "guess": ""})
    if not gaps:
        related = next(_dependencies(root, siblings), None)
        if related:
            filename, relative = related
            questions.append({"key": "related_repo", "text": f"{filename} uses {relative}. Include this checkout? Enter its path or ? to skip.",
                              "guess": relative})
    questions.append({"key": "product", "text": "What does this product do in one sentence?", "guess": _description(root)})
    facts = scope.mine(list(tables.values()), sites)
    columns = Counter(f["column"] for f in facts.values() if f.get("column"))
    scoped = []
    if columns and columns.most_common(1)[0][1] >= 2:
        column = columns.most_common(1)[0][0]
        scoped = sorted(t for t, f in facts.items() if f.get("column") == column)[:3]
        questions.append({"key": "scope", "text": f"Which column limits rows to a tenant on {', '.join(scoped)}?",
                          "guess": column})
    # Repeated seed INSERTs in migrations are poor evidence of production traffic.
    reads = Counter(t for s in sites if s["sql"].lstrip().lower().startswith(("select", "with")) for t in s["tables"])
    for name, _ in (reads or refs).most_common():
        if name in tables and tables[name].get("columns"):
            questions.append({"key": f"rows:{name}", "text": f"How many rows do you expect in {name}?", "guess": ""})
            break
    counts = {"files": sample["read"], "source_files": sum(languages.values()), "tables": len(tables), "statements": len(sites)}

    def number(n, noun):
        return f"{n} {noun}" + ("" if n == 1 else "s")

    coverage = (f"{counts['files']:,}/{counts['source_files']:,} files sampled" if partial else
                number(counts["files"], "file") + " read")
    summary = " · ".join([*(lang for lang, _ in languages.most_common(3)), coverage,
                          number(len(tables), "definition"), number(len(sites), "SQL statement")])
    return {"summary": summary, "questions": questions, "counts": counts, "languages": dict(languages),
            "missing_tables": gaps[:20], "scope_tables": scoped, "partial": partial}
