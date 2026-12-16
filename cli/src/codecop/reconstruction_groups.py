"""Queue unresolved reads by shared builder. A group shares investigation, never SQL or measurement credit."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from . import baseline, rank
from .blockers import OUTSIDE_CODE, has_fragments
from .coverage import is_test
from .discover.base import PLACEHOLDER, is_test_path
from .reconstruction_check import source_path

_READ = re.compile(r"\bselect(?:_from)?(?:\s|\()|\bnewselectbuilder\b|\b\w+_(?:query|select|stmt)\s*\(|"
                   r"\.(?:filter_by|with_only_columns|_query)\s*\(", re.I)
_WRITE = re.compile(r"\b(?:insert(?:\s+or\s+\w+)?\s+into|update\s+\w+\s+set|delete\s+from|create\s+(?:table|trigger|view))\b|"
                    r"\.(?:insert|update|delete|execcontext)\s*\(", re.I)
_DEF = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:def|func|fn|function)\s+")
_CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_GENERIC = {"join", "append", "format", "str", "string", "int", "len", "get", "select", "filter",
            "from", "filter_by", "where", "order_by", "lower", "upper", "query", "and_", "or_", "is_not", "in_"}


def _builder(site: dict, lines: list[str]) -> str:
    """For a sink without SQL, require a read in its argument or the local construction of that argument.
    Ignore other statements in the same function, pool arguments, forwarded SQL and write builders."""
    expr = (site.get("expr") or "").strip()
    if not expr or not site.get("sink") or site.get("known_sink") is False or not lines:
        return ""
    if re.search(r"(?:executescript|executemany|execcontext)$", site["sink"], re.I):
        return ""
    if site.get("language") == "rust":
        expr = expr.removeprefix("&").strip()
    if _READ.search(expr):
        return "" if _WRITE.search(expr) else expr
    # Unwrap casts such as str(query), but never use an arbitrary nearby SELECT as evidence.
    match = re.fullmatch(r"(?:[\w.:]+\(\s*)?([a-zA-Z_]\w*)(?:\.as_str\(\))?\s*\)?", expr)
    if not match:
        return ""
    name = re.escape(match[1])
    bind = re.compile(rf"\b{name}\b(?:\s*,\s*\w+)*\s*:?=(?!=)")
    end = site["line"] - 1
    for i in range(end - 1, max(-1, end - 160), -1):
        if _DEF.match(lines[i]):
            break
        binding = bind.search(lines[i])
        if not binding:
            continue
        # Read just the assignment and its continued builder chain.
        rhs = lines[i][binding.end():]
        for line in lines[i+1:end]:
            if not line.lstrip().startswith(".") and rhs.count("(") <= rhs.count(")") and rhs.strip():
                break
            rhs += "\n" + line
        if _WRITE.search(rhs):
            return ""
        if _READ.search(rhs):
            return rhs
        # A Go builder renders into a local and may be rebound to driver syntax before the call.
        built = re.match(r"\s*(\w+)\.Build\w*\(", rhs)
        if built:
            receiver = re.escape(built[1])
            for line in reversed(lines[max(0, i-150):i]):
                if _DEF.match(line):
                    break
                if re.search(rf"\b{receiver}\.Select\(", line):
                    return rhs
        if not re.search(rf"\b{name}\b", rhs):
            break
    return ""


def _source(root: Path, rel: str) -> list[str]:
    path = source_path(root, rel)
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines() if path else []
    except OSError:
        return []


def groups(inventory: dict, root: Path) -> list[list[dict]]:
    """Original site records ordered for a limited budget. Skip what the deterministic baseline already binds."""
    root = Path(root).resolve()
    source = lru_cache(maxsize=4)(_source)
    rows = []
    counts = Counter()
    for site in inventory.get("call_sites") or []:
        rel, line = site.get("file"), site.get("line")
        if (not site.get("id") or not rel or not isinstance(line, int) or line <= 0 or is_test(site) or is_test_path(rel)
                or rank.site_role(site) in ("migration", "tooling") or site.get("resolution") in OUTSIDE_CODE
                or site.get("statement") not in ("select", "unknown", None) or site.get("writes")):
            continue
        sql = (site.get("sql") or "").strip()
        if sql:
            if (site.get("statement") != "select" or not has_fragments(sql) or _WRITE.search(sql)
                    or baseline.text_of(site, site.get("engine") or "sqlite", baseline.DEFAULTS)[0]):
                continue
            evidence = " ".join(PLACEHOLDER.findall(sql))
        else:
            lines = source(root, rel)
            if line > len(lines):
                continue
            access = site.get("access_method")
            if access and access["operation"] != "read":
                continue
            evidence = site["sink"] + "(" if access else _builder(site, lines)
            if not evidence:
                continue
        # Named helpers can be shared by different classes in the same package. Never merge by
        # driver, generic expression names or the (empty) SQL hash of untranslated calls.
        calls = {(str(Path(rel).parent), name) for name in _CALL.findall(evidence) if name.lower() not in _GENERIC}
        counts.update(calls)
        rows.append((site, calls))

    methods = Counter((s["file"], s.get("symbol")) for s, _ in rows)
    buckets = defaultdict(list)
    for site, calls in rows:
        engine, symbol = site.get("engine") or "", site.get("symbol") or ""
        helper = max(calls, key=lambda key: (counts[key], key), default=None)
        if helper and counts[helper] > 1:
            key = (engine, "helper", helper)
        elif symbol and methods[site["file"], symbol] > 1:
            key = (engine, "method", site["file"], symbol)
        else:
            owner = re.split(r"\.|::", symbol, 1)[0] or site["line"]
            key = (engine, "owner", site["file"], owner)
        buckets[key].append(site)
    for bucket in buckets.values():
        bucket.sort(key=lambda s: (-rank.value_score(s), s["file"], s["line"], s["id"]))
    # A CLI library can consist entirely of scripts. Prefer application reads, but keep those libraries.
    return sorted(buckets.values(), key=lambda b: (rank.site_role(b[0]) == "script", -len(b), -rank.value_score(b[0]),
                                                    b[0]["file"], b[0]["line"], b[0]["id"]))
