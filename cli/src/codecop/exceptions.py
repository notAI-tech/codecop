"""Security exceptions: something left insecure on purpose (sign-in skipped on a route, a verification turned off, a
default credential the app really runs with, an open origin), written down where reviewers and the next agent see it.
Not a scanner. docs/learnings.md, "Security exceptions".

An exception is an ordinary learning of kind `exception` (learnings.py; written with MCP `note {kind: "exception", what,
path, line, why, until, topic}`), stored and synced like every other note. Its value: {"exception": {what, path, line,
why, until, topic, accepted_by, confirmed_at?, line_sha?}} (proofs/rules.clean_exception). An agent's reads "recorded by
the agent, not yet confirmed" until a person confirms it on the console's Knowledge page (or `codecop learn accept`).

    exceptions_for(root, paths=None, topic=None)   the active exceptions whose cited line is in these files or folders
    covering(excs, path, line)                     the one that covers a line, or None
    context_lines(root, files)                     `context`'s "Known here" lines, at most 3, confirmed first
    change_part(root, ch)                          what the pull-request comment says about the change's exceptions

Each exception read: {id, what, path, line, cited_line, why, until, topic, accepted_by, confirmed (bool), state (words),
stale (bool), stale_why, past_date (bool), basis, by, created, from ("here" or "console")}. `line` follows the cited
line when it moved in its file; Stale when it is nowhere in the file any more; Past its date when `until` is a date that
has passed. Neither deletes anything.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from .proofs import rules

CONTEXT_MOST = 3
NEAR = 3        # lines between a reader's hit and the line an exception cites that still count as the same place


def line_sha(text: str) -> str:
    from .proofs.store import line_sha as sha
    return sha(text)


def _lines(root: Path | None, path: str) -> list[str] | None:
    if root is None:
        return None
    try:
        return (Path(root) / path).read_text(errors="replace").splitlines()
    except OSError:
        return None


def where_now(root: Path | None, ex: dict) -> tuple[int, str]:
    """(the line the exception's cited line is on now, why it is stale or ""). The cited line is found by its hash: a
    moved line still stands; a file gone or a line changed is stale. Without a hash (written on the console) the line
    number stands as given."""
    lines = _lines(root, ex["path"])
    if root is not None and lines is None:
        return ex["line"], f"{ex['path']} is gone"
    sha = ex.get("line_sha") or ""
    if not sha or lines is None:
        return ex["line"], ""
    n = ex["line"]
    if 0 < n <= len(lines) and line_sha(lines[n - 1]) == sha:
        return n, ""
    near = [i for i, t in enumerate(lines, 1) if line_sha(t) == sha]
    if near:
        return min(near, key=lambda i: abs(i - n)), ""
    return n, f"the line it cites ({ex['path']}:{n}) changed"


def line_changed(root: Path | None, e: dict) -> str:
    """Why a stored exception note is stale now, or "" (learnings upkeep)."""
    v = rules.clean_exception(e.get("value"))
    if v is None:
        return ""
    return where_now(root, v["exception"])[1]


def sha_at(root: Path | None, path: str, line: int) -> str:
    """The hash of the cited line, "" when the file or line is not there."""
    lines = _lines(root, path)
    return line_sha(lines[line - 1]) if lines and 0 < line <= len(lines) else ""


def view(e: dict, root: Path | None = None, today: str | None = None) -> dict | None:
    """One stored note as an exception read now, or None when it is not one."""
    v = rules.clean_exception(e.get("value"))
    if v is None or e.get("kind") != "exception":
        return None
    ex = v["exception"]
    line, stale_why = where_now(root, ex)
    if not stale_why and e.get("status") == "stale":
        stale_why = str(e.get("stale_why") or "marked stale")
    today = today or date.today().isoformat()
    basis = str(e.get("basis") or "")
    return {"id": e.get("id") or "", "what": ex["what"], "path": ex["path"], "line": line, "cited_line": ex["line"], "why": ex["why"],
            "until": ex.get("until") or "", "topic": ex["topic"], "accepted_by": ex.get("accepted_by") or "",
            "confirmed": rules.exception_confirmed(ex, basis), "state": rules.exception_state(ex, basis),
            "stale": bool(stale_why), "stale_why": stale_why, "past_date": rules.past_its_date(ex, today),
            "basis": basis, "by": str(e.get("by") or ""), "created": str(e.get("created") or ""), "from": e.get("from") or "here",
            **({"line_sha": ex["line_sha"]} if ex.get("line_sha") else {})}


def _key(x: dict) -> tuple:
    return x["path"], " ".join(x["what"].lower().split())


def _stored(root: Path, out: Path | None) -> list[dict]:
    """The notes of kind exception in the repository's store as CodeCop reads it: its state dir (where `note` writes when
    there is no scan) with the checkout's committed notes read beside it; a hosted job's seeded store (CODECOP_LEARNINGS_DIR)."""
    from . import learnings as L, statedir
    try:
        st = L.Store(root, out if out is not None else statedir.out_dir(Path(root), migrate=False))
        st.load()
        return [e for e in st.entries() if e.get("kind") == "exception"]
    except Exception:       # noqa: BLE001 -- no store: nothing recorded
        return []


def _console(root: Path) -> list[dict]:
    """The console's exceptions of this repository's project when `codecop mcp` is connected to one (proofs/expectremote.py),
    retired ones too: a person's Dismiss there hides the same exception here."""
    try:
        from .proofs import expectremote
        con = expectremote.of(root)
        return con.exceptions() if con is not None else []
    except Exception:       # noqa: BLE001 -- the local ones stand
        return []


