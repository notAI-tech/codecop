"""Unread libraries: database, regex, HTTP, queue and migration libraries a repository declares or uses that no
discover module reads yet (rules/libraries.toml, `handled = false`), with how many files and call sites use them.

Inventory `summary.unread_libraries`, and gaps.json beside inventory.json. The console turns each one above its
threshold into a ticket and a build request; until support is added, statements through such a library are not judged.
"""

from __future__ import annotations

import fnmatch
import json
import re
import tomllib
from importlib import resources
from pathlib import Path

from .discover.base import is_test_path, read_text

LABEL = {"orm": "ORM", "query_builder": "query builder", "driver": "database driver", "regex": "regex library",
         "http": "HTTP client", "queue": "queue client", "migrations": "migration format"}
LANGS = {"go": (".go",), "npm": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"), "pypi": (".py",), "gem": (".rb",),
         "maven": (".java", ".kt", ".kts"), "cargo": (".rs",), "hex": (".ex", ".exs")}
SQLISH = re.compile(r"""["'`]\s*(?:SELECT\s[^"'`]{0,200}?\sFROM|INSERT\s+INTO|UPDATE\s+\w[\w."]*\s+SET|DELETE\s+FROM|WITH\s+\w+\s+AS)\b""", re.I)
_catalogue: list | None = None


def catalogue() -> list[dict]:
    global _catalogue
    if _catalogue is None:
        doc = tomllib.loads(resources.files("codecop.rules").joinpath("libraries.toml").read_text())
        _catalogue = [{**e, "_import": re.compile(e["import"], re.M) if e.get("import") else None,
                       "_calls": re.compile(e["calls"]) if e.get("calls") else None} for e in doc["lib"]]
    return _catalogue


def declared(root: Path, files: list[str]) -> dict[str, dict[str, str]]:
    """{ecosystem: {lower-case name: manifest file}} from the repository's manifests."""
    out: dict[str, dict[str, str]] = {}

    def add(eco: str, name: str, where: str) -> None:
        if name:
            out.setdefault(eco, {}).setdefault(name.strip().lower(), where)

    for f in files:
        base = f.rsplit("/", 1)[-1]
        if base not in ("go.mod", "package.json", "pyproject.toml", "Pipfile", "Gemfile", "pom.xml", "build.gradle",
                        "build.gradle.kts", "Cargo.toml", "mix.exs") and not (base.startswith("requirements") and base.endswith(".txt")):
            continue
        text = read_text(root / f) or ""
        if base == "go.mod":
            for m in re.finditer(r"^\s*(?:require\s+)?([\w.\-]+\.[a-z]{2,}/[\w.\-/]+)\s+v[\w.\-+]+", text, re.M):
                add("go", m.group(1), f)
        elif base == "package.json":
            try:
                doc = json.loads(text)
            except ValueError:
                continue
            for k in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                for name in (doc.get(k) or {}) if isinstance(doc.get(k), dict) else {}:
                    add("npm", name, f)
        elif base.startswith("requirements") or base in ("pyproject.toml", "Pipfile"):
            for m in re.finditer(r"""^\s*["']?([A-Za-z0-9][A-Za-z0-9_.\-]*)\s*(?:\[[^\]]*\])?\s*(?:[<>=~!;"',]|$)""", text, re.M):
                add("pypi", m.group(1).replace("_", "-"), f)
        elif base == "Gemfile":
            for m in re.finditer(r"""^\s*gem\s+['"]([\w\-]+)['"]""", text, re.M):
                add("gem", m.group(1), f)
        elif base == "pom.xml":
            for m in re.finditer(r"<groupId>\s*([\w.\-]+)\s*</groupId>\s*<artifactId>\s*([\w.\-]+)\s*</artifactId>", text):
                add("maven", f"{m.group(1)}:{m.group(2)}", f)
        elif base.startswith("build.gradle"):
            for m in re.finditer(r"""['"]([\w.\-]+):([\w.\-]+)(?::[^'"]*)?['"]""", text):
                add("maven", f"{m.group(1)}:{m.group(2)}", f)
        elif base == "Cargo.toml":
            try:
                doc = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                continue
            for k in ("dependencies", "dev-dependencies"):
                for name in doc.get(k) or {}:
                    add("cargo", name, f)
        elif base == "mix.exs":
            for m in re.finditer(r"\{\s*:(\w+)\s*,", text):
                add("hex", m.group(1), f)
    return out


def _default_calls(entry: dict) -> re.Pattern:
    last = re.split(r"[/:]", entry["key"])[-1].split("-")[-1]
    return re.compile(rf"\b{re.escape(last)}\.\w+\(")


def find(root: Path, files: list[str], sites: list[dict] | None = None) -> list[dict]:
    """The unread libraries of a repository, most call sites first."""
    root = Path(root)
    have = declared(root, files)
    read_in: dict[str, int] = {}
    for s in sites or []:
        read_in[s.get("file", "")] = read_in.get(s.get("file", ""), 0) + 1
    out = []
    for e in catalogue():
        if e.get("handled"):
            continue
        eco = e["ecosystem"]
        names = [n.lower() for n in e.get("names") or []]
        where = next((have[eco][n] for n in names if n in have.get(eco, {})), "")
        if e.get("glob"):
            used = [f for f in files if fnmatch.fnmatch(f.rsplit("/", 1)[-1], e["glob"])]
        elif where or e["_import"] is not None:
            used = [f for f in files if f.endswith(LANGS.get(eco, ()))]
        else:
            continue
        calls = e["_calls"] or _default_calls(e)
        n_files = sites_n = tests_n = sql = read = 0
        for f in used:
            text = read_text(root / f)
            if not text or (e["_import"] is not None and not e.get("glob") and not e["_import"].search(text)):
                continue
            n_files += 1
            hits = len(calls.findall(text))
            if is_test_path(f):
                tests_n += hits
                continue
            sites_n += hits
            sql += len(SQLISH.findall(text))
            read += read_in.get(f, 0)
        if not n_files and not where:
            continue
        out.append({"key": f"{eco}:{e['key']}", "name": e["key"], "ecosystem": eco, "category": e["category"],
                    "label": f"{eco} {LABEL.get(e['category'], e['category'])}", "declared_in": where, "files": n_files,
                    "sites": sites_n, "sites_in_tests": tests_n, "sql_strings": sql, "sites_read_in_same_files": read})
    out.sort(key=lambda g: (-g["sites"], -g["files"], g["key"]))
    return out


def one_line(gaps: list[dict], limit: int = 3) -> str:
    """'not read yet: gobuffalo/pop (go ORM, 248 sites), …' or ''."""
    shown = [g for g in gaps if g.get("files") or g.get("sites")][:limit]
    if not shown:
        return ""
    parts = []
    for g in shown:
        build = g.get("build") or {}
        tail = f" - {build['said']}" if build.get("said") else ""
        parts.append(f"{g['name']} ({g['label']}, {g['sites']} sites in {g['files']} files){tail}")
    more = len([g for g in gaps if g.get("files") or g.get("sites")]) - len(shown)
    return "not read yet: " + "; ".join(parts) + (f"; {more} more in gaps.json" if more > 0 else "")


def write(out_dir: Path, gaps: list[dict]) -> Path:
    path = Path(out_dir) / "gaps.json"
    path.write_text(json.dumps({"schema_version": 1, "unread_libraries": gaps}, indent=1))
    return path
