"""Multi-repository projects: the tables (and routes) of the other repositories of this repository's project.

A project holds any number of equal repositories. A scan reads its siblings' latest tables live: from sibling checkouts
named in codecop.toml (`[project] repos = ["../web"]`) or `codecop scan --sibling PATH`, and from the server when one is
configured. Discovery only: no code of a sibling checkout runs. Sibling tables are never written into this repository's
inventory on disk nor uploaded with it.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

QUESTION_MAX_TABLES = 20


def settings_of(config: dict | None) -> dict:
    p = (config or {}).get("project") or {}
    repos = p.get("repos") or []
    return {"name": str(p["name"]) if p.get("name") else None,
            "repos": [str(r) for r in repos if isinstance(r, str)] if isinstance(repos, list) else [],
            "server": bool(p.get("server", True)),
            "question_max_tables": int(p.get("question_max_tables") or QUESTION_MAX_TABLES)}


def project_name(root: Path, config: dict | None = None) -> str:
    """--project (CODECOP_PROJECT) > local membership > [project] name > the directory name."""
    from . import localprojects
    return ((os.environ.get("CODECOP_PROJECT") or "").strip() or localprojects.name(Path(root))
            or settings_of(config)["name"] or Path(root).name)


def _own_names(inventory: dict) -> set[str]:
    return {str(t.get("name") or "").lower() for t in (inventory or {}).get("tables") or []
            if not t.get("is_test") and not t.get("from_repo")}


@dataclass
class Siblings:
    tables: list[dict] = field(default_factory=list)
    repos: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def into(self, inventory: dict) -> dict:
        """A copy of the inventory with sibling tables appended, only for names this repository does not define."""
        if not self.tables or not isinstance(inventory, dict):
            return inventory
        own = _own_names(inventory)
        extra, seen = [], set()
        for t in self.tables:
            n = str(t.get("name") or "").lower()
            if n and n not in own and n not in seen:
                seen.add(n)
                extra.append(t)
        return {**inventory, "tables": list(inventory.get("tables") or []) + extra} if extra else inventory


def _head(path: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


_SEEN: dict[tuple, list[dict]] = {}


def _from_path(path: Path, out_dir: Path | None = None) -> tuple[list[dict], str]:
    """A sibling checkout's tables: its saved inventory when it is of the current commit, else discovery in memory, done
    once per process (a scan reads siblings at every stage and engine) and kept in this run's out dir by commit."""
    head = _head(path)
    if (str(path), head) in _SEEN:
        return _SEEN[(str(path), head)], head
    from . import statedir
    saved = statedir.out_dir(path, migrate=False) / "inventory.json"
    if not saved.exists():
        saved = statedir.legacy(path) / "inventory.json"     # an earlier version's in-repository out dir: read only
    try:
        inv = json.loads(saved.read_text()) if saved.exists() else None
    except (OSError, ValueError):
        inv = None
    kept = Path(out_dir) / "siblings" / f"{path.name}.json" if out_dir is not None and head else None
    if (inv is None or not head or (inv.get("repo") or {}).get("commit") != head) and kept is not None and kept.exists():
        try:
            doc = json.loads(kept.read_text())
            inv = {"tables": doc["tables"]} if doc.get("commit") == head and doc.get("path") == str(path) else None
        except (OSError, ValueError, KeyError):
            inv = None
        if inv is not None:
            _SEEN[(str(path), head)] = inv["tables"]
            return inv["tables"], head
    if inv is None or not head or (inv.get("repo") or {}).get("commit") != head:
        from .discover import discover
        inv = discover(path)
        if kept is not None:
            try:
                kept.parent.mkdir(parents=True, exist_ok=True)
                kept.write_text(json.dumps({"path": str(path), "commit": head,
                                            "tables": [t for t in inv.get("tables") or [] if not t.get("is_test")]}))
            except OSError:
                pass
    _SEEN[(str(path), head)] = [t for t in inv.get("tables") or [] if not t.get("is_test")]
    return _SEEN[(str(path), head)], head


def paths_of(root: Path, config: dict | None) -> list[Path]:
    if os.environ.get("CODECOP_HOSTED") == "1":
        return []        # a checkout's codecop.toml never points a hosted scan at paths
    from . import localprojects
    out = localprojects.members(Path(root))[1:] if localprojects.name(Path(root)) else [
        (Path(root) / p).resolve() for p in settings_of(config)["repos"]]
    out += [Path(p).resolve() for p in (os.environ.get("CODECOP_SIBLINGS") or "").split(os.pathsep) if p.strip()]
    return [p for p in dict.fromkeys(out) if p.is_dir() and p != Path(root).resolve()]


