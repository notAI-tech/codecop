"""One destination-bound exchange. Publication queues approved items, never file paths."""
import argparse
import base64
import json
import re
import shutil
from collections import Counter
from dataclasses import replace
from pathlib import Path

from . import home, signin
from .contracts import Item, SyncResult
from .publish import console_page, proof_bytes, round_preview

_GROUPS = {"learnings": {"learning", "fact"},
           "testing": {"report", "change", "finding", "review", "connection", "settings", "runtimefiles"}}


def _exchange(destination, payload):
    server = signin.server()
    if not destination.startswith(server + "/api/v1/orgs/"):
        raise signin.ConsoleError("Console changed. Reconnect with codecop sync connect.")
    token = signin.token(server)
    if not token:
        raise signin.ConsoleError("Not signed in. Run codecop login.")
    return signin.post(destination, payload, token)


def published(rt, preview_id, receipt, approval):
    """Call after publication, before sync. The approved manifest also binds the files."""
    store = rt.store
    preview = store.preview(preview_id)
    if (approval != preview.digest or receipt.digest != approval or receipt.head != preview.head
            or receipt.repo.removeprefix("github.com/") != preview.target.repo.removeprefix("github.com/") or receipt.number <= 0
            or preview.target.number not in (None, 0, receipt.number)):
        raise ValueError("publication does not match approval")
    store.record_publication(preview, receipt.number)


def _round(store, run_id):
    """What a page needs about one round beside its Review record, built from the local store, old rounds included."""
    from .notes import missing_screens, points, still_open, unchecked
    from .review import reports
    from .value import coverage, places
    s, info, rows = store.run(run_id).scope, store.handout(run_id) or {}, store.current_items(run_id)
    data, size, found = reports(rows), info.get("size") or {}, places(info, rows)
    files = [{"path": f.path, "added": (size.get(f.path) or [None, None])[0], "removed": (size.get(f.path) or [None, None])[1],
              "new": f.new, "deleted": f.deleted} for f in s.files]
    known = files and all(f["added"] is not None for f in files)
    inventory = store.inventory(run_id)
    open_lines = still_open(info, rows) if "ids" in info and "tested" in info else None
    if open_lines is None and (screens := missing_screens(info, data)):
        open_lines = [screens]
    heading = next((line.lstrip("#").strip() for line in str(data.get("review", "")).splitlines() if line.startswith("#")), "")
    return {"head": s.head, "base": s.base_sha, "merge_base": s.merge_base, "dirty": s.dirty, "files": files,
            "added": sum(f["added"] for f in files) if known else None,
            "removed": sum(f["removed"] for f in files) if known else None,
            "aspects": dict(Counter(site.aspect for site in inventory.sites)) if inventory else {},
            "unchecked": unchecked(data),
            "setting_changes": info.get("setting_changes", []),
            # The round's still-open lines before the not-checked ones, as the pull request text lists them. Left out
            # for a round reviewed before the core could list them: an empty list would say nothing is open.
            **({"still_open": open_lines} if open_lines is not None else {}),
            "smaller": {k: v[0] for k, v in info.get("ids", {}).items() if k.startswith("T")},
            "answers": {k: v for k, v in data.get("answers", {}).items() if re.fullmatch(r"[FLQTCDREP]\d+", k)},
            # Each reviewer agent's point of this round, carried agents' included, with the coding agent's answer: whole,
            # where the pull request text cuts its list short.
            "said": [[k, name, text[:1000], str(data.get("answers", {}).get(k, ""))[:1000]]
                     for k, (name, text) in list(points(data).items())[:300]],
            "title": re.sub(r"(?i)^review:\s*", "", heading), "os": info.get("os", ""), "version": info.get("version", ""),
            # A round that read only the files changed since an earlier round, or carried a whole round over at a new commit.
            **({"delta": {"since": d["since"], "files": d["files"][:50]}} if (d := info.get("delta")) and d["files"] else {}),
            **({"unnoted": names} if not info.get("same") and (names := info.get("files", {}).get("unnoted")) else {}),
            **({"same": info["same"]} if info.get("same") else {}),
            # The developer's decisions and the author's assumptions in the author's words, never the developer's own
            # words (said stays on this machine); how many messages were recorded and the latest one's session.
            **({"recorded": info["said"].get("messages", 0), "session": info["said"].get("session", "")} if "said" in info else {}),
            **({"decisions": [{k: d.get(k, "") for k in ("decision", "state", "where", "missing")} for d in data["decisions"][:100]]}
               if isinstance(data.get("decisions"), list) else {}),
            **({"assumptions": [{k: a.get(k, "") for k in ("assumption", "where")} for a in data["assumptions"][:100]]}
               if isinstance(data.get("assumptions"), list) else {}),
            # Each place on the changed lines and how it was checked (the first 200), and the count per aspect; left out
            # for a round handed out before places were recorded, so a page never reads it as "no places".
            **({"places": found[:200], "places_more": max(0, len(found) - 200), "coverage": coverage(found)} if "places" in info else {})}


