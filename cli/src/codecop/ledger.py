"""The coverage ledger: what earlier scans of this repository read and judged, per file, carried while the file is unchanged.

One scan's budget cannot read a large repository (thousands of server files); each scan used to start over. The ledger
keeps, per server file keyed by its path and the hash of its text:

  read     a code pass (database hunt, general hunt, checklist, the reading passes after them) opened it, at which commit;
  sites    its statements that were judged (coverage.repository's site rows: state, measured, basis), at which commit;
  leads    the hunts' leads, each with the files it cites and their digest (proofdeps.digest), and its last state.

A later scan of the same repository (another commit, another out dir) takes from it only what still holds: a file whose
text changed, or that is gone, loses its entry and is read again; an unchanged file counts as read ("carried") and is
left out of the reading plan (huntplan), the reading passes after it (readmore) and the size plan's area steps (an area
whose plan files are all carried is done), so the budget goes to the next unread areas and the changed files first.
Coverage is reported cumulatively: this scan's figures and the carried ones, apart (summary, line).

Carried leads are not asked, proved or reviewed again (no money is spent on them): they are listed as carried, with the
commit they were found at and their last state, in the coverage (`ledger.leads`), never mixed into this scan's leads.

Where: CodeCop's state dir for the repository (statedir.file), beside the confirmed budget (budget.CONSENT_FILE), never
inside the repository unless `[ledger] dir` says so (a relative dir is the repository's: `dir = ".codecop"`). A ledger an
earlier version wrote to `<repo>/.codecop/` is read while the state dir has none, and never written or deleted.
Safe: a missing, unreadable, corrupted or other-version ledger is ignored (read as empty) and replaced on the next write;
a write is atomic (a temporary file, then a rename) and never fails a scan. Only a whole-repository or area scan uses
it (a pull request's scope reads its own change). Recorded only when the out dir's commit is the repository's HEAD, so
the hash kept is the hash of what was read. Settings: `[ledger]` (SETTINGS). No network, no agent, no repository code.
"""

from __future__ import annotations

import contextvars
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import statedir

FILE = "coverage_ledger.json"
KIND = "codecop.coverage_ledger"
SCHEMA_VERSION = 1
SETTINGS = {
    "on": True,             # false: every scan starts over, as before
    "dir": "",              # "": CodeCop's state dir for the repository; relative: inside the repository (an opt-in)
    "scans_kept": 100,      # the scans' history kept in the ledger (counts only)
    "leads_listed": 50,     # carried leads listed in the coverage object (all are counted)
}
PASSES = ("hunt", "general", "checklist")
# set while a command only looks at coverage (`codecop census --compare`): the ledger is read, never written
READ_ONLY = contextvars.ContextVar("codecop_ledger_read_only", default=False)
_CACHE: dict = {}


def settings_of(config: dict | None) -> dict:
    return {**SETTINGS, **((config or {}).get("ledger") or {})}


def _config(root: Path | None) -> dict:
    if root is None:
        return {}
    try:
        from .cli import load_config
        return load_config(Path(root)) or {}
    except Exception:       # noqa: BLE001
        return {}


def path_of(root: Path, st: dict | None = None) -> Path:
    d = str((st or {}).get("dir") or "")
    if not d:
        return statedir.file(root, FILE)
    p = Path(d).expanduser()
    return (p if p.is_absolute() else Path(root) / p) / FILE


def _read_path(root: Path, st: dict | None = None) -> Path:
    """Where the ledger is read: its own path, or while that has none, where an earlier version wrote it (read only)."""
    p = path_of(root, st)
    if p.exists() or (st or {}).get("dir"):
        return p
    old = statedir.legacy_file(root, FILE)
    return old if old.is_file() else p


def empty() -> dict:
    return {"schema_version": SCHEMA_VERSION, "kind": KIND, "files": {}, "leads": [], "scans": []}


def valid(doc) -> bool:
    """A ledger this version reads: anything else (corrupted, another version, another shape) is ignored."""
    if not isinstance(doc, dict) or doc.get("kind") != KIND or doc.get("schema_version") != SCHEMA_VERSION:
        return False
    files, leads = doc.get("files"), doc.get("leads")
    return isinstance(files, dict) and all(isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("sha"), str)
                                           for k, v in files.items()) and isinstance(leads, list) \
        and all(isinstance(x, dict) for x in leads) and isinstance(doc.get("scans", []), list)


