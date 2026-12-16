"""What a stored hunt or lead proof depends on, by content, so a later scan reuses it only while none of that changed.

A proof depends on the lead's cited files, every file its replica cites, the files the prover and the reviewer opened, the
schema slice it was built from (every schema, migration or model file the inventory names, or that sits beside one, that
mentions one of the replica's tables or none of the inventory's tables), the inventory's own entries for those tables, the
prompt versions and the settings the measurement ran under. The slice is listed again from the current tree each time, so
a new migration on one of the tables changes the hash. A hunt depends on the files it opened and cited, and on the list of
files with database statements or entry points (a new one is code it never read). When unsure, nothing is reused.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

CITE = re.compile(r"(?:--|//|#)\s*cite\s*:\s*([^\n]*)")
AT = re.compile(r"([^\s:,;()'\"]+):\d+")
SKIP = {"node_modules", ".git", "vendor", "dist", "build", ".venv", "venv", "target", "__pycache__"}
LEAD_AT = ("read_at", "write_at", "act_at", "entry_point")


def run_id_of(runner) -> str:
    """The ledger's run id of a run's BudgetRunner (budget.py), '' for a bare runner."""
    rec = getattr(getattr(runner, "run_", None), "record", None)
    return str(rec.get("run_id") or "") if isinstance(rec, dict) else ""


def _rel(root: Path, p: str) -> str:
    """`p` (relative to the root, or absolute inside it) as a path relative to the root; '' when outside it."""
    try:
        rp = Path(root).resolve()
        q = (rp / p).resolve() if not Path(p).is_absolute() else Path(p).resolve()
        return q.relative_to(rp).as_posix() if q != rp else ""
    except (OSError, ValueError):
        return ""


def file_hash(root: Path, rel: str) -> str:
    try:
        return hashlib.sha256((Path(root) / rel).read_bytes()).hexdigest()[:20]
    except OSError:
        return "missing"


def digest(root: Path, files, extra=None) -> str:
    """One hash of the files' contents (a missing file counts as missing) and `extra` (any JSON)."""
    rows = [[f, file_hash(root, f)] for f in sorted(set(files))]
    return hashlib.sha256(json.dumps([rows, extra], sort_keys=True, default=str).encode()).hexdigest()[:20]


def lead_files(ld: dict) -> list[str]:
    """The files a lead cites (its read, write, act, entry point and more locations)."""
    ats = [ld.get(k) for k in LEAD_AT] + list(ld.get("more_at") or [])
    return sorted({str(a).rpartition(":")[0] for a in ats if isinstance(a, str) and ":" in a} - {""})


def read_files(root: Path, reads) -> list[str]:
    """The files an agent opened (its Read calls), relative to the root, for what a pass covered."""
    return sorted({r for r in (_rel(root, str(p)) for p in reads or []) if r})


def cited_files(root: Path, texts) -> list[str]:
    """The files the `cite: path:line` tags of these texts name (inside the root only)."""
    out = set()
    for t in texts:
        for m in CITE.finditer(str(t or "")):
            for a in AT.findall(m.group(1)):
                r = _rel(root, a)
                if r:
                    out.add(r)
    return sorted(out)


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).split(".")[-1].lower())


def _forms(name: str) -> set[str]:
    n = _norm(name)
    out = {n}
    if n.endswith("ies") and len(n) > 4:
        out.add(n[:-3] + "y")
    elif n.endswith("es") and len(n) > 4:
        out |= {n[:-2], n[:-1]}
    elif n.endswith("s") and len(n) > 3:
        out.add(n[:-1])
    return {f for f in out if f}


def schema_files(inventory: dict) -> list[str]:
    """Every file the inventory read schema from: where a table or an index is defined, migration statements, SQL
    functions and views."""
    out = set()

    def add(at) -> None:
        for a in at if isinstance(at, list) else [at]:
            f = str(a or "").rpartition(":")[0] if ":" in str(a or "") else str(a or "")
            if f:
                out.add(f)
    for t in inventory.get("tables") or []:
        add(t.get("defined_at") or [])
        for ix in t.get("indexes") or []:
            if isinstance(ix, dict):
                add(ix.get("defined_at") or [])
    for s in ((inventory.get("kinds") or {}).get("migration") or {}).get("sites") or []:
        add(s.get("file"))
    for k in ("sql_functions", "views"):
        for s in inventory.get(k) or []:
            if isinstance(s, dict):
                add(s.get("file") or s.get("defined_at"))
    return sorted(out)


