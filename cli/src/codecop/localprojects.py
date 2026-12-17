"""Local project membership. Sharing preferences and history belong to individual checkouts."""
from __future__ import annotations

import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path

from . import statedir


@contextmanager
def database():
    base = statedir.base()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(base / "codecop.db", timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE IF NOT EXISTS setup (root TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS local_project (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS local_member (repo TEXT PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES local_project(id))")
        db.execute("CREATE INDEX IF NOT EXISTS by_project ON local_member(project_id)")
        yield db


class MergeRequired(ValueError):
    """A link would combine independently established projects."""


def identity(root: Path) -> Path:
    """Use the main checkout for linked Git worktrees. Never conflate clones by name or remote."""
    root = root.resolve()
    if (root / ".git").is_file():
        try:
            common = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                stderr=subprocess.DEVNULL, text=True, timeout=3)
            path = Path(common.strip()).resolve()
            if path.name == ".git" and path.is_dir():
                return path.parent
        except (OSError, subprocess.SubprocessError):
            pass
    return root


def lookup(db, repo):
    return db.execute("SELECT p.id, p.name FROM local_member m JOIN local_project p ON p.id=m.project_id "
                      "WHERE m.repo=?", (str(repo),)).fetchone()


def _paths(db, project_id):
    return [Path(row[0]) for row in db.execute(
        "SELECT repo FROM local_member WHERE project_id=? ORDER BY repo", (project_id,))]


def name(root):
    if os.getenv("CODECOP_HOSTED") or not (statedir.base() / "codecop.db").exists():
        return None
    with database() as db:
        project = lookup(db, identity(root))
    return project[1] if project else None


def members(root):
    root = root.resolve()
    if os.getenv("CODECOP_HOSTED") or not (statedir.base() / "codecop.db").exists():
        return [root]
    repo = identity(root)
    with database() as db:
        project = lookup(db, repo)
        paths = _paths(db, project[0]) if project else []
    return [root, *(p for p in paths if p != repo and p.is_dir())]


def ensure(root, project):
    """First use creates one local project without renaming or linking any checkout."""
    repo = identity(root)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if not lookup(db, repo):
            key = db.execute("INSERT INTO local_project(name) VALUES (?)", (project,)).lastrowid
            db.execute("INSERT INTO local_member(repo,project_id) VALUES (?,?)", (str(repo), key))


def group(roots, project, *, merge=False):
    """Link whole projects in one transaction. Repeating setup never drops unlisted members."""
    roots = list(roots)
    if not roots or not project.strip() or not all(p.is_dir() for p in roots):
        raise ValueError("Choose a project name and existing checkout directories.")
    repos = {}
    for path in roots:
        repos.setdefault(identity(path), path.resolve())
    anchor = next(iter(repos))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = lookup(db, anchor)
        groups, existing = {}, {}
        slots = ",".join("?" for _ in repos)
        rows = db.execute(f"""
            SELECT p.id, p.name, m.repo FROM local_project p JOIN local_member m ON p.id=m.project_id
            WHERE p.id IN (SELECT project_id FROM local_member WHERE repo IN ({slots}))
            ORDER BY p.id, m.repo""", tuple(map(str, repos)))
        for key, name, path in rows:
            groups[key] = name
            existing.setdefault(key, []).append(Path(path))
        others = [key for key in groups if not current or key != current[0]]
        if others and not merge:
            details = ", ".join(f"{groups[key]} ({', '.join(p.name for p in existing[key])})" for key in others)
            destination = existing[current[0]] if current else [anchor]
            members_here = ", ".join(p.name for p in destination)
            raise MergeRequired(f"Combine {details} with {project} ({members_here})? "
                                "This joins all local members and leaves Teams sharing unchanged.")
        for paths in existing.values():
            for p in paths:
                repos.setdefault(p, p)
        if len({p.name for p in repos}) != len(repos) or len({p.name for p in repos.values()}) != len(repos):
            raise ValueError("Architecture maps need distinct checkout folder names.")
        if current:
            key = current[0]
            db.execute("UPDATE local_project SET name=? WHERE id=?", (project, key))
        else:
            key = db.execute("INSERT INTO local_project(name) VALUES (?)", (project,)).lastrowid
        db.executemany("INSERT INTO local_member(repo,project_id) VALUES (?,?) "
                       "ON CONFLICT(repo) DO UPDATE SET project_id=excluded.project_id",
                       ((str(repo), key) for repo in repos))
        db.executemany("DELETE FROM local_project WHERE id=?", [(other,) for other in others])
    peers = [p for repo, p in repos.items() if repo != anchor and p.is_dir()]
    return [roots[0].resolve(), *sorted(peers)]


def detach(root, target):
    anchor, repo = identity(root), identity(target)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = lookup(db, anchor)
        if anchor == repo or not current or lookup(db, repo) != current:
            raise ValueError("Choose another repository in this project.")
        key = db.execute("INSERT INTO local_project(name) VALUES (?)", (repo.name,)).lastrowid
        db.execute("UPDATE local_member SET project_id=? WHERE repo=?", (key, str(repo)))