def load(root: Path, st: dict | None = None) -> dict:
    """The ledger, or an empty one (missing, unreadable or not valid). Never raises."""
    try:
        doc = json.loads(_read_path(root, st).read_text())
    except (OSError, ValueError):
        return empty()
    return doc if valid(doc) else empty()


def _other_version(root: Path, st: dict | None = None) -> bool:
    try:
        doc = json.loads(_read_path(root, st).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("kind") == KIND and doc.get("schema_version") != SCHEMA_VERSION


def save(root: Path, doc: dict, st: dict | None = None) -> bool:
    """Atomic write (temporary file, rename). False when it could not be written; the scan goes on."""
    if READ_ONLY.get():
        return False
    p = path_of(root, st)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
        os.replace(tmp, p)
        _CACHE.clear()
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def _hash(root: Path, rel: str) -> str:
    from .proofdeps import file_hash
    return file_hash(Path(root), rel)


def _stat(root: Path, rel: str) -> tuple:
    try:
        x = (Path(root) / rel).stat()
        return rel, x.st_mtime_ns, x.st_size
    except OSError:
        return rel, 0, -1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _root_of(out_dir: Path, root: Path | None) -> Path | None:
    if root is not None:
        return Path(root) if Path(root).is_dir() else None
    try:
        r = (json.loads((Path(out_dir) / "inventory.json").read_text()).get("repo") or {}).get("root") or ""
    except (OSError, ValueError, AttributeError):
        return None
    return Path(r) if r and Path(r).is_dir() else None


def applies(out_dir: Path, root: Path | None = None) -> tuple[Path, dict] | None:
    """(root, settings) when this out dir's scan uses the ledger: on, the repository on this machine, not a pull
    request's scope."""
    root = _root_of(out_dir, root)
    if root is None:
        return None
    st = settings_of(_config(root))
    if not st.get("on"):
        return None
    try:
        from . import huntscope
        if huntscope.load(Path(out_dir)) is not None:
            return None
    except Exception:       # noqa: BLE001
        return None
    return root, st


# ---- what still holds ------------------------------------------------------------------------------------------------

def carried(out_dir: Path, root: Path | None = None) -> dict:
    """What the ledger carries into this scan: {read: files read before and unchanged, sites: {file: {key: rec}} judged
    before in unchanged files, leads: leads whose cited files are unchanged, changed: files in the ledger whose text
    changed or that are gone, on: the ledger applies}. Cached per ledger file and repository (hashing is per file)."""
    got = applies(out_dir, root)
    if got is None:
        return {"on": False, "read": set(), "sites": {}, "leads": [], "changed": set()}
    root, st = got
    doc = load(root, st)
    # cached while neither the ledger nor any file it names changed (a stat each: cheaper than hashing every file)
    names = set(doc["files"]) | {f for ld in doc["leads"] for f in ld.get("files") or [] if isinstance(f, str)}
    stamp = (str(_read_path(root, st)), str(root), _stat(_read_path(root, st).parent, FILE), tuple(_stat(root, f) for f in sorted(names)))
    if stamp in _CACHE:
        return _CACHE[stamp]
    read, sites, changed = set(), {}, set()
    for rel, e in doc["files"].items():
        if _hash(root, rel) != e["sha"]:
            changed.add(rel)
            continue
        if e.get("read"):
            read.add(rel)
        if isinstance(e.get("sites"), dict) and e["sites"]:
            sites[rel] = e["sites"]
    from .proofdeps import digest
    leads = [ld for ld in doc["leads"] if isinstance(ld.get("files"), list) and ld.get("deps")
             and digest(root, ld["files"]) == ld["deps"]]
    out = {"on": True, "read": read, "sites": sites, "leads": leads, "changed": changed}
    _CACHE.clear()
    _CACHE[stamp] = out
    return out


def read_files(out_dir: Path, root: Path | None = None) -> set[str]:
    """The files earlier scans read whose text did not change since (empty when the ledger does not apply)."""
    try:
        return set(carried(out_dir, root)["read"])
    except Exception:       # noqa: BLE001 -- a ledger problem never stops a scan
        return set()


def changed_files(out_dir: Path, root: Path | None = None) -> set[str]:
    try:
        return set(carried(out_dir, root)["changed"])
    except Exception:       # noqa: BLE001
        return set()


def done_steps(out_dir: Path, root: Path | None, inventory: dict, areas: list[dict]) -> set[str]:
    """The size plan's area steps every plan file of which earlier scans read, unchanged since: done, not paid again."""
    try:
        return _done_steps(out_dir, root, inventory, areas)
    except Exception:       # noqa: BLE001 -- a ledger problem never stops a scan
        return set()


def _done_steps(out_dir: Path, root: Path | None, inventory: dict, areas: list[dict]) -> set[str]:
    read = read_files(out_dir, root)
    got = applies(out_dir, root)
    if not read or got is None:
        return set()
    was = load(got[0], got[1]).get("areas") or {}
    from . import huntplan
    ranked = huntplan.entries(inventory)
    out = set()
    for a in areas:
        if a.get("path") not in was:
            continue        # not finished by an earlier scan (its reading alone is not the step: reviews, proofs)
        files = {r["file"] for r in huntplan.plan(inventory, set(a["keys"]), ranked)}
        if files and files <= read:
            out.add(f"area-{a['n']}")
    return out


def unread_plan_files(out_dir: Path, inventory: dict, areas: list[dict]) -> dict:
    """area n -> its plan files no earlier scan read (or read and changed since); empty when nothing is carried, so the
    size plan prices an area's reading at what is left of it."""
    try:
        return _unread_plan_files(out_dir, inventory, areas)
    except Exception:       # noqa: BLE001
        return {}


def _unread_plan_files(out_dir: Path, inventory: dict, areas: list[dict]) -> dict:
    from . import huntplan
    read = read_files(out_dir)
    if read:        # the reads of this out dir's own passes are this scan's, not an earlier one's: priced as before
        read -= set().union(*huntplan.pass_reads(Path(out_dir)).values()) if huntplan.pass_reads(Path(out_dir)) else set()
    if not read:
        return {}
    ranked = huntplan.entries(inventory)
    return {a["n"]: sum(1 for r in huntplan.plan(inventory, set(a["keys"]), ranked) if r["file"] not in read) for a in areas}


def mark_areas(out_dir: Path, root: Path | None, plan: dict | None) -> None:
    """The size plan's areas done in this scan (sizeplan.states: read, reviewed, proved) into the ledger, by path: a later
    scan takes one as done while every plan file of it is unchanged (done_steps)."""
    got = applies(out_dir, root)
    if got is None or not plan or not _same_commit(out_dir, got[0]):
        return
    done = {s.get("area"): s for s in plan.get("steps") or [] if s.get("key") != "wins" and s.get("state") == "done" and s.get("area")}
    doc = load(got[0], got[1])
    if not doc["files"] or not done or _other_version(got[0], got[1]):
        return
    areas = dict(doc.get("areas") or {}) if isinstance(doc.get("areas"), dict) else {}
    new = {p: {"at": _now()} for p in done if p not in areas}
    if new:
        doc["areas"] = {**areas, **new}
        save(got[0], doc, got[1])


def site_key(row: dict) -> str:
    """A judged statement's key inside its file: its line (the file's hash is unchanged, so its line is too) and its
    site id (discovery's fingerprint of its SQL, file and function)."""
    return f"{row.get('line')}:{row.get('id') or ''}"


# ---- recording a scan ------------------------------------------------------------------------------------------------

def _head(root: Path) -> str | None:
    """The repository's HEAD commit, '' when it is not a git checkout, None when git cannot say."""
    if not (Path(root) / ".git").exists():
        return ""
    try:
        p = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def _same_commit(out_dir: Path, root: Path, commit: str | None = None) -> bool:
    if commit is None:
        try:
            commit = str((json.loads((Path(out_dir) / "inventory.json").read_text()).get("repo") or {}).get("commit") or "")
        except (OSError, ValueError, AttributeError):
            return False
    head = _head(root)
    return head is not None and not (head and commit and head != commit)


def _lead_state(ld: dict) -> str:
    o = ld.get("outcome") if isinstance(ld.get("outcome"), dict) else {}
    if o.get("state") and o.get("state") != "not_judged":
        return str(o["state"])
    lk = ld.get("likely") if isinstance(ld.get("likely"), dict) else {}
    if lk.get("verdict") and lk.get("verdict") != "not_reviewed":
        return f"likely:{lk['verdict']}"
    return "lead"


def _pass_of(ld: dict) -> str:
    i = str(ld.get("id") or "")
    return "general" if i.startswith("G") else "checklist" if i.startswith("K") else "hunt"


def _at(ld: dict) -> str:
    return str(ld.get("act_at") or ld.get("write_at") or ld.get("read_at") or ld.get("function_at") or ld.get("entry_point") or "")


def record(out_dir: Path, root: Path | None, rows: list[dict], reads: dict[str, dict], inventory: dict) -> dict | None:
    """After a scan (its coverage computed): this scan's reads, judged statements and leads into the ledger, merged with
    what still holds of the earlier ones. `reads`: coverage_checked.hunt_reads (the carried pseudo-pass left out).
    Returns the ledger written, or None (not applied, another commit than HEAD, or not writable)."""
    got = applies(out_dir, root)
    if got is None:
        return None
    root, st = got
    commit = str((inventory.get("repo") or {}).get("commit") or "")
    if not _same_commit(out_dir, root, commit):
        return None     # the out dir is of another commit than the files on disk: their hashes are not what was read
    c12 = commit[:12]
    if _other_version(root, st):
        return None     # another CLI's ledger (a newer version): read as empty, never overwritten
    old = load(root, st)
    files: dict[str, dict] = {}
    hashes: dict[str, str] = {}

    def h(rel: str) -> str:
        if rel not in hashes:
            hashes[rel] = _hash(root, rel)
        return hashes[rel]
    changed = set()
    for rel, e in old["files"].items():      # what still holds: unchanged files only
        if h(rel) == e["sha"]:
            files[rel] = e
        else:
            changed.add(rel)

    def entry(rel: str) -> dict | None:
        sha = h(rel)
        if sha == "missing":
            return None
        e = files.get(rel)
        if e is None or e.get("sha") != sha:
            e = files[rel] = {"sha": sha}
        return e
    read_now = set()
    for key, r in reads.items():
        if key == "carried" or not r.get("ran"):
            continue
        for rel in r.get("files") or ():
            e = entry(rel)
            if e is None:
                continue
            read_now.add(rel)
            got_r = e.get("read") or {}
            e["read"] = {"commit": c12, "passes": sorted(set(got_r.get("passes") or []) | {key})
                         if got_r.get("commit") == c12 else [key]}
    judged_now = 0
    for row in rows:
        rel = row.get("file")
        if not rel or not row.get("id") or row.get("state") in (None, "not_judged"):
            continue
        e = entry(str(rel))
        if e is None:
            continue
        judged_now += 1
        e.setdefault("sites", {})[site_key(row)] = {"state": row["state"], "measured": bool(row.get("measured")),
                                                     "basis": row.get("basis") or "", "commit": c12}
    from . import hunt
    from .proofdeps import digest, lead_files
    leads = [ld for ld in old["leads"] if isinstance(ld.get("files"), list) and ld.get("deps") and digest(root, ld["files"]) == ld["deps"]]
    seen = {(ld.get("pass"), ld.get("at")) for ld in leads}
    try:
        mine = (hunt.view(out_dir) or {}).get("leads") or []     # the leads with what became of each (proof, review)
    except Exception:       # noqa: BLE001
        mine = (hunt.load(out_dir) or {}).get("leads") or []
    for ld in mine:
        fs = lead_files(ld)
        at = _at(ld)
        kind = _pass_of(ld)
        if not fs or not at:
            continue
        first = next((x.get("commit") for x in leads if (x.get("pass"), x.get("at")) == (kind, at)), None)
        rec = {"pass": kind, "id": ld.get("id"), "at": at, "title": str(ld.get("title") or "")[:200], "files": fs,
               "deps": digest(root, fs), "state": _lead_state(ld), "commit": first or str(ld.get("kept_from") or "")[:12] or c12}
        if (kind, at) in seen:
            leads = [x for x in leads if (x.get("pass"), x.get("at")) != (kind, at)]
        seen.add((kind, at))
        leads.append(rec)
    # the files whose text differed from the ledger when this commit was first recorded: once recorded they hold the new
    # hash, so a second record of the same commit (another engine, `codecop coverage`) keeps the first one's list
    same = next((s for s in old.get("scans") or [] if isinstance(s, dict) and s.get("commit") == c12), None) or {}
    changed |= {str(x) for x in same.get("changed") or [] if isinstance(x, str)}
    scans = [s for s in old.get("scans") or [] if isinstance(s, dict) and s.get("commit") != c12]
    scans.append({"commit": c12, "at": _now(), "read": len(read_now), "judged": judged_now, "changed": sorted(changed)})
    doc = {"schema_version": SCHEMA_VERSION, "kind": KIND, "updated_at": _now(), "files": dict(sorted(files.items())),
           "areas": old.get("areas") if isinstance(old.get("areas"), dict) else {}, "leads": leads, "scans": scans[-max(int(st.get("scans_kept") or 1), 1):]}
    return doc if save(root, doc, st) else None


# ---- the cumulative figures ------------------------------------------------------------------------------------------

def summary(out_dir: Path, root: Path | None, rows: list[dict], reads: dict[str, dict], server: set[str] | None,
            plan: dict | None) -> dict | None:
    """This scan's figures and the carried ones, apart: statements judged, server files read, areas left, leads carried
    (after `record`: the carried are what earlier scans hold beyond this one). None when the ledger does not apply."""
    c = carried(out_dir, root)
    if not c.get("on"):
        return None
    st = settings_of(_config(_root_of(out_dir, root)))
    total = len(rows)
    now = carried_n = 0
    for r in rows:
        if not r.get("id"):
            continue
        if r.get("state") not in (None, "not_judged"):
            now += 1
        elif site_key(r) in (c["sites"].get(str(r.get("file") or "")) or {}):
            carried_n += 1
    read_now = set().union(*(set(v.get("files") or ()) for k, v in reads.items() if k != "carried" and v.get("ran"))) if reads else set()
    files_total = len(server) if server is not None else None
    in_scope = (lambda f: f in server) if server is not None else (lambda f: True)
    rn = sum(1 for f in read_now if in_scope(f))
    rc = sum(1 for f in c["read"] if in_scope(f) and f not in read_now)
    areas = [s for s in (plan or {}).get("steps") or [] if s.get("key") != "wins"]
    left = sum(1 for s in areas if s.get("state") != "done") if (plan or {}).get("size") == "large" else None
    here = {(_pass_of(ld), _at(ld)) for ld in _hunt_leads(out_dir)}
    leads = [ld for ld in c["leads"] if (ld.get("pass"), ld.get("at")) not in here]
    cap = max(int(st.get("leads_listed") or 0), 0)
    return {"statements": {"total": total, "judged": now + carried_n, "this_scan": now, "carried": carried_n},
            "code": {"total": files_total, "read": rn + rc, "this_scan": rn, "carried": rc},
            "changed": len(set(c["changed"]) | recorded_changed(out_dir, root)), "areas_left": left, "areas": len(areas) if left is not None else None,
            "leads": {"carried": len(leads), "listed": [{k: ld.get(k) for k in ("pass", "id", "at", "title", "state", "commit")}
                                                        for ld in leads[:cap]]}}


def recorded_changed(out_dir: Path, root: Path | None = None) -> set[str]:
    """The files whose hash differed from the ledger when this out dir's commit was recorded (record's scan entry): after
    `record` they hold the new hash, so `carried` no longer sees them as changed."""
    got = applies(out_dir, root)
    if got is None:
        return set()
    try:
        commit = str((json.loads((Path(out_dir) / "inventory.json").read_text()).get("repo") or {}).get("commit") or "")[:12]
    except (OSError, ValueError, AttributeError):
        return set()
    for sc in load(got[0], got[1]).get("scans") or []:
        if isinstance(sc, dict) and sc.get("commit") == commit:
            return {str(x) for x in sc.get("changed") or [] if isinstance(x, str)}
    return set()


def _hunt_leads(out_dir: Path) -> list[dict]:
    from . import hunt
    return list((hunt.load(out_dir) or {}).get("leads") or [])


def line(s: dict | None) -> str:
    """One compact line: cumulative over the scans of this repository, this scan's and the carried apart."""
    if not s:
        return ""
    st, cd = s["statements"], s["code"]
    files = (f"{cd['read']:,} of {cd['total']:,} server files read" if cd.get("total") is not None else f"{cd['read']:,} server files read")
    out = (f"Cumulative  {st['judged']:,} of {st['total']:,} statements judged ({st['this_scan']:,} this scan, {st['carried']:,} carried "
           f"from earlier scans of unchanged files) · {files} ({cd['this_scan']:,} this scan, {cd['carried']:,} carried)")
    if s.get("areas_left") is not None:
        out += f" · {s['areas_left']:,} of {s['areas']:,} areas left"
    if s["leads"]["carried"]:
        out += f" · {s['leads']['carried']:,} leads carried"
    if s.get("changed"):
        out += f" · {s['changed']:,} changed since, read again"
    return out


def detail_lines(s: dict | None) -> list[str]:
    """`codecop coverage --detail`: the carried leads, marked as carried with the commit they were found at."""
    if not s or not s["leads"]["listed"]:
        return []
    out = [f"Carried leads ({s['leads']['carried']:,}; found by earlier scans in files unchanged since; not asked, proved or reviewed again)"]
    for ld in s["leads"]["listed"]:
        out.append(f"  carried {ld.get('id')} [{ld.get('pass')}] {ld.get('at')}: {str(ld.get('title') or '')[:100]} "
                   f"({ld.get('state')}, at {ld.get('commit')})")
    return out