def _beside(root: Path, known: list[str]) -> list[str]:
    """The known schema files and every file of the same suffix in their folders (two levels down): a migration the
    inventory does not parse is still there."""
    out, root = set(known), Path(root)
    by_dir: dict[str, set[str]] = {}
    for f in known:
        by_dir.setdefault(str(Path(f).parent), set()).add(Path(f).suffix)
    for d, suffixes in by_dir.items():
        base = root / d
        if not base.is_dir() or d in ("", "."):
            continue
        for p in list(base.glob("*")) + list(base.glob("*/*")) + list(base.glob("*/*/*")):
            if p.is_file() and p.suffix in suffixes and not (set(p.relative_to(root).parts) & SKIP):
                out.add(p.relative_to(root).as_posix())
    return sorted(out)


def attributed(inventory: dict) -> dict[str, set[str]]:
    """{file: the tables the inventory says it defines, indexes or migrates}."""
    out: dict[str, set[str]] = {}

    def add(at, name) -> None:
        for a in at if isinstance(at, list) else [at]:
            f = str(a or "").rpartition(":")[0] if ":" in str(a or "") else str(a or "")
            if f and name:
                out.setdefault(f, set()).add(_norm(name))
    for t in inventory.get("tables") or []:
        add(t.get("defined_at") or [], t.get("name"))
        for ix in t.get("indexes") or []:
            if isinstance(ix, dict):
                add(ix.get("defined_at") or [], t.get("name"))
    for s in ((inventory.get("kinds") or {}).get("migration") or {}).get("sites") or []:
        add(s.get("file"), s.get("table"))
    return out


# a mention that only points at a table from another one (a foreign key): REFERENCES users, 'users.id', .references(() => users.id)
FK_REF = re.compile(r"references\W{0,12}[\w.\"`]+|[\"'`][\w]+\.[\w]+[\"'`]", re.I)


def _mentions(text: str, names) -> bool:
    low = FK_REF.sub(" ", text.lower())
    return any(re.search(rf"(?<![a-z0-9_]){re.escape(n.lower())}(?![a-z0-9_])", low) for n in names if n)


def slice_of(root: Path, inventory: dict, tables, *, allow=None) -> tuple[list[str], list[dict]]:
    """(the schema files a replica of these tables depends on, the inventory's entries for them). A schema file counts
    when the inventory says it defines, indexes or migrates one of the tables, when it names one of them other than as a
    foreign key's target, or when the inventory read no table from it and it names one of them or no known table (an
    unread migration may change anything). With no table known, every schema file."""
    want = set().union(*(_forms(t) for t in tables)) if tables else set()
    names = {str(t).replace('"', "").split(".")[-1] for t in tables or []}
    every = set().union(*(_forms(t.get("name") or "") for t in inventory.get("tables") or [])) if inventory.get("tables") else set()
    entries = [t for t in inventory.get("tables") or [] if _forms(t.get("name") or "") & want]
    names |= {str(t.get("name")) for t in entries}
    owners = attributed(inventory)
    files = []
    for f in _beside(root, schema_files(inventory)):
        if allow is not None and not allow(f):
            continue
        if not want:
            files.append(f)
            continue
        try:
            raw = (Path(root) / f).read_text(errors="replace")
        except OSError:
            files.append(f)
            continue
        flat = re.sub(r"[^a-z0-9]", "", raw.lower())
        own = owners.get(f, set())
        if own & want or _mentions(raw, names) or (not own and (any(w in flat for w in want) or not any(w in flat for w in every))):
            files.append(f)
    for t in entries:
        files += [str(a).rpartition(":")[0] for a in t.get("defined_at") or [] if ":" in str(a)]
    return sorted(f for f in set(files) if f and (allow is None or allow(f))), sorted(entries, key=lambda t: str(t.get("name")))