def exceptions_for(root: Path | str, paths=None, topic: str | None = None, *, out: Path | None = None, console: bool = True) -> list[dict]:
    """The active security exceptions whose cited line is in `paths` (files or folders, relative to `root`; None or []:
    every one), of `topic` when given (auth, verification, secret, origin, tenant, other). Confirmed first, then by path
    and line. Each has `confirmed: bool` (a person accepted it) and its state in words. A dismissed (retired) note is
    never returned; a stale one is, marked `stale`."""
    root = Path(root).resolve()
    today = date.today().isoformat()
    mine = [x for x in (view(e, root, today) for e in _stored(root, out) if e.get("status") != "retired") if x]
    if console:
        theirs = [(e, view({**e, "from": "console"}, root, today)) for e in _console(root)]
        gone = {_key(x) for e, x in theirs if x and e.get("status") == "retired"}
        live = {_key(x): x for e, x in theirs if x and e.get("status") != "retired"}
        merged = []
        for x in mine:
            k = _key(x)
            if k in gone:
                continue
            c = live.pop(k, None)
            # the console's copy wins when a person confirmed it there (the local one keeps the cited line's hash); else the
            # one written here, under the id the agent was given
            merged.append({**c, **({"line_sha": x["line_sha"]} if x.get("line_sha") and not c.get("line_sha") else {})}
                          if c is not None and c["confirmed"] and not x["confirmed"] else x)
        mine = merged + [x for x in live.values()]
    want = [str(p).strip().strip("/") for p in (paths or []) if str(p).strip()]
    want = [str(Path(p).resolve().relative_to(root)) if Path(p).is_absolute() and Path(p).resolve().is_relative_to(root) else p.removeprefix("./")
            for p in want]
    out_ = [x for x in mine if (not want or any(x["path"] == p or x["path"].startswith(p.rstrip("/") + "/") or p in ("", ".") for p in want))
            and (not topic or x["topic"] == topic)]
    out_.sort(key=lambda x: (not x["confirmed"], x["path"], x["line"]))
    return out_


def covering(excs: list[dict], path: str, line: int, near: int = NEAR) -> dict | None:
    """The exception that covers `path:line` (its cited line within `near` lines, after following a moved line), the
    confirmed one first; None when none does."""
    got = [x for x in excs if x["path"] == path and abs(int(x["line"]) - int(line)) <= near]
    got.sort(key=lambda x: (not x["confirmed"], abs(int(x["line"]) - int(line))))
    return got[0] if got else None


def marks(x: dict) -> str:
    """" · Stale: ..." and " · Past its date (until ...)" when they apply."""
    return ((f" · Stale: {x['stale_why']}" if x.get("stale") else "")
            + (f" · Past its date (until {x['until']})" if x.get("past_date") else ""))


def line_of(x: dict) -> str:
    """One exception for an agent: "`path:line`: what, on purpose: why (state)"."""
    return (f"`{x['path']}:{x['line']}`: {x['what'].rstrip('.')}, on purpose: {x['why'].rstrip('.')}"
            + (f", until {x['until']}" if x.get("until") else "") + f" ({x['state']})" + marks(x) + ".")


def context_lines(root: Path | str, files: list[str], most: int = CONTEXT_MOST, out: Path | None = None) -> list[str]:
    """`context`'s "Known here" lines for the folders being edited (a file's folder counts): at most `most`, confirmed first,
    then how many more."""
    folders = []
    for f in files or []:
        f = str(f).strip().removeprefix("./")
        p = Path(root) / f
        folders.append(f if (p.is_dir() or not p.suffix) else (str(Path(f).parent) if str(Path(f).parent) != "." else ""))
    got = exceptions_for(root, folders or None, out=out)
    exact = {str(f).strip().removeprefix("./") for f in files or []}
    got.sort(key=lambda x: (not x["confirmed"], x["path"] not in exact))       # confirmed first, then the files being edited
    lines = [f"Known here: {line_of(x)}" for x in got[:most]]
    if len(got) > most:
        lines.append(f"{len(got) - most} more security exception{'s' if len(got) - most != 1 else ''} here: the console's Knowledge page lists them.")
    return lines


def change_part(root: Path | str, ch: dict, out: Path | None = None) -> dict:
    """The change's security exceptions for the pull-request comment: {added: [{id, what, path, line, confirmed}],
    unconfirmed: n}. Added: in a file the change touches, citing a line the change adds or written since its base commit."""
    root = Path(root)
    files = {f["path"]: f for f in ch.get("files") or [] if f.get("status") != "deleted"}
    if not files:
        return {"added": [], "unconfirmed": 0}
    since = ""
    try:
        from .proofs import change as CH
        since = CH.git(root, "show", "-s", "--format=%cI", ch.get("base") or "HEAD", ok=True).strip()
    except Exception:       # noqa: BLE001 -- no base date: only the added lines count
        since = ""
    added = []
    for x in exceptions_for(root, sorted(files), out=out):
        f = files.get(x["path"]) or {}
        on_new = any(a <= x["line"] <= b for a, b in f.get("lines") or []) or f.get("status") == "added" or f.get("untracked")
        if on_new or (since and x["created"] and _after(x["created"], since)):
            added.append({k: x[k] for k in ("id", "what", "path", "line", "topic", "confirmed", "state")})
    return {"added": added, "unconfirmed": sum(1 for x in added if not x["confirmed"])}


def _after(stamp: str, since: str) -> bool:
    from datetime import datetime
    try:
        a = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        b = datetime.fromisoformat(since.replace("Z", "+00:00"))
        if a.tzinfo is None or b.tzinfo is None:
            return a.replace(tzinfo=None) >= b.replace(tzinfo=None)
        return a >= b
    except ValueError:
        return False