def record(store, item, names, branches, number=None, head=None, title=""):
    """One record as the console receives it, and as `codecop view` reads it: the item, its operation's name, its pull
    request (number, head, title) and its branch, and for a review its round (_round). `names` (the operations) and
    `branches` (run -> branch, filled here) are the caller's."""
    if item.kind in ("settings", "runtimefiles"):
        branches[item.run_id] = item.data.scanned_on or ""
    if item.run_id not in branches:
        branches[item.run_id] = store.run(item.run_id).scope.branch
    if item.kind in _GROUPS["learnings"]:
        # Sent as proposed; a merge, close or withdrawal that came first follows in lifecycles.
        item = replace(item, lifecycle="proposed")
    # The branch and the pull request's title name the review on the console.
    row = dict(item=json.loads(item.to_json()), name=names.get(item.operation, ""), pr=number, head=head,
               branch=branches[item.run_id], title=title)
    if item.kind == "review":
        row["round"] = _round(store, item.run_id)
    return row


def _batch(rt):
    store = rt.store
    choices = store.sharing()
    allowed = set().union(*(kinds for group, kinds in _GROUPS.items() if getattr(choices, group)))
    names = store.operations()
    cursor, queued = store.cursor(), store.publications(pending=True)
    pending = {}
    manifests, links = {}, {}
    for key, pid, number in queued:
        if not pid:
            # Carried in on connect (or queued by an earlier version): the round's own records and their proof files.
            item = store.item(key)
            if item.kind in allowed:
                files = tuple(b for b in getattr(item.data, "blobs", ()) if not b.tracked and b.bytes)
                pending[key], links[key] = item, (pid, None, None, files)
            continue
        if pid not in manifests:
            preview = store.preview(pid)
            manifests[pid] = preview, {i.id: i for i in (*store.items(preview.run_id), *preview.shared)}
        preview, items = manifests[pid]
        item = items.get(key) or store.item(key)  # a lesson recorded outside review may come from another branch
        if item.kind in allowed and key in preview.item_ids:
            pending[key] = item
            # A round preview has no pull request yet, so no head; its files go all the same.
            links[key] = (pid, number, preview.head if number else None, preview.uploads)
    rows, files, missing, branches = [], {}, set(), {}
    for kind in ("Settings", "RuntimeFiles"):
        if kind.lower() in allowed and (catalog := store.catalog(pending=True, kind=kind)):
            pending[catalog.id], links[catalog.id] = catalog, ("", None, None, ())
    for key, item in pending.items():
        pid, number, head, uploads = links[key]
        row = record(store, item, names, branches, number, head, manifests[pid][0].target.title if pid else "")
        for blob in getattr(item.data, "blobs", ()):
            if blob in uploads and blob.sha256 not in files:
                try:
                    files[blob.sha256] = base64.b64encode(proof_bytes(rt, blob)).decode()
                except (OSError, ValueError):
                    missing.add(key)
        rows.append(row)
    repo = store.project.removeprefix("github.com/")
    if Path(repo).is_absolute():
        raise signin.ConsoleError("Set a Git remote before syncing.")
    # A published learning's merge, close or withdrawal, so the console stops sharing a closed one. It applies it once.
    with store._db() as db:
        lifecycles = dict(db.execute("""SELECT rows.id, json_extract(rows.body, '$.lifecycle') FROM publication
            JOIN rows ON rows.id=publication.item WHERE publication.pr IS NOT NULL
            AND json_extract(rows.body, '$.data.type') IN ('Learning', 'Fact')
            AND json_extract(rows.body, '$.lifecycle') IN ('active', 'withdrawn', 'retired')"""))
    return dict(cursor=cursor, repo=repo, rows=rows, files=files, lifecycles=lifecycles,
                # A teammate's pull request goes once this CLI has read it from GitHub.
                pulls=[p for p in store.pulls() if p["base"]]), links, missing


