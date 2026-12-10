"""Blocking work on the event loop beyond the codec table: the glue between the two extractors (blocking.py for Python,
node_blocking.py for Node), the loop kind and the calls kind.

A site whose blocking call the calls kind can replay (a sleep, a child process, a synchronous HTTP call reached through a
helper) becomes its `blocking_in_async` site (calls/syncinasync.py) and is measured there as written against off the loop.
The rest (a database call, file work per item, a directory walk, a thread lock, waiting for threads, a heavy library) has
no stand-in: its time is the file's, the database's or the lock holder's. None is replayed. File work and a directory walk
are flagged with where the loop blocks and how the async function gets there. The rest (GOOD_PRACTICE: the database, a
lock, waiting for threads, a heavy library, a password hash, a parse, a fit) end "Good practice": moving the call off the
loop is right at any load, whatever the call costs; said as not replayed, never a fix and never a size question. File and
tree work stay flags: one small read is usually not worth a thread hop, and the size is the files'.
"""

from __future__ import annotations

from pathlib import Path

from .. import finding, outcome

SCENARIO = "loop_blocking"
FLAG = "loop.blocking_flag_only"
HEAVY = "loop_heavy"        # a heavy library's entry call measured in the exec container (heavy.py)
KEYS = ("through", "path", "sink", "idiom", "also", "callee")
_CAPS: dict = {}


def measured(c: dict, root, py_files: list[str]) -> dict:
    """A `cpu` site whose entry call the exec container replays (heavy.runnable) goes to the measurement instead of the
    flag: its call, library, size key and the pixel caps the code states. Any other candidate as it is."""
    from . import heavy
    if c.get("scenario") != SCENARIO or not heavy.runnable(c):
        return c
    sk = c["sink"]
    row = heavy.RUNNABLE[sk["name"]]
    k = (str(root), sk["file"])
    if k not in _CAPS:
        _CAPS[k] = heavy.pixel_caps(Path(root), py_files, sk["file"])
    return {**c, "scenario": HEAVY, "call": sk["name"], "lib": row["lib"], "size_key": row["key"], "code_limits": list(_CAPS[k])}


def all_sites(root, by_lang: dict, depth: int = 3, log=None) -> list[dict]:
    out: list[dict] = []
    py = list((by_lang or {}).get("python") or [])
    ts = list((by_lang or {}).get("typescript") or []) + list((by_lang or {}).get("javascript") or [])
    try:
        if py:
            from . import blocking
            out += blocking.python_sites(Path(root), py, depth)
    except Exception as e:      # noqa: BLE001 -- one language must not lose the others
        if log:
            log(f"loop: blocking-call extraction stopped for python ({type(e).__name__}: {e})")
    try:
        if ts:
            from . import node_blocking
            out += node_blocking.ts_sites(Path(root), ts, depth)
    except Exception as e:      # noqa: BLE001
        if log:
            log(f"loop: blocking-call extraction stopped for node ({type(e).__name__}: {e})")
    return out


def sites(ctx, kind: str, depth: int = 3) -> list[dict]:
    return [{k: v for k, v in s.items() if k != "kind"} for s in all_sites(ctx.root, ctx.by_lang, depth, ctx.say) if s["kind"] == kind]


GOOD_PRACTICE = {"db", "lock", "threads", "cpu", "hash", "parse", "compute"}


def good_words(fam: str) -> str:
    """The Good practice line of a blocking call that is not replayed."""
    what = {"db": "a database call", "lock": "a thread lock wait", "threads": "a wait for threads", "cpu": "heavy library work",
            "hash": "a password hash", "parse": "a document parse", "compute": "a numeric fit or model call"}.get(fam, "these calls")
    return f"keeps the event loop free while {what} {'run' if what == 'these calls' else 'runs'}; not replayed (its time depends on load); right at any load"


def is_site_finding(f: dict) -> bool:
    """A finding of this module: a flag, or a Good practice one (it carries where the loop blocks)."""
    o = (f.get("outcome") or {}) if isinstance(f, dict) else {}
    return o.get("reason") == FLAG or (o.get("reason") == "good_practice" and isinstance(f.get("loop"), dict) and "blocks_at" in f["loop"])


def aside(s: dict, st: dict) -> str:
    if s.get("scenario") != SCENARIO:
        return ""
    if s.get("family") == "file" and not s.get("in_loop") and not st.get("flag_single_file"):
        return "one file read or written, not per item (its size is not in the code)"
    if str((s.get("sink") or {}).get("name") or "").split(".")[-1] in ("rmtree", "rmSync") and not s.get("in_loop"):
        return "a directory removed once (runs when something is deleted: a rare path)"
    return ""


