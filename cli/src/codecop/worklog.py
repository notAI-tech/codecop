"""One small local record per session, grouped by project work item. Optional hook timing and Git test counts supplement agent reports.

Phase boundaries, test requests, scenarios and results come from the agent. No
transcript, no commands and no inferred attribution from the contents of tests.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from urllib.parse import quote, urlencode
from pathlib import Path

import typer

from . import localprojects, client as api, onboarding, workactivity, workevents
from .workrollup import DEFAULT_TAGS, rollup

PHASES = ("investigate", "build", "test", "wait", "rework")
KINDS = ("feature", "bug", "other")
ORIGINS = ("developer", "agent", "unknown")
RESULTS = ("passed", "failed", "skipped")
LABEL = {"type": "string", "minLength": 1, "maxLength": 80}
WRITE = {
    "type": "object", "additionalProperties": False,
    "description": "Work log shared on completion if connected. Start with kind and title or resume an item. Use the new session id for phase changes and final tests. No prompts or logs.",
    "properties": {
        **workevents.FIELDS,
        "model": {"type": "string", "maxLength": 100, "pattern": f"^{workactivity.MODEL_PATTERN}$",
                  "description": "Active coding model ID for this session. Omit if unknown. Hook data takes precedence."},
        "resume": {"type": "string", "description": "Continue this project item in a new session."},
        "prs": {"type": "array", "maxItems": 20, "items": {"type": "integer", "minimum": 1},
                "description": "Pull request numbers for this repository."},
        "kind": {"enum": list(KINDS)}, "title": LABEL, "id": {"type": "string"},
        "phase": {"enum": list(PHASES)}, "finish": {"enum": ["done", "blocked"]},
        "test_requests": {"type": "integer", "minimum": 0, "description": "Developer messages explicitly requesting tests. Omit if unknown."},
        "scenarios": {"type": "array", "maxItems": 20, "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "origin", "result"],
            "properties": {"name": LABEL, "origin": {"enum": list(ORIGINS)}, "result": {"enum": list(RESULTS)}}}},
    },
}


def _label(value) -> str:
    from .learnings import clean_text, refuse_reason
    if not isinstance(value, str) or len(value) > 80 or refuse_reason(value):
        raise ValueError("Use a short label without secrets, data or prompts (80 characters maximum).")
    label = clean_text(value, 80)[0]
    if not label:
        raise ValueError("Supply a short, nonempty label.")
    return label


def _finish(row: dict, args: dict) -> None:
    scenarios = args.get("scenarios", [])
    requests = args.get("test_requests")
    if requests is not None and (type(requests) is not int or requests < 0):
        raise ValueError("test_requests must be a nonnegative integer.")
    if not isinstance(scenarios, list) or len(scenarios) > 20:
        raise ValueError("Supply up to 20 distinct test scenarios.")
    tests = []
    for test in scenarios:
        if (not isinstance(test, dict) or set(test) != {"name", "origin", "result"}
                or test["origin"] not in ORIGINS or test["result"] not in RESULTS):
            raise ValueError("Each scenario needs a name, origin and result.")
        name = _label(test["name"])
        if any(t["name"].casefold() == name.casefold() for t in tests):
            raise ValueError("Report each scenario once with its final result.")
        tests.append({**test, "name": name})
    row.update(status=args["finish"], test_requests=requests, scenarios=tests)


def _git(root: Path, local: bool) -> dict:
    from .proofs import change, push
    data = {}
    try:
        commit = change.sha_of(root, "HEAD")
        if commit:
            data["commit"] = commit
            if branch := push.branch_of(root):
                data["branch"] = _label(branch)
        if local and (name := change.git(root, "config", "--get", "user.name", ok=True).strip()):
            data["git_user"] = _label(name)
    except (ValueError, change.ChangeError):
        pass
    return data


def _counts(row, args, observed, added):
    turns = args.get("turns", {})
    if not isinstance(turns, dict) or set(turns) - set(workevents.TURN_TYPES):
        raise ValueError("Unknown turn classification.")
    for n in [*turns.values(), *(args[k] for k in ("developer_turns", "tests_added") if k in args)]:
        if type(n) is not int or not 0 <= n <= 1_000_000:
            raise ValueError("Counts must be integers from zero to one million.")
    if turns:
        row["turns"] = turns
    if "developer_turns" in args:
        row.update(developer_turns=args["developer_turns"], activity_basis="agent")
    row.update(observed)
    if "developer_turns" in row:
        row["turns_basis"] = "hooks" if "developer_turns" in observed else "agent"
    if added is not None:
        row.update(tests_added=added, tests_basis="git")
    elif "tests_added" in args:
        row.update(tests_added=args["tests_added"], tests_basis="agent")


def _measure(db, repo, args, destination, now):
    # Git runs outside the work log write transaction. Fingerprints never appear in reports.
    snapshot, observed, added = None, {}, None
    if "id" not in args:
        try:
            from . import worktests
            snapshot = worktests.baseline(Path(repo))
        except Exception:
            pass
    elif "finish" in args and isinstance(args["id"], str):
        before = _read(db, repo, args["id"], destination)[0]
        if before["status"] == "open":
            try:
                observed = workactivity.metrics(Path(repo), before["started"], now, before["agent"])
            except Exception:
                pass
            saved = db.execute("SELECT snapshot FROM work_baseline WHERE repo=? AND id=?", (repo, args["id"])).fetchone()
            if saved:
                try:
                    from . import worktests
                    added = worktests.added(Path(repo), json.loads(saved[0]))
                except Exception:
                    pass
    return snapshot, observed, added


def _update(db, repo: str, client: str, args: dict, destination: str, parent: dict | None = None, sharing=None) -> dict:
    args = dict(args)
    if "model" in args and not workactivity.valid_model(args["model"]):
        raise ValueError("Supply a model ID without spaces, credentials or prompts (100 characters maximum).")
    model = args.pop("model", None)
    tags = args.pop("tags", [])
    if not isinstance(tags, list) or len(tags) > len(workevents.WORK_TAGS) or any(t not in workevents.WORK_TAGS for t in tags):
        raise ValueError("Use supported work tags.")
    prs = args.pop("prs", [])
    if not isinstance(prs, list) or len(prs) > 20 or any(type(n) is not int or not 1 <= n <= 2147483647 for n in prs):
        raise ValueError("Supply up to 20 pull request numbers for this repository.")
    if parent:
        if set(args) - {"resume", "phase"}:
            raise ValueError("Resume by item id, with an optional phase and pull requests.")
        args.pop("resume")
        args.update(title=parent["title"], kind=parent["kind"])
    git = _git(Path(repo), not destination) if "id" not in args or "finish" in args else {}
    db.execute("CREATE TABLE IF NOT EXISTS work_baseline (repo TEXT,id TEXT,snapshot TEXT,PRIMARY KEY(repo,id))")
    now = int(time.time())
    snapshot, observed, added = _measure(db, repo, args, destination, now)
    db.execute("BEGIN IMMEDIATE")
    if set(args) <= {"title", "kind", "phase"} and args.get("kind") in KINDS and args.get("phase", "investigate") in PHASES:
        row = dict(id=uuid.uuid4().hex[:16], kind=args["kind"], title=_label(args.get("title")),
                   agent=_label(client), started=now, phase=args.get("phase", "investigate"),
                   seconds={}, status="open", basis="agent-reported")
        row["item_id"] = parent["id"] if parent else row["id"]
        if snapshot is not None:
            db.execute("INSERT INTO work_baseline VALUES (?,?,?)", (repo, row["id"], json.dumps(snapshot)))
    else:
        if not isinstance(args.get("id"), str):
            raise ValueError("Start work with kind and title, or supply the work id.")
        row = _read(db, repo, args["id"], destination)[0]
        if row["status"] != "open":
            raise ValueError("This work record is already closed.")
        phase = row.pop("phase")
        now = max(now, row["updated"])
        row["seconds"][phase] = row["seconds"].get(phase, 0) + now - row["updated"]
        if set(args) <= {"id", "phase", "events"} and ("phase" in args or "events" in args) and args.get("phase", phase) in PHASES:
            row["phase"] = args.get("phase", phase)
        elif set(args) <= {"id", "finish", "scenarios", "test_requests", *workevents.FIELDS} and args.get("finish") in ("done", "blocked"):
            _finish(row, args)
            _counts(row, args, observed, added)
            db.execute("DELETE FROM work_baseline WHERE repo=? AND id=?", (repo, row["id"]))
        else:
            raise ValueError("Supply id and a phase, or id and finish (done or blocked).")
    if model and "model" not in observed:
        row["model"] = model
    defaults = DEFAULT_TAGS.get(row["kind"], ())
    if tags or defaults:
        row["tags"] = list(dict.fromkeys([*defaults, *row.get("tags", []), *tags]))
    workevents.collect_setup(db, repo, destination, row, now)
    workevents.merge(row, args.get("events", []))
    row["prs"] = list(dict.fromkeys([*row.get("prs", []), *prs]))
    if len(row["prs"]) > 20:
        raise ValueError("Supply up to 20 pull request numbers for this repository.")
    row.update(updated=now, elapsed_seconds=now - row["started"], **git)
    db.execute("INSERT OR REPLACE INTO agent_work VALUES (?, ?, ?, ?)", (repo, row["id"], now, json.dumps(row)))
    if sharing is not None and "id" not in args:
        from .teamsync import bind
        bind(db, repo, row, sharing)
    if destination and "id" not in args:
        db.execute("INSERT INTO work_target VALUES (?,?,?,0)", (repo, row["id"], destination))
    elif "finish" in args:
        # A task started locally or in a different team cannot be shared by a later login.
        db.execute("UPDATE work_target SET pending=1 WHERE repo=? AND id=? AND destination=?", (repo, row["id"], destination))
    db.commit()
    return row


def _read(db, repo: str, key: str, destination: str) -> list[dict]:
    rows = db.execute("SELECT a.data FROM agent_work a LEFT JOIN work_target t ON t.repo=a.repo AND t.id=a.id "
                      "WHERE a.repo=? AND coalesce(t.destination,'')=? AND (?='recent' OR a.id=?) "
                      "ORDER BY a.updated DESC, a.rowid DESC LIMIT 10", (repo, destination, key, key)).fetchall()
    if not rows and key != "recent":
        raise ValueError("Unknown work id for this repository.")
    return [json.loads(row[0]) for row in rows]


def _gaps(row):
    if not set(workactivity.GAP_FIELDS) <= row.keys():
        return ""
    count = row["pause_count"]
    pauses = f"{count} pause" + ("" if count == 1 else "s")
    if count:
        average = round(row["pause_seconds"] / count, 1)
        pauses += f" ({row['pause_seconds']}s total, {average:g}s average, {row['longest_pause_seconds']}s longest)"
    interruptions = row["interruption_count"]
    if interruptions:
        label = "interruption" if interruptions == 1 else "interruptions"
        pauses += f" · {interruptions} {label} ({row['interruption_seconds']}s total)"
    return pauses


def _summary(row: dict, detail: bool) -> str:
    times = ", ".join(f"{k} {v}s" for k, v in row["seconds"].items())
    by = f"{row['uploaded_by']} · " if row.get("uploaded_by") else ""
    lines = [f"{by}{row['id']} {row['kind']} · {row['title']} · {row.get('phase', row['status'])} · "
             f"{row['elapsed_seconds']}s elapsed through last update" + (f" ({times})" if times else "")]
    if row.get("item_id"):
        links = " ".join(f"#{n}" for n in row.get("prs", []))
        lines.append(" · ".join(filter(None, [f"Item {row['item_id']}", row["agent"], row.get("model"), links])))
    if row.get("tags"):
        lines.append("Work · " + ", ".join(t.replace("_", " ") for t in row["tags"]))
    metrics = []
    if "active_seconds" in row:
        metrics.append(f"{row['active_seconds']}s active ({row['activity_basis']})")
    if "developer_turns" in row:
        metrics.append(f"{row['developer_turns']} developer turns ({row.get('turns_basis', row['activity_basis'])})")
    if "tests_added" in row:
        metrics.append(f"{row['tests_added']} new tests ({row['tests_basis']})")
    if metrics:
        lines.append(" · ".join(metrics))
    if gaps := _gaps(row):
        lines.append(gaps)
    if row.get("turns"):
        lines.append("Agent classification · " + ", ".join(f"{k} {v}" for k, v in row["turns"].items()))
    for e in row.get("events", []):
        attempts = f" · {e['attempts']} attempts" if e.get("attempts", 1) > 1 else ""
        lines.append(f"{e['kind']} · {e['tag']} · {e['summary']} · {e['status']} ({e['source']}){attempts}")
    if "scenarios" in row:
        counts = []
        for origin in ORIGINS:
            group = [t for t in row["scenarios"] if t["origin"] == origin]
            if group:
                ran = sum(t["result"] != "skipped" for t in group)
                passed = sum(t["result"] == "passed" for t in group)
                counts.append(f"{origin} {ran}/{len(group)} run, {passed} passed")
        requests = row["test_requests"]
        lines.append(f"Developer test requests {requests if requests is not None else 'unknown'} · " +
                     (" · ".join(counts) or "no scenarios reported"))
        if detail:
            lines.extend(f"{t['origin']} · {t['result']} · {t['name']}" for t in row["scenarios"])
    return "\n".join(lines)


def _sync(db, repo, team, destination, key):
    """At most five uploads per call. No network while holding a SQLite write lock."""
    token = api.load_token(team["server"])
    if not token:
        return "Signed out. Local reports only."
    remote = api.Client(team["server"], token)
    path = f"/api/v1/orgs/{quote(team['org'], safe='')}/work?" + urlencode({"project": team["project"], "repo": team["repo"]})
    pending = db.execute("SELECT id FROM work_target WHERE repo=? AND destination=? AND pending>0 ORDER BY pending,rowid LIMIT 5",
                         (repo, destination)).fetchall()
    refused = 0
    try:
        for (work_id,) in pending:
            try:
                result = remote.request("POST", path, _read(db, repo, work_id, destination)[0], timeout=3)
            except api.ApiError as error:
                if not 400 <= error.status < 500 or error.status == 429:
                    raise
                # Move rejected records behind new uploads. They may become valid after a permission or server change.
                db.execute("UPDATE work_target SET pending=pending+1 WHERE repo=? AND id=? AND pending>0", (repo, work_id))
                db.commit()
                refused += 1
                continue
            if not isinstance(result, dict) or result.get("id") != work_id:
                return "Work upload pending. Retrying on the next work call."
            db.execute("UPDATE work_target SET pending=0 WHERE repo=? AND id=?", (repo, work_id))
            _cache(db, destination, [result])
        if key and (key == "project" or key.startswith("item:")):
            params = {"project": team["project"], "work": key.partition(":")[2], "limit": 10}
            url = path.partition("?")[0] + "/items?" + urlencode(params)
            for item in remote.request("GET", url, timeout=3)["data"]:
                for session in item["sessions"]:
                    if item["project"] != team["project"]:
                        continue
                    target = json.dumps([team["server"], team["org"], team["project"], session["repo"]])
                    _cache(db, target, [session])
        elif key:
            url = path if key == "recent" else path + "&" + urlencode({"work": key})
            result = remote.request("GET", url, timeout=3)
            _cache(db, destination, result["data"])
    except (api.ApiError, OSError, TypeError, KeyError):
        return "Team sync unavailable. Showing local and cached work. Retrying on the next work call."
    if refused:
        return f"Team declined {refused} work report(s). Kept locally for retry."
    return f"Shared {len(pending)} work report(s) with your team." if pending else ""


def _cache(db, destination, rows):
    db.executemany("INSERT OR REPLACE INTO work_cache VALUES (?,?,?,?)",
                   [(destination, row["id"], row["updated"], json.dumps(row)) for row in rows])
    db.commit()


def handle(root: Path, client: str, write: bool, value, remote=None, *, offline=False, allow_sync=True) -> tuple[str, dict]:
    if not isinstance(value, dict if write else str):
        raise ValueError("Use note with a work object, or context with a work id or 'recent'.")
    repo = str(root.resolve())
    team = {}
    if remote is not None:
        from .onboard_sync import connected
        team = connected(root, remote)
    destination = json.dumps([team[k] for k in ("server", "org", "project", "repo")]) if team else ""
    from . import teamsync
    sharing = teamsync.active(root, "work", remote) if not team and not offline and allow_sync else {}
    shared = teamsync.flush(root, automatic=True, remote=remote) if sharing and not write else ""
    with onboarding.database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS agent_work (repo TEXT, id TEXT, updated INTEGER, data TEXT, PRIMARY KEY(repo,id))")
        db.execute("CREATE TABLE IF NOT EXISTS work_target (repo TEXT, id TEXT, destination TEXT, pending INTEGER, PRIMARY KEY(repo,id))")
        db.execute("CREATE TABLE IF NOT EXISTS work_cache (destination TEXT, id TEXT, updated INTEGER, data TEXT, PRIMARY KEY(destination,id))")
        parent = None
        if (write and "resume" in value) or (not write and (value == "project" or value.startswith("item:"))):
            key = value["resume"] if write else value.partition(":")[2]
            if not isinstance(key, str) or ((write or value != "project") and not re.fullmatch("[0-9a-f]{16}", key)):
                raise ValueError("Use a 16-digit hexadecimal item id from context {work: 'project'}.")
            sync = _sync(db, repo, team, destination, f"item:{key}" if key else "project") if team and not offline else shared
            items = _items(db, root, team, key)
            if key and not items:
                raise ValueError("Unknown work item for this project.")
            if not write:
                return _describe(items, bool(key)) + ("\n" + sync if sync else ""), {"items": items}
            parent = items[0]
        if write:
            rows = [_update(db, repo, client, value, destination, parent, sharing or ({} if not allow_sync else None))]
            if sharing and value.get("finish"):
                shared = teamsync.flush(root, automatic=True, remote=remote)
        sync = _sync(db, repo, team, destination, None if write else value) if team and not offline else shared
        if not write:
            cached = db.execute("SELECT data FROM work_cache WHERE destination=? AND (?='recent' OR id=?) "
                                "ORDER BY updated DESC LIMIT 10", (destination, value, value)).fetchall()
            if value == "recent":
                merged = {r["id"]: r for r in _read(db, repo, value, destination)}
                for (data,) in cached:
                    row = json.loads(data)
                    merged[row["id"]] = row
                rows = sorted(merged.values(), key=lambda r: r["updated"], reverse=True)[:10]
            else:
                rows = [json.loads(cached[0][0])] if cached else _read(db, repo, value, destination)
    text = "Agent-reported · elapsed includes idle time.\n" + "\n".join(_summary(r, value != "recent") for r in rows)
    return (text if rows else "No work recorded here.") + ("\n" + sync if sync else ""), {"work": rows}


def _items(db, root: Path, team: dict, key: str):
    """Local projects use the membership registry. A console project uses its exact server, org and slug."""
    args = []
    if team:
        scope = " AND ".join(f"json_extract(t.destination,'$[{i}]')=?" for i in range(3))
        args = [team[k] for k in ("server", "org", "project")]
    else:
        args = [str(p) for p in localprojects.members(root)]
        scope = "t.destination IS NULL AND a.repo IN (" + ",".join("?" for _ in args) + ")"
    query = ("SELECT a.repo, a.data, t.destination FROM agent_work a LEFT JOIN work_target t ON t.repo=a.repo AND t.id=a.id "
             f"WHERE {scope}")
    if team:
        query += f" UNION ALL SELECT NULL, t.data, t.destination FROM work_cache t WHERE {scope}"
        args *= 2
    rows = {}
    for repo, data, destination in db.execute(query, args):
        session = json.loads(data)
        item_id = session.setdefault("item_id", session["id"])
        if key and item_id != key:
            continue
        session["repo"] = json.loads(destination)[3] if destination else Path(repo).name
        rows[session["id"]] = session
    grouped = {}
    for session in rows.values():
        grouped.setdefault(session["item_id"], []).append(session)
    items = [rollup(sessions) for sessions in grouped.values()]
    return sorted(items, key=lambda item: item["updated"], reverse=True)[:10]


def _describe(items, detail):
    if not items:
        return "No work recorded in this project."
    lines = ["Agent reports · session times include idle time. Gaps between sessions are excluded."]
    for item in items:
        links = ", ".join(f"{p['repo']}#{p['number']}" for p in item["prs"])
        lines.append(f"{item['id']} · {item['kind']} · {item['title']} · {item['status']} · "
                     f"{len(item['sessions'])} sessions · {item['elapsed_seconds']}s · " + (links or ", ".join(item["repos"])))
        totals = [f"{item[k]} {label}" for k, label in (("active_seconds", "active seconds"), ("developer_turns", "developer turns"),
                                                        ("tests_added", "new tests")) if k in item]
        models = dict.fromkeys(s["model"] for s in item["sessions"] if s.get("model"))
        if models:
            totals.append(", ".join(models))
        if totals:
            lines.append(" · ".join(totals))
        if gaps := _gaps(item):
            lines.append(gaps)
        if detail:
            lines.append(_timeline(item))
    return "\n".join(lines)


def _timeline(item):
    lines = []
    for session in item["sessions"]:
        identity = session.get("uploaded_by") or session.get("git_user") or "local"
        branch = session.get("branch", "")
        commit = session.get("commit", "")[:12]
        lines.append(" · ".join(filter(None, [identity, session["repo"], branch, commit])))
        lines.append(_summary(session, True))
    return "\n".join(lines)


def work_cmd(path: Path = typer.Argument(Path(".")), item: str = typer.Option("", "--item"),
             local: bool = typer.Option(False, "--local", help="Read this machine's local-only project history."),
             as_json: bool = typer.Option(False, "--json")):
    """Show recent project work or one item's sessions, repositories, pull requests and reported tests."""
    try:
        text, data = handle(path.resolve(), "", False, "item:" + item if item else "project", remote=None if local else True, allow_sync=not local)
    except (ValueError, OSError, sqlite3.Error) as exc:
        typer.echo(f"Cannot read work history. {exc}", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(data, ensure_ascii=False) if as_json else text)
