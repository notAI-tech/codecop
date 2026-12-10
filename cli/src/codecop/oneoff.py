"""Code that runs alone, not as concurrent requests: one-off scripts (seeds, fixtures, migrations, backfills) and the
scripts a build or deploy hook runs (a Render buildCommand or preDeployCommand, a Procfile `release:` line, fly.toml's
release_command, a package.json build/postinstall/seed script or prisma.seed, a Dockerfile RUN). Two sessions of such
code do not race each other, so a race found in it is not measured with concurrent sessions."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .runsonce import RUNS_ONCE_PATH

# entry points that run many at once (a request, recurring work): code reached from one of them is not run alone
CONCURRENT_ORIGINS = ("http", "workflow", "activity", "job", "consumer", "websocket", "grpc", "graphql", "rpc", "event")
_HOOK_FILE = re.compile(r"(^|/)(render\.ya?ml|Procfile[^/]*|fly\.toml|package\.json|Dockerfile[^/]*|railway\.(?:json|toml)|app\.json|"
                        r"nixpacks\.toml|vercel\.json|netlify\.toml)$")
# keys and lines that run once per build or deploy (never the start command: a server runs many requests at once)
_HOOK_LINE = re.compile(r"^\s*(?:-\s*)?(?:buildCommand|preDeployCommand|releaseCommand|release_command|build_command|"
                        r"postdeploy|predeploy|release|RUN)\b\s*[:=]?\s*(.+)$", re.I)
_PKG_HOOKS = re.compile(r"^(?:pre|post)?(?:build|install|prepare|seed|migrate|vercel-build|heroku-postbuild|db:[\w:-]+|seed:[\w:-]+)$")
_SRC = re.compile(r"(?<![\w./-])((?:[\w.-]+/)*[\w.-]+\.(?:py|js|mjs|cjs|ts|mts|rb|go|sh|php|ex|exs))\b")
_MODULE = re.compile(r"\bpython[\d.]*\s+(?:-\w\s+)*-m\s+([\w.]+)")
_SKIP = {"node_modules", ".git", "vendor", "dist", ".venv", "venv", "site-packages", "__pycache__"}


def _commands(rel: str, text: str) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    if rel.endswith("package.json"):
        try:
            doc = json.loads(text)
        except ValueError:
            return out
        scripts = doc.get("scripts") if isinstance(doc.get("scripts"), dict) else {}
        for name, cmd in scripts.items():
            if isinstance(cmd, str) and _PKG_HOOKS.match(str(name)):
                out.append((cmd, 0))
        seed = (doc.get("prisma") or {}).get("seed") if isinstance(doc.get("prisma"), dict) else None
        if isinstance(seed, str):
            out.append((seed, 0))
        return out
    for i, line in enumerate(text.splitlines(), 1):
        m = _HOOK_LINE.match(line)
        if m:
            out.append((m.group(1), i))
    return out


def hook_scripts(root: Path | None, cache: dict | None = None) -> dict[str, str]:
    """{repository file: "hook file:line"} of the scripts a build or deploy hook runs."""
    if cache is not None and "hooks" in cache:
        return cache["hooks"]
    found: dict[str, str] = {}
    if root and Path(root).is_dir():
        root = Path(root)
        named: list[tuple[str, str]] = []
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if d not in _SKIP]
            for f in fn:
                rel = os.path.relpath(os.path.join(dp, f), root).replace(os.sep, "/")
                if not _HOOK_FILE.search(rel):
                    continue
                try:
                    text = (root / rel).read_text(errors="replace")[:200_000]
                except OSError:
                    continue
                base = rel.rsplit("/", 1)[0] + "/" if "/" in rel else ""
                for cmd, line in _commands(rel, text):
                    where = f"{rel}:{line}" if line else rel
                    for p in _SRC.findall(cmd):
                        named.append((p.lstrip("./"), where))
                        if base:
                            named.append((base + p.lstrip("./"), where))
                    for mod in _MODULE.findall(cmd):
                        named.append((mod.replace(".", "/") + ".py", where))
        for p, where in named:
            if (root / p).is_file():
                found.setdefault(p, where)
    if cache is not None:
        cache["hooks"] = found
    return found


def runs_alone(file: str, sites: list[dict] | None = None, hooks: dict[str, str] | None = None) -> str:
    """Why the code of `file` runs alone (words), or "": a seed, fixture, migration or backfill by its path; a script a
    build or deploy hook runs; or code every inventory site of which a one-off role holds and no request or recurring
    entry point reaches."""
    file = str(file or "").lstrip("./")
    if not file:
        return ""
    if hooks and file in hooks:
        return f"run by a build or deploy hook ({hooks[file]})"
    if RUNS_ONCE_PATH.search(file):
        return "a seed, migration or backfill file: run once, by hand or by a deploy"
    # "script" is also any code only a program reaches (a CLI a cron may run many at once): only a migration role counts
    sites = [s for s in sites or [] if isinstance(s, dict)]
    if sites and all(s.get("role") == "migration" for s in sites) and not any(
            (o or {}).get("kind") in CONCURRENT_ORIGINS for s in sites for o in s.get("origins") or [] if isinstance(o, dict)):
        return "migration code no request or recurring job reaches"
    return ""