_PROGRAM: dict = {}


def not_shared(root, s: dict, gate: dict) -> str:
    """A flag with no entry point behind it. Python: in a file that starts itself (`if __name__ == "__main__"`, a
    shebang) the loop is that program's own, nothing else waits on it; elsewhere an `async def` is written to share a
    loop somebody runs, so it stays. Node: every function is on the loop, a server's or a command's alike, so without a
    traced entry point nothing is flagged, unless the file sits in a directory of request code (`routes/`, `api/`,
    `handlers/`, a `route.ts`)."""
    if s.get("scenario") != SCENARIO or gate.get("known"):
        return ""
    if s.get("family") == "hash":
        from ..calls.rules import request_path
        return "" if request_path(s.get("file")) else "a password hash not shown on a request path (no entry point traced)"
    if s.get("runtime") == "node":
        from ..calls.rules import request_path
        return "" if request_path(s.get("file")) else "not shown to share its event loop (no server, tool or worker entry point traced)"
    key = (str(root), s.get("file"))
    if key not in _PROGRAM:
        from ...discover.base import read_text
        src = read_text(Path(root) / str(s.get("file") or "")) or ""
        _PROGRAM[key] = "__main__" in src or src.startswith("#!")
    return "a program's own event loop (the file starts itself; no entry point reaches it)" if _PROGRAM[key] else ""


def _mods(c: dict):
    if c.get("runtime") == "node":
        from . import node_blocking as m
    else:
        from . import blocking as m
    return m


def calls_site(s: dict) -> dict | None:
    """The calls kind's `blocking_in_async` site for a blocking call it can replay, reached through a helper."""
    sk, t = s.get("sink") or {}, s.get("through") or {}
    name, fam = sk.get("name") or "", s.get("family")
    out = {k: s.get(k) for k in ("file", "line", "end_line", "language", "runtime", "symbol", "function", "code", "in_async", "in_function",
                                 "aside", "browser")}
    out.update(scenario="blocking_in_async", lib="", verb=name.split(".")[-1], also=s.get("also") or [],
               reached={"words": _mods(s).evidence_words(s), "sink": f"{sk.get('file')}:{sk.get('line')}", "fix": _mods(s).fix_words(s)})
    if t:
        out["helper"] = {"name": t.get("name"), "file": t.get("file"), "at": t.get("at")}
    if s.get("runtime") == "node":
        out["call"] = name
    elif fam == "sleep":
        out.update(call="time.sleep", sleep_s=sk.get("sleep_s"))
    elif fam == "process":
        out.update(call=name if name.startswith(("subprocess.run", "subprocess.call", "subprocess.check_", "os.system")) else "subprocess.Popen.communicate")
        if out["call"] == "subprocess.Popen.communicate":
            out["replay_as"] = "subprocess.run"
    elif fam == "http":
        lib = "httpx" if name.startswith("httpx") else "requests"
        verb = name.split(".")[-1]
        if name == "urllib.request.urlopen":
            out.update(call=name)
        elif sk.get("client"):         # a verb on a held client: replayed as the blocking request it makes
            verb = verb if verb in ("get", "post", "put", "delete", "patch", "head") else "get"
            out.update(call=f"{lib}.{verb}", lib=lib, verb=verb, replay_as=f"{lib}.{verb}")
        else:
            out.update(call=name, lib=lib, verb=verb)
    else:
        return None
    out["text"] = f"blocking_in_async:{out['call']}:{out.get('code')}"
    return out


def calls_sites(root, by_lang: dict, depth: int = 3, log=None) -> list[dict]:
    out = []
    for s in all_sites(root, by_lang, depth, log):
        if s["kind"] == "calls":
            got = calls_site(s)
            if got:
                out.append(got)
    return out


