"""Optional setup. The first local context call only does cheap, offline discovery."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager

from . import statedir


@contextmanager
def database():
    base = statedir.base()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(base / "codecop.db", timeout=10)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS setup (root TEXT PRIMARY KEY, data TEXT NOT NULL)")
        yield db


def state(root):
    if not (statedir.base() / "codecop.db").exists() or os.getenv("CODECOP_HOSTED"):
        return {}
    with database() as db:
        row = db.execute("SELECT data FROM setup WHERE root=?", (str(root.resolve()),)).fetchone()
    return json.loads(row[0]) if row else {}


def update(root, **fields):
    key = str(root.resolve())
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM setup WHERE root=?", (key,)).fetchone()
        doc = json.loads(row[0]) if row else {}
        doc.update(fields)
        db.execute("INSERT OR REPLACE INTO setup VALUES (?,?)", (key, json.dumps(doc)))


def group(roots, project):
    if len({root.name for root in roots}) < len(roots):
        raise ValueError("Architecture maps need distinct checkout folder names.")
    for root in roots:
        update(root, project=project, siblings=[str(p) for p in roots if p != root])


def destination(root, url, org=None):
    """Never infer a team from the basename of a personal checkout."""
    from . import client
    from .proofs.push import team_remote_name
    from urllib.parse import quote
    saved = state(root).get("team") or {}
    org = org or client.org_setting(client.load_settings())
    if not org or not client.load_token(url):
        return {}
    name = team_remote_name(root)
    if not name or "/" not in name:
        return {}
    api = client.Client(url, client.load_token(url))
    try:
        rows = api.request("GET", f"/api/v1/orgs/{quote(org, safe='')}/repos", timeout=4)["data"]
    except client.ApiError as error:
        if (error.code in ("unreachable", "connection_lost") and saved.get("server") == url
                and saved.get("org") == org and saved.get("repo") == name):
            return saved
        return {}
    except (KeyError, TypeError):
        return {}
    matches = [r for r in rows or [] if (r.get("full_name") or "").lower() == name.lower()]
    if len(matches) == 1 and matches[0].get("enabled", True) and (matches[0].get("project") or {}).get("slug"):
        team = dict(server=url, org=org, repo=name, project=matches[0]["project"]["slug"])
        policy = team if matches[0].get("pr_body") is True else None
        if state(root).get("managed_pr_team") != policy:
            update(root, managed_pr_team=policy)
        return team
    return {}


def team_facts(root):
    info = state(root)
    cache = info.get("cache") or {}
    return cache.get("facts", {}) if cache.get("team") == info.get("team") else {}


def questions(root, result):
    from . import learnings
    store = learnings.Store(root, statedir.default_out(root))
    active = [e for e in store.entries() if e["status"] == "active"]
    known = {(e.get("source") or {}).get("ask") for e in active if e["basis"] == "user"}
    scopes = {(e["value"]["scope"]["table"]) for e in active
              if ((e.get("value") or {}).get("scope") or {}).get("source") == "user"}
    facts = team_facts(root)
    known.update(facts)
    scopes.update(k[6:] for k in facts if k.startswith("scope:"))
    for e in active:
        if e["basis"] in ("user", "production") and "rows" in (e.get("value") or {}):
            known.update("rows:" + a[6:] for a in e["about"] if a.startswith("table:"))
    out = []
    for q in result["questions"]:
        key = q["key"]
        if key == "scope":
            tables = [t for t in result["scope_tables"] if t not in scopes]
            if not tables:
                continue
            q = dict(q, tables=tables, text=f"Which column limits rows to a tenant on {', '.join(tables)}?")
        if key == "schema_source":
            import hashlib
            signature = hashlib.sha256(json.dumps(sorted(result["missing_tables"])).encode()).hexdigest()[:12]
            q = dict(q, ask="schema-" + signature)
        if q.get("ask", key) not in known:
            out.append(q)
    return out[:6]


def save(root, q, answer):
    from . import learnings
    from .proofs import scope
    store = learnings.Store(root, statedir.default_out(root))
    by = learnings.user_label(root)
    key = q["key"]
    if len(answer) > 180:
        raise ValueError("Use at most 180 characters.")
    if key == "scope":
        for table in q["tables"]:
            _, entry = scope.write_note(store, dict(item=table, scope=answer, source="user"), by, "Setup")
            if entry["basis"] != "user":
                store.accept(entry["id"], by=by, why="Setup")
        return
    rows = key.startswith("rows:")
    if rows and (not answer.replace(",", "").isdigit() or len(answer) > 18):
        raise ValueError("Enter a whole number of rows.")
    store.add(kind="expect" if rows else "decision", basis="user", by=by,
              about=["table:" + key[5:]] if rows else ["area:project"],
              value={"rows": int(answer.replace(",", ""))} if rows else None,
              title=("Expected rows for " + key[5:])[:70] if rows else
                    ("Product" if key == "product" else "Schema source"),
              text=answer, source={"ask": q.get("ask", key)})


def context(root, explicit=False):
    from . import siblings
    from .onboard_discovery import discover
    info = state(root)
    if not explicit and (info.get("offered") or info.get("ready")):
        return ""
    from .cli import load_config
    config = load_config(root)
    paths = siblings.paths_of(root, config)
    result = discover(root, paths)
    if not explicit:
        update(root, offered=True)
        return result["summary"] + "\nOffer CodeCop setup once. Use context {setup:true} for details or codecop init. Optional."
    lines = [result["summary"], "Project: " + siblings.project_name(root, config), "Repositories: " +
             ", ".join(p.name for p in [root, *paths])]
    from . import verification
    hints = verification.summary(verification.prepare(root))
    if hints:
        lines.append(hints)
    cache = info.get("cache") or {}
    if cache.get("team") == info.get("team") and cache.get("conflicts"):
        lines.append("Pending conflicts: " + ", ".join(cache["conflicts"][:5]) + ". Run codecop learn sync --resolve.")
    for key, fact in list(team_facts(root).items())[:8]:
        lines.append(f"Team · {key} = {str(fact['value'])[:180]} · {fact.get('by')} · {fact.get('updated')}")
    lines.extend(q["text"] + (" Suggested: " + q["guess"] if q.get("guess") else "")
                 for q in questions(root, result))
    return "\n".join(lines)