def load(root: Path, out_dir: Path | None, config: dict | None, extra_paths=()) -> Siblings:
    """Sibling tables from paths first, then the server; merged by table name, first wins. Never fails a scan."""
    sib = Siblings()
    seen: set[str] = set()

    def add(tables: list[dict], repo: str) -> int:
        n = 0
        for t in tables:
            name = str(t.get("name") or "").lower()
            if name and name not in seen:
                seen.add(name)
                sib.tables.append({**t, "from_repo": repo})
                n += 1
        return n

    for p in list(paths_of(root, config)) + [Path(x).resolve() for x in extra_paths]:
        try:
            tables, commit = _from_path(p, out_dir)
        except Exception as e:  # noqa: BLE001 - a sibling is a help, never a failed scan
            sib.notes.append(f"sibling {p.name}: {e}"[:200])
            continue
        sib.repos.append({"name": p.name, "source": "path", "commit": commit, "tables": add(tables, p.name)})
    from .onboarding import state
    setup = state(Path(root))
    if settings_of(config)["server"] and (not setup or setup.get("team")):
        try:
            from . import client as api
            url = api.server_url(None)
            token = os.environ.get("CODECOP_TOKEN") or api.load_token(url)
            if token and (os.environ.get("CODECOP_SERVER") or api.load_settings().get("server")):
                doc = api.Client(url, token).project_schema(project_name(root, config), exclude_repo=Path(root).name,
                                                            org=api.org_setting(api.load_settings()))
                by_repo: dict[str, list[dict]] = {}
                for t in doc.get("tables") or []:
                    d = t.get("definition") if isinstance(t.get("definition"), dict) else {}
                    by_repo.setdefault(str(t.get("repo") or ""), []).append({**d, "name": t.get("name"), "engine": t.get("engine")})
                for r in doc.get("repos") or []:
                    sib.repos.append({"name": r.get("name"), "source": "server", "commit": r.get("commit") or "",
                                      "tables": add(by_repo.get(str(r.get("name") or ""), []), str(r.get("name") or ""))})
        except Exception as e:  # noqa: BLE001
            sib.notes.append(f"project schema from the server: {e}"[:200])
    return sib


def gap_question(doc: dict | None, out_dir: Path, sib: Siblings, config: dict | None = None) -> dict | None:
    """Statements whose tables no repository of the project defines: one open question `schema_source`."""
    from . import expected
    # tables with no definition: the ones nothing could plan, and the ones only inferred from their statements
    rows = [{**e, "tables": e["inferred_tables"]} if e.get("inferred_tables") else e
            for e in (doc or {}).get("statements") or [] if e.get("reason") == "table_not_pulled" or e.get("inferred_tables")]
    p = Path(out_dir) / expected.QUESTIONS_FILE
    try:
        qdoc = json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        qdoc = {}
    by_kind = dict(qdoc.get("by_kind") or {})
    q = None
    if rows:
        counts: dict[str, int] = {}
        for e in rows:
            for t in e.get("tables") or []:
                counts[t] = counts.get(t, 0) + 1
        names = sorted(counts, key=lambda t: (-counts[t], t))[:settings_of(config)["question_max_tables"]]
        read = [r["name"] for r in sib.repos] or ["this repository"]
        q = {"id": expected.question_id("schema_source", ""), "key": "schema_source", "about": "", "default": None,
             "findings": sorted({str(e.get("id") or e.get("sql_hash") or "") for e in rows} - {""}),
             "tables": names, "table_statements": [counts[t] for t in names],
             "inferred": sorted({t for e in rows for t in e.get("inferred_tables") or []} & set(names)), "why_code": f"no definition in {', '.join(read)}"}
        by_kind["schema"] = [q]
    else:
        by_kind.pop("schema", None)
    items: dict[str, dict] = {}
    for k in sorted(by_kind):
        for x in by_kind[k]:
            items.setdefault(x.get("id") or f"{x.get('key')}|{x.get('about')}", dict(x))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"schema_version": 1, "by_kind": by_kind, "questions": list(items.values())}, indent=1))
    except OSError:
        pass
    return q