def sync(rt) -> SyncResult:
    store = rt.store
    if store.destination == "local":
        return SyncResult(0, 0, ())
    count = 0
    try:
        payload, links, missing = _batch(rt)
        sent = [row["item"]["id"] for row in payload["rows"]]
        count = len(sent)
        result = _exchange(store.destination, payload)
        position = result["cursor"]
        accepted = result["accepted"]
        if type(position) is not int or position < payload["cursor"] or not isinstance(accepted, list) or not set(accepted) <= set(sent):
            raise ValueError("invalid acknowledgement")
        received = [Item.from_json(json.dumps(raw)) for raw in result["items"]]
        if isinstance(result.get("words"), dict):
            store.save_team_words(result["words"])
        for number in result.get("open", []):  # looked up on GitHub at this checkout's next context or review
            store.save_pull(number)
        local = {key for key, _, _ in store.publications()}
        heads = result.get("heads") if isinstance(result.get("heads"), dict) else {}
        for item in received:
            if item.kind in ("finding", "review", "connection"):
                continue  # Another developer's review rounds stay on the console.
            if item.id in local and item.kind in _GROUPS["learnings"]:
                if item.lifecycle in ("active", "withdrawn", "retired"):
                    store.transition([item.id], item.lifecycle)
            else:
                store.receive([item], item.origin, heads)
        done = set(accepted) - missing
        store.acknowledge(position, [(key, links[key][0]) for key in done])
        warnings = ("Proof missing or changed. Restore the approved files before syncing.",) if missing else ()
        return SyncResult(len(done), count - len(done), warnings)
    except signin.ConsoleError as exc:
        return SyncResult(0, count, (str(exc),))
    except Exception:
        # A transport exception may contain credentials. Never echo it or interrupt review.
        return SyncResult(0, count, ("Console sync incomplete. Check sign-in and retry with codecop sync now.",))


def main(argv) -> int:
    parser = argparse.ArgumentParser(prog="codecop sync")
    commands = parser.add_subparsers(dest="action", required=True)
    connect = commands.add_parser("connect")
    connect.add_argument("project", help="organization/project")
    share = commands.add_parser("share", help="Choose learnings (including facts) and testing records.")
    for cmd in (connect, share):
        for group in _GROUPS:
            cmd.add_argument("--" + group, action=argparse.BooleanOptionalAction)
    commands.add_parser("disconnect")
    commands.add_parser("status")
    commands.add_parser("now")
    args = parser.parse_args(argv)
    root = home.checkout()
    project = home.repository(root)
    if args.action == "disconnect":
        home.save_destination(project, "local")
        print("Local only from here. What was saved while connected stays with that project's record. Done for this change.")
        return 0
    if args.action == "connect" and Path(project).is_absolute():  # keyed by its folder: it could never sync
        print("Set a Git remote first (git remote add origin URL), then connect. Nothing changed.")
        return 1
    if args.action == "connect":
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.project) or set(args.project.split("/")) & {".", ".."}:
            parser.error("expected organization/project")
        org, slug = args.project.split("/")
        dest = f"{signin.server()}/api/v1/orgs/{org}/projects/{slug}/memory"
    else:
        dest = home.destination(project)
    if dest == "local" and args.action != "status":
        print("Local only. Run codecop sync connect ORGANIZATION/PROJECT.")
        return 1
    rounds = []
    if args.action in ("connect", "share"):
        store = home.Store(home.state_dir(), project, dest)
        if args.action == "connect" and home.Store.path_for(home.state_dir(), project).exists():
            # What the repository did local-only moves into the store it connects to (opened first: current tables).
            try:
                # Proof files live per destination: copy the local ones along, so carried proof can still be sent.
                old = home.state_dir() / home.digest((project, "local")) / "blobs"
                if old.is_dir():
                    shutil.copytree(old, home.state_dir() / home.digest((project, dest)) / "blobs", dirs_exist_ok=True)
                local = home.Store(home.state_dir(), project)
                with local._db() as db:  # the finished local rounds: their texts go with them (round_preview)
                    found = [r for r, in db.execute("SELECT DISTINCT run FROM rows WHERE json_extract(body,'$.data.type')='Review'")]
                store.carry(local.path)
                rounds = found
            except Exception:
                print("Local history not moved; it stays local. Run codecop sync connect again to retry.")
        changes = {k: getattr(args, k) for k in _GROUPS if getattr(args, k) is not None}
        store.save_sharing(replace(store.sharing(), **changes))
        home.save_destination(project, dest)
    rt = home.open(root)
    for run_id in rounds:
        if rt.store.handout(run_id):  # a round stored without its hand-out has no texts to build
            rt.store.queue(round_preview(rt, rt.store.run(run_id)))
    if args.action in ("connect", "now"):
        if rt.store.sharing().testing:
            rt.store.update_settings(rt)
        result = sync(rt)
        if result.errors:
            print(result.errors[0])
            return 1
        print(f"Sent {result.sent} record{'s' * (result.sent != 1)} to the console.")
    if args.action != "now":
        sharing = rt.store.sharing()
        print(dest, *(f"{k}={'on' if dest != 'local' and getattr(sharing, k) else 'off'}" for k in _GROUPS))
        if page := console_page(dest):
            print("Console page:", page)
    if args.action == "status":
        home.status(rt)
    else:
        print("done for this change")
    return 0
