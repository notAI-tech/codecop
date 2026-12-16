"""Source-backed connection decisions shared by mapping and SQL discovery.

Ask in the existing areas call. A scan has already chosen engines by the time it pays
for that call, so new decisions there take effect at the next discovery. A map can
apply them immediately. Never relabel an experiment after it has been measured.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .retarget import MULTI_DIALECT, ROW_ENGINES
from .statedir import repo_dir

_FILE = "db_topology.json"
_LIMIT = 24
_POLICY = 3  # Accept explicit defaults and fallbacks, including annotated connection traces.
_SIGNALS = {
    "postgres": r"postgres(?:ql)?|psycopg[23]?|pgx|asyncpg|pg",
    "sqlite": r"sqlite3?|sqlite_utils|libsql|aiosqlite|rusqlite",
    "mysql": r"mysql2?|mariadb|pymysql",
    "mssql": r"mssql|sqlserver",
    "oracle": r"oracle|oracledb",
}
_CONTEXT = re.compile(r"\b(?:client|provider|dialect|driver|engine|adapter|connect|database|open|import|from|require|type)\b|://", re.I)


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _read(root: Path) -> dict:
    try:
        data = json.loads((repo_dir(root) / _FILE).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _source(root: Path, rel: str) -> str:
    from .reconstruction_check import source_path
    path = source_path(root, rel)
    try:
        return path.read_text(errors="replace") if path else ""
    except OSError:
        return ""


def _identity(s: dict) -> tuple:
    sink = s.get("sink") or ""
    receiver = sink.rpartition(".")[0] or sink
    handle = " ".join(filter(None, ((s.get("orm") or {}).get("library"), receiver)))
    return s["file"], handle, s.get("engine") or "", s.get("engine_basis") or ""


def describe(root: Path, sites: list[dict], evidence: dict) -> dict:
    """Prefer ambiguous, high fan-out handles, with a hard bound on the prompt."""
    groups = defaultdict(list)
    for site in sites:
        if (site.get("is_test") or site.get("role") in ("migration", "tooling") or site.get("kind") == "sql_file"
                or site.get("engine") and site["engine"] not in ROW_ENGINES):
            continue
        groups[_identity(site)].append(site)
    if not groups:
        return {}
    ordered = sorted(groups, key=lambda k: (bool(k[2]) and k[3] not in ("project_choice", "inferred", "hint"),
                                            -len(groups[k]), k))[:_LIMIT]
    cache = _read(root)
    paths = {f for kinds in evidence.values() for row in kinds.values() for f in row["examples"]}
    deps = {f: _hash(_source(root, f)) for f in sorted(paths)
            if f.endswith((".json", ".toml", ".mod", ".xml", ".yaml", ".yml", ".ini", ".cfg", ".properties"))}
    result = {}
    for identity in ordered:
        file, handle, engine, basis = identity
        group = groups[identity]
        key = _hash(identity)[:16]
        row = {"file": file, "handle": handle, "engine": engine, "basis": basis, "count": len(group),
               "lines": [s["line"] for s in group[:3]], "roles": sorted({s.get("role") or "unknown" for s in group})}
        row["key"] = _hash([_POLICY, row, evidence, deps, _source(root, file)])
        saved = cache.get(key)
        if isinstance(saved, dict) and saved.get("key") == row["key"]:
            decision = saved.get("decision")
            if decision is None:
                row["reviewed"] = True
            elif isinstance(decision, dict) and _verify(root, decision) == decision:
                row["decision"] = decision
        result[key] = row
    return result


def pending(inv: dict, fresh: bool = False) -> dict:
    return {k: v for k, v in (inv.get("db_topology") or {}).items() if fresh or not (v.get("decision") or v.get("reviewed"))}


def prompt(inv: dict, todo: dict) -> str:
    if not todo:
        return "\nReturn an empty connections array. No connection review is needed.\n"
    groups = {k: {n: v for n, v in row.items() if n not in ("key", "decision")} for k, row in todo.items()}
    return """