def flagged(kind: str, c: dict) -> dict:
    """The finding of a blocking call that is not replayed: flagged, with the evidence."""
    m = _mods(c)
    node = c.get("runtime") == "node"
    fam, t, sk = c.get("family"), c.get("through") or {}, c.get("sink") or {}
    words = m.FAMILY_WORDS.get(fam, "blocks")
    more = len(c.get("also") or [])
    fn = c.get("function") or "a function"
    what = f"{t['name']}()" if t else str(sk.get("name"))
    title = f"{what} {words} on the event loop in {'' if node else 'async '}{fn}" + (f" (and {more} more call{'s' if more != 1 else ''} in this file)" if more else "")
    g = c.get("gate") or {}
    if not g.get("known"):      # said as it is: no entry point was traced to it
        g = {**g, "basis": "no entry point traced: the file is in a directory of request code" if node else
             "no entry point traced: an async function of a module that does not start itself"}
    evid = m.evidence_words(c)
    fix = m.fix_words(c)
    why = {"db": "its time is the database's", "file": "its time grows with the files", "tree": "its time grows with the tree",
           "lock": "its time is however long another thread holds the lock", "threads": "its time is the threads' work",
           "cpu": "the library is not run here", "hash": "its cost factor is the code's", "parse": "its time grows with the document",
           "compute": "its time is the data's"}.get(fam, "its time is not in the code")
    short = f"{what} reaches {sk.get('name')} ({sk.get('file')}:{sk.get('line')})" if t else f"{sk.get('name')}"
    good = fam in GOOD_PRACTICE
    summary = (f"The event loop waits while this runs; other requests wait too: {short}"
               + (f"; {sk['note']}" if sk.get("note") else "") + f". {'Not replayed' if good else 'Not measured'} ({why}). Fix: {fix}")
    ev = {"family": fam, "blocks_at": f"{sk.get('file')}:{sk.get('line')}", "reached": evid[:300], "calls": 1 + more,
          "per_item": bool(c.get("in_loop")), "gate": (g.get("basis") or "")[:160], "shared_loop_known": bool(g.get("known"))}
    if good:        # right at any load; nothing replayed, so the claim is the code's (source: claimed)
        ev.update(replayed=False, good_practice={"words": good_words(fam)})
    o = outcome(kind, "not_judged", "good_practice" if good else FLAG, source="claimed", evidence=ev, next_step=fix[:200])
    if fam == "db" and not g.get("known"):
        # how the handler runs is not known (a sync handler may run it on a private loop in its own thread), and moving a
        # sync session or connection to another thread is not a fix: not shown
        o = outcome(kind, "nothing_to_gain", "loop.session_not_shared_loop", source="claimed", evidence=ev, next_step="none")
    info = {"call": sk.get("name"), "function": fn, "family": fam, "gate": g, "in_loop": c.get("in_loop"), "through": t or None,
            "code": str(c.get("code") or "")[:160],
            "path": c.get("path") or [], "blocks_at": {"file": sk.get("file"), "line": sk.get("line"), "code": sk.get("code")},
            "also": list(c.get("also") or []), "fix_words": fix, **({"runtime": "node"} if node else {})}
    return finding(kind, id=c["id"], title=title, site={"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""},
                   outcome=o, severity="low", confidence="medium" if g.get("known") else "low", summary=summary, extra={"loop": info})


# What blocks, in a few words, for one row of a file's list of sites.
SHORT = {"sleep": "sleep", "process": "child process", "http": "sync HTTP call", "db": "database call", "file": "file read or write",
         "tree": "directory walk", "lock": "thread lock", "threads": "waits for threads", "cpu": "heavy library work",
         "hash": "password hash", "parse": "document parse", "compute": "numeric fit or model"}


def site_rows(f: dict) -> list[dict]:
    """One flag's sites, {line, function, what, code}: the call it was raised at and the other calls of the same cause
    (`also`). A flag already grouped by file returns its own list."""
    lp = f.get("loop") if isinstance(f.get("loop"), dict) else {}
    if isinstance(lp.get("sites"), list):
        return [s for s in lp["sites"] if isinstance(s, dict)]
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    sk = lp.get("blocks_at") if isinstance(lp.get("blocks_at"), dict) else {}
    t = lp.get("through") if isinstance(lp.get("through"), dict) else {}
    what = SHORT.get(lp.get("family"), "blocking call") + (" per item" if lp.get("in_loop") else "") + f": {lp.get('call') or '?'}"
    if t.get("name"):
        what += f" via {t['name']}()"
    code = lp.get("code") or (sk.get("code") if sk.get("file") == site.get("file") else "") or ""
    out = [{"line": site.get("line"), "function": lp.get("function") or site.get("symbol") or "", "what": what, "code": str(code)[:160]}]
    same = SHORT.get(lp.get("family"), "blocking call") + f": {lp.get('call') or '?'}" + (f" via {t['name']}()" if t.get("name") else "")
    out += [{"line": a.get("line"), "function": a.get("function") or "", "what": same, "code": str(a.get("code") or "")[:160]}
            for a in lp.get("also") or [] if isinstance(a, dict)]
    return out


def by_file(found: list[dict], max_sites: int = 200) -> list[dict]:
    """The event-loop flags of one file as one finding that lists its sites ([kinds.loop] flag_per_file): a row per file
    titled "6 blocking calls in async code", its sites sorted by line (at most `max_sites` kept, `sites_total` says how
    many). A file with one flag of one call keeps that flag as it is. Order and every other finding are kept; the
    grouped finding takes the place and the id of the file's first flag. Flags and Good practice findings of one file
    are grouped apart (a file has at most one of each)."""
    def key(f):
        return (str((f.get("site") or {}).get("file") or ""), (f.get("outcome") or {}).get("reason"))
    files: dict[tuple, list[dict]] = {}
    for f in found:
        if isinstance(f, dict) and is_site_finding(f):
            files.setdefault(key(f), []).append(f)
    out, done = [], set()
    for f in found:
        if not (isinstance(f, dict) and is_site_finding(f)):
            out.append(f)
            continue
        file = key(f)
        group = files[file]
        rows = sorted((r for g in group for r in site_rows(g)), key=lambda r: (r.get("line") or 0, r.get("function") or ""))
        if not file[0] or (len(group) == 1 and len(rows) == 1):
            out.append({**f, "loop": {**(f.get("loop") or {}), "by_file": True}})
            continue
        if file in done:
            continue
        done.add(file)
        first = min(group, key=lambda g: (g.get("site") or {}).get("line") or 0)
        n = len(rows)
        lp = {**(first.get("loop") or {}), "by_file": True, "sites": rows[:max(1, int(max_sites))], "sites_total": n,
              "families": sorted({str((g.get("loop") or {}).get("family") or "") for g in group} - {""})}
        ev = {**((first.get("outcome") or {}).get("evidence") or {}), "calls": n, "flags": len(group)}
        if "good_practice" in ev:
            ev["good_practice"] = {"words": good_words(lp["families"][0] if len(lp["families"]) == 1 else "")}
        conf = "medium" if any(g.get("confidence") == "medium" for g in group) else first.get("confidence") or "low"
        head = "; ".join(f"line {r.get('line')} {r.get('function')}: {r.get('what')}" for r in rows[:3])
        out.append({**first, "title": f"{n} blocking calls in async code", "confidence": conf, "loop": lp,
                    "outcome": {**first["outcome"], "evidence": ev},
                    "summary": (f"The event loop waits while these run; other requests wait too. {head}"
                                + (f"; and {n - 3} more" if n > 3 else "")
                                + f". Not {'replayed' if file[1] == 'good_practice' else 'measured'}. Fix: move each off the loop.")[:300]})
    return out


def site_runs(rows: list[dict]) -> list[dict]:
    """Consecutive sites (sorted by line) of one function with the same "what blocks" as one entry: {lines, function,
    what, code}; the code is kept only for an entry of one line. The console (sitelist.py on the server) and the MCP
    text merge the same way."""
    out: list[dict] = []
    for s in rows:
        if not isinstance(s, dict):
            continue
        last = out[-1] if out else None
        if last and last["function"] == (s.get("function") or "") and last["what"] == (s.get("what") or ""):
            last["lines"].append(s.get("line"))
            last["code"] = ""
            continue
        out.append({"lines": [s.get("line")], "function": s.get("function") or "", "what": s.get("what") or "",
                    "code": str(s.get("code") or "")})
    return out


def site_lines(f: dict, cap: int | None = None, indent: str = "  ", code=lambda t: f"`{t}`") -> list[str]:
    """The sites of a flag grouped by file, one line each ("line 332 list_materials: database call: sqlite3.connect
    `get_material(...)`"; "lines 374, 376, 385 duplicate_check: ..." for a run of one function with the same cause),
    at most `cap` entries ([kinds.loop] flag_sites_listed), then "+N more". [] for any other finding."""
    lp = f.get("loop") if isinstance(f.get("loop"), dict) else {}
    rows = [s for s in lp.get("sites") or [] if isinstance(s, dict)]
    if not rows:
        return []
    if cap is None:
        from .measure import LOOP_SETTINGS
        cap = int(LOOP_SETTINGS["flag_sites_listed"])
    total = int(lp.get("sites_total") or len(rows))
    runs = site_runs(rows)[:max(1, int(cap))]
    out = [f"{indent}- line{'s' if len(r['lines']) > 1 else ''} {', '.join(str(n) for n in r['lines'])} {r['function']}: {r['what']}"
           + (f" {code(r['code'])}" if r["code"] else "") for r in runs]
    shown = sum(len(r["lines"]) for r in runs)
    if total > shown:
        out.append(f"{indent}+{total - shown} more")
    return out


__all__ = ["SCENARIO", "FLAG", "GOOD_PRACTICE", "good_words", "is_site_finding", "KEYS", "sites", "aside", "calls_sites", "flagged", "by_file", "site_rows", "site_runs", "site_lines"]