def replica_tables(answer: dict, ld: dict) -> list[str]:
    """The tables (collections) a replica builds or touches, with the lead's own."""
    files = answer.get("files") if isinstance(answer.get("files"), dict) else {}
    text = "\n".join(str(files.get(k) or "") for k in ("schema", "seed", "before", "after", "after_schema"))
    names = set(re.findall(r"create\s+table\s+(?:if\s+not\s+exists\s+)?([\w.\"]+)", text, re.I))
    names |= set(re.findall(r"(?:createCollection|getCollection)\(\s*['\"](\w+)", text))
    names |= set(re.findall(r"\bdb\.(\w+)\.\w+\(", text)) - {"getCollection", "createCollection", "runCommand", "adminCommand"}
    names |= {str(t) for t in ld.get("tables") or []}
    return sorted({n.replace('"', "") for n in names if n})


def proof(root: Path, inventory: dict, ld: dict, rec: dict, extra) -> dict:
    """A proof record's dependencies: {files, tables, reads_known, seen (every file's hash, the slice's too), hash,
    extra}. `extra`: the versions and settings it ran under."""
    ans = rec.get("answer") or {}
    files = set(lead_files(ld)) | set(cited_files(root, (ans.get("files") or {}).values()))
    files |= {r for r in (_rel(root, p) for p in rec.get("reads") or []) if r}
    files |= {str(d.get("at") or "").rpartition(":")[0] for d in (rec.get("review") or {}).get("differences") or []} - {""}
    out = {"files": sorted(files), "tables": replica_tables(ans, ld), "reads_known": bool(rec.get("reads")), "extra": extra}
    out["hash"], out["seen"] = _proof_hash(root, inventory, out, extra)
    return out


def _proof_hash(root: Path, inventory: dict, deps: dict, extra) -> tuple[str, dict]:
    sfiles, entries = slice_of(root, inventory, deps.get("tables") or [])
    every = sorted(set(deps.get("files") or []) | set(sfiles))
    return digest(root, every, [entries, extra]), {f: file_hash(root, f) for f in every}


def unchanged(root: Path, inventory: dict, deps: dict | None, extra=None) -> bool:
    """Whether nothing a stored proof depends on changed (`extra`: the versions and settings now; None: the ones it ran
    under). No dependencies recorded: not known, so False."""
    if not (deps and deps.get("hash") and deps.get("files")):
        return False
    return _proof_hash(root, inventory, deps, deps.get("extra") if extra is None else extra)[0] == deps["hash"]


def changed(root: Path, inventory: dict, deps: dict | None, extra=None) -> list[str]:
    """What changed since a stored proof (files changed, added to its schema slice or gone; "settings"), for the log."""
    if not deps or not deps.get("seen"):
        return ["no dependencies recorded"]
    now = _proof_hash(root, inventory, deps, deps.get("extra") if extra is None else extra)[1]
    out = sorted(f for f in set(now) | set(deps["seen"]) if now.get(f) != deps["seen"].get(f))
    if extra is not None and json.dumps(extra, sort_keys=True, default=str) != json.dumps(deps.get("extra"), sort_keys=True, default=str):
        out.append("settings or prompt versions")
    return out or (["the inventory's entries for its tables"] if not unchanged(root, inventory, deps, extra) else [])


def code_files(inventory: dict) -> list[str]:
    """The files with database statements or entry points (not tests): a new one is code a stored hunt never read."""
    out = {s.get("file") for s in inventory.get("call_sites") or [] if not s.get("is_test")}
    out |= {e.get("file") for e in inventory.get("entry_points") or []}
    return sorted(f for f in out if isinstance(f, str) and f)


def hunt(root: Path, inventory: dict, reads, leads: list[dict], extra) -> dict:
    """A hunt's dependencies: {files (opened or cited), code (the list of files with statements or entry points), hash}."""
    files = {r for r in (_rel(root, p) for p in reads or []) if r}
    for ld in leads:
        files |= set(lead_files(ld))
    out = {"files": sorted(files), "code": hashlib.sha256(json.dumps(code_files(inventory)).encode()).hexdigest()[:20],
           "reads_known": bool(reads)}
    out["hash"] = digest(root, out["files"], [out["code"], extra])
    return out


def hunt_unchanged(root: Path, inventory: dict, deps: dict | None, extra) -> bool:
    """Whether a stored hunt still reads the same code: what it opened was recorded, no file of it changed, and no file
    with statements or entry points was added or removed."""
    if not deps or not deps.get("reads_known") or not deps.get("hash"):
        return False
    code = hashlib.sha256(json.dumps(code_files(inventory)).encode()).hexdigest()[:20]
    return code == deps.get("code") and digest(root, deps.get("files") or [], [code, extra]) == deps["hash"]