## Connections (separate connections array)
Confirm or correct the parsed evidence even when it looks certain. Trace each group from the sampled
calls through its ORM or handle to the actual database initialization. Include background jobs.
Distinguish active stores from installed drivers, client integrations and optional deployments.
If several deployments share the code and the repo sets a default, use that default and cite its
assignment. A service connecting to other databases does not imply its own ORM uses those engines.
You are selecting a representative sandbox target for each group, not identifying a live deployment.
A documented default or fallback qualifies even when an alternative exists. Confidence concerns whether
the source supports that target. For each group copy its ID, choose that engine and cite the exact file:line
naming the driver or dialect at setup. Describe the connection chain and any alternatives in <=20 words.
Use unknown with empty evidence if no single supported target or fallback can be established. Never read environment
files or credentials. Return [] when no groups are listed.
Parsed drivers and deployment hints: """ + json.dumps(inv.get("engine_evidence", {})) + "\nGroups: " + json.dumps(groups)


def _verify(root: Path, answer: dict) -> dict | None:
    engine = answer.get("engine")
    if not isinstance(engine, str) or engine not in _SIGNALS or answer.get("confidence") != "high":
        return None
    # Agents sometimes give a caller, the configured dialect and the actual setup
    # on separate lines of the same trace. Retain only a verified driver citation.
    raw = str(answer.get("evidence", ""))[:2048].strip()
    cites = re.findall(r"(?:^|[\s,;])([^\s,;:]+:[0-9]{1,8})\b", raw)
    for cite in dict.fromkeys([raw, *cites[:8]]):
        checked = _check_line(root, engine, cite)
        if checked:
            return {"engine": engine, "confidence": "high", "evidence": cite,
                    "description": str(answer.get("description", ""))[:180], "digest": checked}
    return None


def _check_line(root: Path, engine: str, cite: str) -> str | None:
    from .discover import LANG_BY_EXT
    file, _, num = cite.rpartition(":")
    if (not num.isdecimal() or len(num) > 8 or Path(file).name in ("package.json", "go.mod", "pyproject.toml")
            or Path(file).suffix not in set(LANG_BY_EXT) | {".prisma", ".yaml", ".yml", ".toml", ".properties", ".json"}):
        return None
    text = _source(root, file)
    lines = text.splitlines()
    if not 0 < int(num) <= len(lines):
        return None
    line = lines[int(num) - 1].strip()
    if (line.startswith(("#", "//", "/*", "*", "--")) or not _CONTEXT.search(line)
            or not re.search(r"\b(?:" + _SIGNALS[engine] + r")\b", line, re.I)):
        return None
    return _hash(text)


def save(root: Path, rows: dict, answers: list) -> None:
    cache = _read(root)
    by_id = defaultdict(list)
    for answer in answers:
        by_id[answer["id"]].append(answer)
    for key, row in rows.items():
        # An inconclusive review should not consume another call on each unchanged scan.
        row.pop("decision", None)
        row["reviewed"] = True
        cache[key] = {"key": row["key"]}
        if len(by_id[key]) == 1 and (decision := _verify(root, by_id[key][0])):
            row["decision"] = decision
            cache[key] = {"key": row["key"], "decision": decision}
    path = repo_dir(root) / _FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            json.dump(cache, tmp)
        Path(tmp.name).replace(path)
    except OSError:
        pass


def apply(sites: list[dict], rows: dict) -> int:
    """Keep direct driver, SQL syntax, explicit deployment and table evidence authoritative."""
    decisions = {(r["file"], r["handle"], r["engine"], r["basis"]): r["decision"] for r in rows.values() if r.get("decision")}
    changed = 0
    if not decisions:
        return changed
    for s in sites:
        d = decisions.get(_identity(s))
        if not d or s.get("is_test") or s.get("kind") == "sql_file" or s.get("role") == "migration":
            continue
        weak = (not s.get("engine") or s.get("engine_basis") in ("project_choice", "inferred") or
                (s.get("engine_basis") == "hint" and (s.get("orm") or {}).get("library") in MULTI_DIALECT))
        if s.get("engine_candidates") and d["engine"] not in s["engine_candidates"]:
            continue
        if s.get("engine_unsure") or (d["engine"] == "postgres" and s.get("binds") == "qmark"):
            continue
        if weak and s.get("engine") != d["engine"]:
            s.update(engine_retargeted_from=s.get("engine") or "", engine=d["engine"], engine_basis="agent",
                     engine_evidence=d["evidence"])
            changed += 1
    return changed
