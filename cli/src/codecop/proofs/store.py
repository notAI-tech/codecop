"""Proof and blocker records of one repository (schemas/proof.schema.json), kept in CodeCop's state dir, never in the
repository: <state>/repos/<repo>/prove/records.jsonl (one record a line, appended; the newest per item and state
stands) and prove/files/ (the recordings attached, by their sha256).

The rules every surface shares (the words, how a row is counted, which rows can fail the check, the answer forms, what
the agent says, the count lines) are in rules.py, which the server carries as a byte-identical copy. What is here needs
the checkout: writing records, and `fresh`, which reads the code lines a record cites again.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path

from .. import statedir
from . import rules
from .rules import (ASK_FIRST, BASES, BY, CODE_WHY, CONFIRMED, FIX_OR_ASK, FIXED_UNCHANGED, FOUND, FOUND_WORDS, GONE,  # noqa: F401
                    GONE_WHY, NOT_FROM_CHANGE, OUTCOMES, OWN_WORDS, REQUIRED_DEFAULT, REQUIRED_KINDS, NOT_REQUIRED, FIGURES_NOT_REQUIRED,
                    STANDINGS, STATUSES, TYPES, WEAK, WORDS, WORST_FIRST, agent_counts, agent_line, apply_required, asks, base_standing,
                    count_line, counts, done, fails, flag_fingerprint, item_words, left_accepted, not_checked, standing, status_of,
                    strip_line, strip_sentence, words_of)

SCHEMA_VERSION = rules.SCHEMA_VERSION
LAPSED = rules.BASE_MOVED


_HOME: Path | None = None           # a job's own folder for the records (ci.py), instead of the state dir
_PROFILE_OUT: Path | None = None    # ... and the out dir that holds the job's render profile


def use(home: Path | None, profile_out: Path | None = None) -> None:
    """Keep the records in `home` (a pull-request job's out dir) instead of the state dir; None: the state dir again."""
    global _HOME, _PROFILE_OUT
    _HOME = Path(home) if home is not None else None
    _PROFILE_OUT = Path(profile_out) if profile_out is not None else None


def folder(root: Path) -> Path:
    return _HOME if _HOME is not None else statedir.repo_dir(root) / "prove"


def profile_out(root: Path) -> Path:
    """The out dir whose stored render profile renders this repository's screens."""
    return _PROFILE_OUT if _PROFILE_OUT is not None else statedir.out_dir(root, migrate=False)


def _ready(root: Path) -> Path:
    d = folder(root)
    d.mkdir(parents=True, exist_ok=True)
    if _HOME is None:
        statedir._mark(d.parent, root)
    return d


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def line_sha(text: str) -> str:
    return hashlib.sha256(" ".join(str(text).split()).encode("utf-8", "replace")).hexdigest()[:16]


def load(root: Path) -> list[dict]:
    out = []
    try:
        with open(folder(root) / "records.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("item"):
                    out.append(rec)
    except OSError:
        pass
    return out


def for_review(records: list[dict], change: dict) -> list[dict]:
    """Scope proof evidence to the checkout inputs. Legacy listings retain the usual freshness rules."""
    if not change.get("review_key"):
        return records

    def matches(rec):
        if rec.get("type") != "proof":
            return True
        at = rec.get("at") or {}
        return (at.get("commit") == change["commit"] and at.get("base") == change["base"]
                and at.get("dirty") is change["dirty"]
                and (not change["dirty"] or at.get("review_key") == change["review_key"]))

    return [r for r in records if matches(r)]


def append(root: Path, rec: dict) -> dict:
    d = _ready(root)
    with open(d / "records.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def at_of(change: dict, item: dict, root: Path | None = None) -> dict:
    """Where a record was made: the commit on disk, whether the tree had uncommitted edits, the item's fingerprint, the
    base commit the change was read against, and (`asked`) the item's fingerprint when CodeCop first listed it."""
    out = {"commit": change.get("commit") or "", "dirty": bool(change.get("dirty")), "fingerprint": item.get("fingerprint") or ""}
    if change.get("dirty") and change.get("review_key"):
        out["review_key"] = change["review_key"]
    if change.get("base"):
        out["base"] = change["base"]
    asked = item.get("asked_fingerprint") or (asked_of(root, item, change.get("base") or "") if root is not None else "")
    if asked:
        out["asked"] = asked
    return out


def found_of(found: str | None, because: str | None) -> dict:
    """{found, because} checked, or {} when nothing was said (rules.found_of). Raises ValueError with the words to fix it."""
    return rules.found_of(found, because)


# ---- what CodeCop asked: the fingerprint of each item when it was first listed (asked.json beside the records) ---------

def _asked_file(root: Path) -> Path:
    return folder(root) / "asked.json"


def _asked_load(root: Path) -> dict:
    try:
        doc = json.loads(_asked_file(root).read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def remember(root: Path, items: list[dict], base: str, more: list[dict] | None = None, files: list[str] | None = None) -> None:
    """Keep the fingerprint each listed item (and each counted one in `more`: {id, fingerprint}) had the first time it was
    listed against this base. A new base starts afresh. Never raises.

    `files`: the change's files now. The first list keeps each one's hash: an item that first appears later in a file
    that has changed since (or that was not part of the change then) may be the agent's own edit, so its fingerprint
    now is not what CodeCop asked about; it is kept as unknown ("") and a `fixed` on it is never flagged."""
    try:
        doc = _asked_load(root)
        if doc.get("base") != base:
            doc = {"base": base, "first": now(), "items": {}, "slots": {}, **({"files": {p: _file_hash(root, p) for p in files}} if files is not None else {})}
        snap = doc.get("files")
        changed = False
        hashes: dict = {}

        def known(it: dict) -> bool:
            if not isinstance(snap, dict):       # a file kept before the snapshot: as before
                return True
            path = it.get("file") or str(it.get("where") or "").rsplit(":", 1)[0]
            if path not in snap:
                return False
            if path not in hashes:
                hashes[path] = _file_hash(root, path)
            return hashes[path] == snap[path]
        for it in list(items) + list(more or []):
            fp = it.get("fingerprint") or ""
            if not fp:
                continue
            new_id = bool(it.get("id")) and it["id"] not in doc["items"]
            new_slot = bool(it.get("slot")) and it["slot"] not in doc["slots"]
            if not (new_id or new_slot):
                continue
            fp = fp if known(it) else ""
            if new_id:
                doc["items"][it["id"]] = fp
                changed = True
            if new_slot:
                doc["slots"][it["slot"]] = fp
                changed = True
        if changed:
            _ready(root)
            _asked_file(root).write_text(json.dumps(doc))
    except OSError:
        pass


def _file_hash(root: Path, rel: str) -> str:
    try:
        return hashlib.sha256((Path(root) / rel).read_bytes()).hexdigest()[:20]
    except OSError:
        return ""


def asked_of(root: Path, item: dict, base: str) -> str:
    """The item's fingerprint when CodeCop first listed it against this base ("" when it never was, or when it first
    appeared after its file changed: remember)."""
    doc = _asked_load(root)
    if doc.get("base") != base:
        return ""
    items, slots = doc.get("items") or {}, doc.get("slots") or {}
    iid, slot = item.get("id") or "", item.get("slot") or ""
    if iid in items:
        return items[iid] or ""
    return slots.get(slot) or ""


def proof(root: Path, change: dict, item: dict, state: str, *, basis: str, by: str, outcome: str = "holds", evidence: dict | None = None,
          result: str = "", found: str | None = None, because: str | None = None) -> dict:
    if basis not in BASES or by not in BY or outcome not in OUTCOMES:
        raise ValueError("a proof's basis is shown, claimed or read; by is codecop, agent or person")
    if basis == "claimed" and by == "codecop" or basis != "claimed" and by != "codecop":
        raise ValueError("what CodeCop ran or read is basis shown or read by codecop; a recording someone else made is claimed")
    said = found_of(found, because)
    return append(root, {"schema_version": SCHEMA_VERSION, "type": "proof", "id": "prf_" + uuid.uuid4().hex[:12], "item": item["id"],
                         "slot": item.get("slot") or "", "kind": item["kind"], "where": item.get("where") or "", "state": state,
                         "basis": basis, "by": by, "outcome": outcome, "evidence": evidence or {}, "result": result[:600], **said,
                         "at": at_of(change, item, root), "when": now()})


def blocker(root: Path, change: dict, item: dict, state: str | None, reason: str, by: str, found: str | None = None,
            because: str | None = None) -> dict:
    said = found_of(found, because)
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise ValueError("a blocker needs its reason")
    if by not in BY:
        raise ValueError("by is codecop, agent or person")
    return append(root, {"schema_version": SCHEMA_VERSION, "type": "blocker", "id": "blk_" + uuid.uuid4().hex[:12], "item": item["id"],
                         "slot": item.get("slot") or "", "kind": item["kind"], "where": item.get("where") or "", "state": state,
                         "reason": reason[:2000], "by": by, **said, "at": at_of(change, item, root), "when": now()})


def approval(root: Path, change: dict, item: dict, state: str | None, reason: str, by: str, user_confirmed: bool = False,
             found: str | None = None, because: str | None = None) -> dict:
    """A row (or one state) approved instead of proven, with the reason. By a person; or by an agent that says its user
    confirmed it (CodeCop takes the agent's word). Never proof."""
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise ValueError("an approval needs its reason")
    if by not in ("agent", "person"):
        raise ValueError("an approval is a person's, or an agent's whose user confirmed it; CodeCop approves nothing")
    if by == "agent" and not user_confirmed:
        raise ValueError(ASK_FIRST)
    said = found_of(found, because)
    return append(root, {"schema_version": SCHEMA_VERSION, "type": "approval", "id": "apr_" + uuid.uuid4().hex[:12], "item": item["id"],
                         "slot": item.get("slot") or "", "kind": item["kind"], "where": item.get("where") or "", "state": state,
                         "reason": reason[:2000], "by": by, "user_confirmed": bool(user_confirmed), **said, "at": at_of(change, item, root),
                         "when": now()})


def said(root: Path, change: dict, item: dict, state: str | None, found: str, because: str | None, by: str) -> dict:
    """What the agent (or a person) says a row or one state led to, with no file: never proof, never a status."""
    got = found_of(found, because)
    if not got:
        raise ValueError(f"say what it led to: found is one of {', '.join(FOUND)}")
    if by not in ("agent", "person"):
        raise ValueError("what was found is said by the agent or a person; CodeCop's own runs are proof records")
    return append(root, {"schema_version": SCHEMA_VERSION, "type": "said", "id": "say_" + uuid.uuid4().hex[:12], "item": item["id"],
                         "slot": item.get("slot") or "", "kind": item["kind"], "where": item.get("where") or "", "state": state or None,
                         "by": by, **got, "at": at_of(change, item, root), "when": now()})


def attach(root: Path, path: Path, max_bytes: int, types: list[str]) -> dict:
    """A recording as evidence: checked (exists, a kind of file that is accepted, under the size setting), hashed and copied
    into the state dir beside the records. Nothing is uploaded anywhere."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise ValueError(f"no file at {p}")
    ext = p.suffix.lower()
    if ext not in types:
        raise ValueError(f"{p.name}: a recording is one of {', '.join(types)} ([prove] recording_types)")
    size = p.stat().st_size
    if size == 0:
        raise ValueError(f"{p.name} is empty")
    if size > max_bytes:
        raise ValueError(f"{p.name} is {size / 1e6:.1f} MB, over [prove] recording_max_mb = {max_bytes / 1e6:g}: record a shorter "
                         "clip, a smaller window or a lower frame rate")
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    d = _ready(root) / "files"
    d.mkdir(exist_ok=True)
    kept = d / f"{digest}{ext}"
    if not kept.exists():
        shutil.copyfile(p, kept)
    return {"path": str(p.resolve()), "sha256": digest, "bytes": size, "stored": str(kept)}


# ---- the checkout's part of the rules ----------------------------------------------------------------------------------

def fresh(rec: dict, item: dict, root: Path | None) -> tuple[bool, str]:
    """(still stands, why not). The item's fingerprint, then every code line the record cites (found anywhere in its file:
    a moved line still stands) and the attached file's kept copy."""
    if (rec.get("at") or {}).get("fingerprint") != (item.get("fingerprint") or ""):
        return False, "the item changed since it was recorded"
    ev = rec.get("evidence") or {}
    for ln in ev.get("lines") or []:
        if root is None or not ln.get("sha"):
            continue
        try:
            from .change import regular
            rel = str(ln.get("file") or "")
            if not regular(Path(root).resolve(), rel):
                return False, "the cited file is missing or linked"
            text = (Path(root) / rel).read_text(errors="replace")
        except OSError:
            return False, f"{ln.get('file')} is gone"
        if not any(line_sha(t) == ln["sha"] for t in text.splitlines()):
            return False, f"the line it cites in {ln.get('file')} changed"
    f = ev.get("file") or {}
    if f.get("stored") and not os.path.exists(f["stored"]):
        return False, "the attached file's copy is gone"
    return True, ""


def apply(items: list[dict], records: list[dict], root: Path | None, require_shown: bool = False, base: str | None = None) -> list[dict]:
    """rules.apply, with a proof standing only while the code lines it cites are what they were (fresh)."""
    return rules.apply(items, records, require_shown, base=base, fresh=lambda rec, it: fresh(rec, it, root))


def say_entry(rec: dict, item: dict) -> dict:
    """One "Agent says" entry of a record that carries `found` (rules.said_of)."""
    return rules.said_of(rec, item)


def own_says(records: list[dict], items: list[dict], base: str | None = None) -> list[dict]:
    """The says on items the list does not hold (a `path:symbol` the agent named): found on its own (rules.own_of)."""
    return rules.own_of(items, records, base)
