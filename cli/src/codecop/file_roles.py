"""Ambiguous CLI and test support files, reviewed in the existing code-area call.

The agent gets file names, import evidence and traced command names. A test exclusion
needs supporting test evidence and no observed runtime caller. Local rebuilds reuse the decision
only while the source and its import evidence match, including newly added production imports.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from .statedir import repo_dir

_HINT = re.compile(r"(?:^|[._/-])(?:fixtures?|factories|mocks?|fakes?|stubs?|testkit|testsupport|testing|pytest_plugin|specs?)(?:[._/-]|$)", re.I)
_MARK = re.compile(r"(?m)^\s*(?:@pytest\.fixture\b|import pytest\b|from pytest import|class \w+\((?:unittest\.)?TestCase\)|(?:describe|it|test)\s*\()")
_IMPORT = re.compile(r"(?m)^[ \t]*(?:from |import |export [^\n]{0,250} from |[^\n]{0,250}?\b(?:require|import)\()[^\n]{0,500}")
_CACHE = "file_roles.json"


class Evidence:
    def __init__(self, files):
        from .discover.base import is_test_path
        paths = sorted({f for f in files if _HINT.search(f) and not is_test_path(f)})[:40]
        self.rows = {f: {"test_imports": [], "other_imports": []} for f in paths}
        self.names = {}
        for f in paths:
            self.names.setdefault(Path(f).stem, []).append(f)
        self.match = re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, self.names)) + r")(?![\w-])") if paths else None

    def read(self, rel: str, text: str) -> None:
        if not self.match:
            return
        from .discover.base import is_test_path
        if rel in self.rows:
            self.rows[rel].update(digest=hashlib.sha256(text.encode()).hexdigest(), marker=bool(_MARK.search(text)))
        if not any(s in text for s in ("import ", "import(", "require(", "export ")):
            return
        for line in _IMPORT.finditer(text):
            for hit in self.match.finditer(line.group()):
                for f in self.names[hit.group()]:
                    if f != rel:
                        paths = self.rows[f]["test_imports" if is_test_path(rel) else "other_imports"]
                        if len(paths) < 4 and rel not in paths:
                            paths.append(rel)

    def finish(self, root: Path, sites: list[dict], entries: list[dict]) -> dict:
        protected = {s["file"] for s in sites if s.get("role_basis") == "entry_point" and s.get("role") != "test"}
        protected.update(e.get("file") for e in entries if e.get("kind") not in ("test", "script", "cli"))
        from .discover.commands import questions
        result = questions(root, sites)
        answers = _read(root) if self.rows or result else {}
        for path, item in result.items():
            if answers.get(path, {}).get("key") == item["key"]:
                item["decision"] = answers[path]["decision"]
        for f, row in self.rows.items():
            if f in protected or not row.get("digest") or row["other_imports"]:
                continue
            if not row["test_imports"] and not row["marker"]:
                continue
            key = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
            result[f] = {**row, "key": key}
            if answers.get(f, {}).get("key") == key:
                result[f]["decision"] = answers[f]["decision"]
        return result


def _read(root: Path) -> dict:
    try:
        cache = json.loads((repo_dir(root) / _CACHE).read_text())
        return {p: v for p, v in cache.items() if isinstance(v, dict) and isinstance(v.get("decision"), dict)}
    except (ValueError, OSError, AttributeError):
        return {}


def pending(inv: dict, fresh: bool = False) -> dict:
    return {p: v for p, v in (inv.get("file_roles") or {}).items() if fresh or not v.get("decision")}


def save(root: Path, rows: dict, answers: dict) -> None:
    cache = _read(root)
    for p, v in rows.items():
        if p in answers:
            decision = {k: answers[p].get(k) for k in ("role", "confidence", "description")}
            v["decision"] = decision
            cache[p] = {"key": v["key"], "decision": decision}
    path = repo_dir(root) / _CACHE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            tmp.write(json.dumps(cache, ensure_ascii=False))
        Path(tmp.name).replace(path)
    except OSError:
        pass


def tests(inv: dict) -> set[str]:
    return {p for p, v in (inv.get("file_roles") or {}).items()
            if not v.get("commands") and (v.get("decision") or {}).get("role") == "test" and v["decision"].get("confidence") == "high"}


def apply(inv: dict) -> int:
    excluded = tests(inv)
    promoted = {p for p, v in (inv.get("file_roles") or {}).items() if v.get("commands")
                and (v.get("decision") or {}).get("role") == "app" and v["decision"].get("confidence") == "high"}
    count = 0
    for site in inv.get("call_sites") or []:
        if site["file"] in excluded:
            count += int(not site.get("is_test"))
            site.update(is_test=True, role="test", role_basis="agent")
        elif (site["file"] in promoted and site.get("role") == "script" and site.get("role_basis") == "entry_point"
              and any(o.get("kind") == "cli" for o in site.get("origins") or [])):
            # Preserve the traced entry point so a later area-wide decision
            # cannot override this more specific verdict on a warm scan.
            site.update(role="app", command_reviewed=True)
            count += 1
    return count
