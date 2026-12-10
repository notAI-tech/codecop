"""The dbconn kind for Django (docs/kinds.md 9a): a settings module whose `DATABASES` keeps no connection between requests.

Django opens a database connection when a request first needs one and closes it when the request ends, unless
`CONN_MAX_AGE` is set (persistent connections) or, from Django 5.1, `"pool"` is set in `OPTIONS` (psycopg 3's pool). The
default is 0: a new connection, its handshake and its server process, per request. That is the kind's existing
`connection_per_task` finding, measured the same way (a statement on a new connection each time against one reused).

A site: a Python module that assigns `DATABASES = {...}` (a settings module, not a test settings file) whose default
database is PostgreSQL (the ENGINE names `postgresql` / `postgis`, or the URL default of `env.db(..)` /
`dj_database_url.config(..)` is a `postgres://` one; a URL read from the environment with no default counts when the
requirements name psycopg). SQLite, MySQL and others are not sites. Not a site when any of these appears anywhere in the
repository's code or config (never `.env` files): `CONN_MAX_AGE`, `conn_max_age=` (django-environ, dj-database-url), a
`"pool"` option, a pooler package (django-db-geventpool, django-db-connection-pool) or a pooler named in a compose or
config file (PgBouncer, PgCat, Odyssey, Supavisor, a `pooler.` host): the setting is there, or the cost is elsewhere.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text

ASSIGN = re.compile(r"(?m)^DATABASES\s*(?::[^=\n]+)?=\s*\{")
POSTGRES = re.compile(r"django\.db\.backends\.postgresql|django\.contrib\.gis\.db\.backends\.postgis|\bpostgres(?:ql)?(?:\+\w+)?://|\bpostgis://", re.I)
OTHER = re.compile(r"django\.db\.backends\.(?:sqlite3|mysql|oracle)|\b(?:sqlite|mysql|oracle|mssql)(?:\+\w+)?://|django\.contrib\.gis\.db\.backends\.(?:spatialite|mysql)", re.I)
FROM_ENV = re.compile(r"\benv\.db(?:_url)?\s*\(|\bdj_database_url\.(?:config|parse)\s*\(|\bdatabase_url\b", re.I)
PSYCOPG = re.compile(r"\bpsycopg", re.I)
# anywhere in code or config: the setting, or a pooling backend package
REUSE = re.compile(r"CONN_MAX_AGE|conn_max_age\s*=|django[-_]db[-_]geventpool|django[-_]db[-_]connection[-_]pool|dj_db_conn_pool", re.I)
# in a compose or config file (not code): a pooler in front of the database
POOLER = re.compile(r"\bpgbouncer\b|\bpgcat\b|\bodyssey\b|\bsupavisor\b|\bpooler\.[\w.-]+|:6432\b", re.I)
POOL_OPTION = re.compile(r"[\"']pool[\"']\s*:")
REQUIREMENTS = re.compile(r"(?:^|/)(?:requirements[\w.-]*\.(?:txt|in)|pyproject\.toml|setup\.cfg|Pipfile|poetry\.lock|uv\.lock)$")
TEST_SETTINGS = re.compile(r"(?:^|/)(?:test|tests|testing|test_settings|settings_test|ci)\.py$", re.I)
REUSE_EXT = (".py", ".toml", ".txt", ".cfg", ".ini", ".conf", ".yml", ".yaml", ".json", ".in")
SKIP_DIRS = {"node_modules", "vendor", ".git", "dist", "build", ".venv", "venv", "__pycache__", "site-packages"}


def _block(src: str, start: int) -> str:
    """The `{...}` that opens at start (the dict assigned to DATABASES)."""
    depth = 0
    for j in range(start, min(len(src), start + 8000)):
        depth += {"{": 1, "}": -1}.get(src[j], 0)
        if depth == 0:
            return src[start:j + 1]
    return src[start:start + 8000]


def _repo_text(root: Path, by_lang: dict):
    """(relative path, text) of the repository's Python files and config files (never `.env*`)."""
    import os
    seen = set()
    for rel in (by_lang or {}).get("python") or []:
        seen.add(rel)
        yield rel, read_text(Path(root) / rel) or ""
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if f.startswith(".env") or not (f.endswith(REUSE_EXT) or f in ("Dockerfile", "Procfile", "Pipfile")):
                continue
            p = Path(dirpath) / f
            rel = str(p.relative_to(root))
            if rel in seen:
                continue
            try:
                if p.stat().st_size > 2_000_000:
                    continue
            except OSError:
                continue
            yield rel, read_text(p) or ""


def sites(root: Path, by_lang: dict, cfg: dict, test_path) -> list[dict]:
    root = Path(root)
    found = []
    for rel in (by_lang or {}).get("python") or []:
        if test_path.search(rel) or TEST_SETTINGS.search(rel):
            continue
        src = read_text(root / rel) or ""
        m = ASSIGN.search(src) if "DATABASES" in src else None
        if m:
            found.append((rel, src, m))
    if not found:
        return []
    reuse, psycopg = "", False
    for rel, text in _repo_text(root, by_lang):
        if not reuse:
            r = REUSE.search(text) or (None if rel.endswith(".py") else POOLER.search(text))
            if r:
                reuse = f"{rel}:{text.count(chr(10), 0, r.start()) + 1}"
        if not psycopg and REQUIREMENTS.search(rel) and PSYCOPG.search(text):
            psycopg = True
    if reuse:
        return []
    out = []
    for rel, src, m in found:
        block = _block(src, m.end() - 1)
        if POOL_OPTION.search(block) or OTHER.search(block) and not POSTGRES.search(block):
            continue
        if not POSTGRES.search(block) and not (FROM_ENV.search(block) and psycopg):
            continue
        line = src.count("\n", 0, m.start()) + 1
        out.append({"file": rel, "line": line, "language": "python", "client": "django", "engine": "postgres",
                    "call": "\n".join(src[m.start():].split("\n")[: max(1, block.count("\n") + 1)])[:3000],
                    "in_function": False, "per_request": True, "pool_guard": None,
                    "per_call_how": "Django connects and closes per request: DATABASES has no CONN_MAX_AGE; loopback, no TLS: a lower bound",
                    "fix_after": "DATABASES['default']['CONN_MAX_AGE'] = 60 with CONN_HEALTH_CHECKS = True "
                                 "(or, Django 5.1+ with psycopg 3, OPTIONS = {'pool': True})"})
    return out
