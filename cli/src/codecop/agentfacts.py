"""Evidence for coding agents, read from the stage files of one out dir (`codecop mcp`, docs/mcp.md).

Pure reading: no network, no database, no agent call, nothing that runs SQL. Every answer is plain text an agent reads,
built from what CodeCop measured or found, and every line says where its figure comes from:

- `[production]` the pulled query log (pg_stat_statements, system.query_log): shares, runs, bytes, busy time, CPU.
- `[sandbox]`    the sandbox's measurement on generated data: ratios of a change against today, the same-rows check,
                 the insert cost. Never sandbox milliseconds or bytes as absolutes: agents repeat the numbers they are
                 told, and a sandbox absolute is not a production figure.
- `[claimed]`    what a rule, the code or an agent says and nothing measured: shown as such.

A sandbox ratio is "not judged" for production when the sandbox was graded off (or not graded) against production.
Nothing is a win unless the sandbox verified it (same rows, reads less); a trade-off is not a win; an estimate is not a
saving. These rules close every answer (RULES).

The five questions (measured evidence changes an agent's verdict; a code map does not):
`priorities` what to fix first by measured load, `statement` the evidence for one statement or call site, `table` the
facts of one table, `call_patterns` loops and queries that fire together in a file or function, `not_asked` what CodeCop has
not asked yet and the command that asks it.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .sqlcut import for_display

RULES = ("Rules: nothing is a win unless the sandbox verified it (same rows, reads less). A trade-off is not a win. "
         "Sandbox figures are ratios on generated data, never production time or size. \"Not judged\" means the sandbox "
         "is not like production for that measure: use the ratio for direction only. An estimate is not a saving.")

# The words `codecop mcp` returns (kept as they are: tool results do not change). What people read is
# fixgroups.STATE_LABEL; SHOWN below tells the agent which words to use with people.
SHOWN = ('When you tell a person a state, use the words they see: "Needs another fix" is shown to people as "Problem found, '
         'no fix yet", "Not judged" / "Could not be judged" as "Couldn\'t test", "Nothing to gain" as "Nothing to fix".')
STATE = {"suggested": "Faster, can choke the service it calls (suggested, not proven)", "fixed": "Fixed (verified in the sandbox)", "blocked": "Needs another fix", "not_judged": "Not judged",
         "nothing_to_gain": "Nothing to gain", "": "Not examined"}
GRADE = {"close": "close (within x1.5 of production)", "near": "near (within x3 of production)", "off": "off (not like production)",
         "unchecked": "not graded"}


# --- small formatting ------------------------------------------------------------------------------------------------

def size(n: Any) -> str:
    """Decimal bytes: 3.1 MB."""
    if not isinstance(n, (int, float)):
        return "-"
    for unit in ("B", "kB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1000 or unit == "PB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.3g} {unit}"
        n /= 1000
    return "-"


def count(n: Any) -> str:
    return f"{n:,.0f}" if isinstance(n, (int, float)) else "-"


def ratio(r: Any) -> str:
    if not isinstance(r, (int, float)) or math.isinf(r) or math.isnan(r):
        return "-"
    return f"x{r:.3g}" if 0.9 <= r < 1.5 else f"x{r:.2g}" if r < 10 else f"x{r:.0f}"


def pct(x: Any) -> str:
    if not isinstance(x, (int, float)):
        return "-"
    return "<0.01%" if 0 < x < 0.0001 else f"{x:.2%}" if x < 0.01 else f"{x:.1%}"


def short(t: str) -> str:
    return (t or "").split(".")[-1].strip('`"')


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _when(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        t = datetime.fromisoformat(text.replace(" ", "T", 1).replace("Z", "+00:00"))
    except ValueError:
        try:
            t = datetime.fromisoformat(text.split(".")[0].replace(" ", "T"))
        except ValueError:
            return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# --- the out dir -------------------------------------------------------------------------------------------------------

class Stage:
    """The stage files of one out dir, read once and kept; `refresh()` re-reads them when a file changed."""

    FILES = ("inventory.json", "findings.json", "db_match.json", "db_catalog.json", "db_workload.json", "advisor.json",
             "patterns.json", "groups.json", "scenarios.json", "agent_plan.json", "loops.json")

    def __init__(self, out_dir: Path, repo: Path | None = None):
        self.out = Path(out_dir)
        self.repo = Path(repo) if repo else None
        self._stamp: tuple = ()
        self.learn_root: Path | None = None     # the repository whose learnings are read (set by `codecop mcp`)
        self._learnings: Any = None
        self.refresh()

    @property
    def learnings(self):
        """The repository's learnings store (learnings.py), made on first use; None when there is no repository to read."""
        if self._learnings is None:
            from . import statedir
            root = self.learn_root or self.repo or statedir.root_of(self.out)
            import os
            from . import learnings as learnings_mod
            if root is None and not os.environ.get(learnings_mod.ENV_DIR):
                return None
            self._learnings = learnings_mod.Store(root, self.out)
            if root is not None and Path(self.out).resolve() == statedir.out_dir(root, migrate=False).resolve():
                learnings_mod.asked(self._learnings)    # the default out dir: a calling agent's note goes to the repository's
        return self._learnings

    def notes_lines(self, **match) -> list[str]:
        """Up to `attach_lines` learnings matching a table, file, statement or finding (never raises)."""
        try:
            st = self.learnings
            if st is None or not st.settings["enabled"]:
                return []
            from . import learnings as learnings_mod
            return learnings_mod.attach_lines(st.load(), st.settings, **match)
        except Exception:       # noqa: BLE001 -- an answer stands without its notes
            return []

    def _stamps(self) -> tuple:
        out = []
        for name in self.FILES:
            p = self.out / name
            try:
                out.append((name, p.stat().st_mtime_ns))
            except OSError:
                out.append((name, 0))
        return tuple(out)

    def refresh(self) -> None:
        stamp = self._stamps()
        if stamp == self._stamp:
            return
        self._stamp = stamp
        self.docs = {name: _read(self.out / name) for name in self.FILES}
        inv = self.docs["inventory.json"] or {}
        self.sites = {s["id"]: s for s in inv.get("call_sites") or [] if isinstance(s, dict) and s.get("id") and not s.get("is_test")}
        self.inv_tables = {short(t.get("name", "")): t for t in inv.get("tables") or [] if isinstance(t, dict)}
        fd = self.docs["findings.json"] or {}
        every = [f for f in fd.get("findings") or [] if isinstance(f, dict)]
        # the query findings keep this name; the other kinds of finding (kinds/) are kept apart and found by id or place
        self.findings = [f for f in every if (f.get("kind") or "query") == "query"]
        self.other = [f for f in every if (f.get("kind") or "query") != "query"]
        self.kinds = fd.get("kinds") or {}
        self.engine = fd.get("engine") or next(iter(((self.docs["db_match.json"] or {}).get("engines") or {}).keys()), "") or ""
        m = (self.docs["db_match.json"] or {}).get("engines") or {}
        self.match = m.get(self.engine) or (next(iter(m.values())) if m else {}) or {}
        self.site_load = self.match.get("sites") or {}
        cat = ((self.docs["db_catalog.json"] or {}).get("connections") or {})
        cat = cat.get(self.engine) or (next(iter(cat.values())) if cat else {}) or {}
        self.catalog = {short(t.get("name", "")): t for t in cat.get("tables") or [] if isinstance(t, dict) and not t.get("is_partition")}
        adv = ((self.docs["advisor.json"] or {}).get("engines") or {})
        adv = adv.get(self.engine) or (next(iter(adv.values())) if adv else {}) or {}
        self.suggestions = [s for s in adv.get("table_suggestions") or [] if isinstance(s, dict)]
        self.by_site_finding: dict[str, list[dict]] = {}
        for f in self.findings:
            for sid in self._site_ids_of(f):
                self.by_site_finding.setdefault(sid, []).append(f)
        self.scen_by_site: dict[str, list[dict]] = {}
        for c in (self.docs["scenarios.json"] or {}).get("candidates") or []:
            for sid in ((c.get("statement") or {}).get("site_ids") or []):
                self.scen_by_site.setdefault(sid, []).append(c)

    # --- shared pieces ---------------------------------------------------------------------------------------------------

    def _site_ids_of(self, f: dict) -> list[str]:
        ids = []
        if f.get("id") in self.sites:
            ids.append(f["id"])
        for p in ((f.get("observed") or {}).get("places") or []):
            if isinstance(p, str) and p in self.sites and p not in ids:
                ids.append(p)
        return ids

    def window(self) -> dict:
        """The span production's figures cover: {hours, text, cumulative}."""
        h = self.match.get("window_hours")
        if isinstance(h, (int, float)) and h > 0:
            return {"hours": float(h), "text": f"query log window of {h:g} h", "cumulative": False}
        since = _when(self.match.get("since"))
        pulled = _when((self.docs["db_workload.json"] or {}).get("generated_at")) or _when((self.docs["db_match.json"] or {}).get("generated_at"))
        if since and pulled and pulled > since:
            hours = (pulled - since).total_seconds() / 3600
            return {"hours": hours, "text": f"counts since {since:%d %b} ({hours / 24:.1f} days, cumulative)", "cumulative": True}
        return {"hours": None, "text": "counts since the statistics reset (span unknown)", "cumulative": True}

    def source_line(self, files: list[str]) -> str:
        inv = self.docs["inventory.json"] or {}
        repo = inv.get("repo") or {}
        commit = str(repo.get("commit") or "")[:10]
        made = _when(inv.get("generated_at"))
        age = ""
        if made:
            days = (datetime.now(timezone.utc) - made).total_seconds() / 86400
            age = f", {days:.0f} days old" if days >= 1 else ", under a day old"
        fresh = self._freshness(repo.get("commit"))
        have = [f for f in files if (self.out / f).exists()]
        return (f"Source: CodeCop out dir {self.out.name}/ ({', '.join(have) or 'no stage files'}); scan at commit {commit or '?'}{age}"
                + (f"; {fresh}" if fresh else "") + ".")

    def _freshness(self, commit: Any) -> str:
        """How far HEAD of the repository is from the scanned commit (read-only git), when the repository is known."""
        if not self.repo or not isinstance(commit, str) or not commit:
            return ""
        try:
            out = subprocess.run(["git", "-C", str(self.repo), "rev-list", "--count", f"{commit}..HEAD"], capture_output=True,
                                 text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return ""
        if out.returncode != 0 or not out.stdout.strip().isdigit():
            return "the scanned commit is not in this repository's history"
        n = int(out.stdout.strip())
        return "HEAD is the scanned commit" if n == 0 else f"HEAD is {n} commit{'s' if n != 1 else ''} ahead: code may have moved"

    def place(self, sid: str) -> str:
        s = self.sites.get(sid) or {}
        if not s:
            return "no place in code"
        return f"{s.get('file')}:{s.get('line')}" + (f" {s['symbol']}" if s.get("symbol") else "")

    def load_line(self, row: dict) -> str:
        """[production] share, runs and bytes of one matched site or shape."""
        w = self.window()
        bits = [f"{pct(row.get('share_of_read_bytes'))} of all bytes read"]
        execs = row.get("executions")
        if w["hours"] and isinstance(execs, (int, float)):
            bits.append(f"{count(execs * 24 / w['hours'])} runs a day")
            if isinstance(row.get("read_bytes"), (int, float)):
                bits.append(f"{size(row['read_bytes'] * 24 / w['hours'])} read a day")
        elif isinstance(execs, (int, float)):
            bits.append(f"{count(execs)} runs, {size(row.get('read_bytes'))} read in total")
        res = row.get("resources") or {}
        if isinstance(res.get("busy_ms"), (int, float)) and execs:
            bits.append(f"busy time {res['busy_ms'] / execs:.3g} ms a run (upper bound of CPU, includes lock waits; not CPU)")
        if isinstance(row.get("avg_ms"), (int, float)):
            bits.append(f"average run {row['avg_ms']:g} ms")
        return "[production] " + ", ".join(bits) + f" ({w['text']})"

    def state_of(self, sid: str | None, f: dict | None) -> tuple[str, str]:
        """(state, reason) of a finding, else of the call site's scenario candidates, else not examined."""
        from .report import REASON_LABEL
        if f is not None:
            o = f.get("outcome") or {}
            from .fixgroups import SUGGESTED_REASONS, suggested_words
            if o.get("reason") in SUGGESTED_REASONS:
                return "suggested", suggested_words(o)
            from .sceptic import said
            return o.get("state") or "", REASON_LABEL.get(o.get("reason"), (o.get("reason") or "").replace("_", " ")) + said(f)
        for c in self.scen_by_site.get(sid or "", []):
            o = c.get("outcome") or {}
            if o.get("state"):
                return o["state"], REASON_LABEL.get(o.get("reason"), (o.get("reason") or "").replace("_", " "))
        return "", ""

    def finding(self, ref: str) -> dict | None:
        return next((f for f in self.findings + self.other if ref in (f.get("finding"), f.get("id"))), None)


def _tail(st: Stage, files: list[str], basis: str) -> str:
    return "\n".join([st.source_line(files), "Basis: " + basis, RULES])


# --- 1. priorities -----------------------------------------------------------------------------------------------------

def priorities(st: Stage, limit: int = 10, state: str = "", show_all: bool = False) -> str:
    """What to fix first: statements by their measured share of all bytes the database read, with their state."""
    st.refresh()
    limit = max(1, min(int(limit or 10), 100))
    rows: list[tuple[float, str]] = []
    seen_findings: set[str] = set()
    for sid, row in st.site_load.items():
        if not isinstance(row, dict) or row.get("match") not in ("exact", "template", "tag", None):
            continue
        fs = st.by_site_finding.get(sid) or []
        f = fs[0] if fs else None
        for x in fs:
            seen_findings.add(x.get("finding"))
        s, why = st.state_of(sid, f)
        if state and s != state:
            continue
        rows.append((float(row.get("share_of_read_bytes") or 0), _prio_line(st, st.place(sid), f, s, why, st.load_line(row), sid)))
    for f in st.findings:
        if f.get("finding") in seen_findings or not f.get("real") or not str(f.get("finding", "")).startswith("O-"):
            continue
        s, why = st.state_of(None, f)
        if state and s != state:
            continue
        real = f["real"]
        row = {"share_of_read_bytes": real.get("share_of_read_bytes"), "executions": real.get("executions"), "read_bytes": real.get("read_bytes"),
               "avg_ms": real.get("avg_ms"), "resources": {"busy_ms": real["busy_ms_per_run"] * real["executions"]}
               if real.get("busy_ms_per_run") is not None and real.get("executions") else {}}
        rows.append((float(real.get("share_of_read_bytes") or 0),
                     _prio_line(st, "no place in code (a statement production ran)", f, s, why, st.load_line(row), "")))
    files = ["db_match.json", "findings.json", "inventory.json", "scenarios.json"]
    if not rows:
        # no pull: what CodeCop found, by its own order; nothing is ranked by cost
        out = ["No production load in this out dir (run `codecop db pull`, then `codecop scan`): nothing can be ranked by cost. "
               "Findings in CodeCop's order, NOT measured in production:"]
        from . import showless      # by default: proven, measured problems, possible fixes (the rest: _flagged_lines' count)
        for f in [f for f in st.findings if show_all or state or not showless.finding_why(f)][:limit]:
            if state and (f.get("outcome") or {}).get("state") != state:
                continue
            s, why = st.state_of(None, f)
            site = f.get("site") or {}
            out.append(f"- {f.get('finding')} {site.get('file')}:{site.get('line')} {site.get('symbol') or ''}".rstrip()
                       + f" | {f.get('title', '')} | state: {STATE.get(s, s)}" + (f" ({why})" if why else ""))
        return "\n".join(out + _flagged_lines(st, limit, show_all) + ["", _tail(st, ["findings.json", "inventory.json"], "[claimed] CodeCop's order (static score, severity); no production figures")])
    rows.sort(key=lambda r: -r[0])
    total = sum(1 for _ in rows)
    out = [f"{total} statement{'s' if total != 1 else ''} with measured load; top {min(limit, total)} by share of all bytes read "
           f"({st.window()['text']}):"]
    for i, (_, line) in enumerate(rows[:limit], 1):
        out.append(f"{i}. {line}")
    return "\n".join(out + _flagged_lines(st, limit, show_all) + ["", "Next: `statement` with a file:line or id for the evidence; `not_asked` for what CodeCop has not asked yet.",
                            _tail(st, files, "[production] the pulled query log; states from CodeCop's sandbox and rules")])


def _flagged_lines(st: Stage, limit: int, show_all: bool = False) -> list[str]:
    """Flagged (flagged.py): worth a look and not verified wins, by estimated impact at the plausible size, each with its next step.
    By default only the possible fixes among them, and one line of counts for the rest (showless.py); all of it with all=true."""
    from . import flagged, notmeasured, showless
    fd = st.docs.get("findings.json") or {}
    fl = showless.shown_flagged(fd.get("flagged"), "all" if show_all else "proven")
    items = fl.get("items") or []
    # what looks like a problem and no sandbox measured: one line, the items with `likely` {"unmeasured": true}
    nm = notmeasured.line(fd.get("not_measured")) if show_all else ""
    nm_lines = ["", nm + " (not findings, never wins; list: `likely` with unmeasured=true)"] if nm else []
    rest = "" if show_all else showless.line(fd.get("default_view"))
    lk = [] if show_all else showless.likely_lines(showless.split_not_measured(fd.get("not_measured"))[0], limit)
    nm_lines += ["", *lk] if lk else []
    nm_lines += ["", rest + "; every one with all=true"] if rest else []
    if not items:
        return nm_lines
    out = nm_lines + ["", flagged.headline(fl) + " (estimates are said as estimates; none of these is a verified win):"]
    for i, x in enumerate(items[:limit], 1):
        out.append(f"{i}. [{flagged.GROUP_WORDS[x['group']]}] {x['file']}:{x['line']} | {x['finding']} | {x['title'][:100]}"
                   f"\n   {(x['estimate'] or x['evidence'])[:300]}\n   next: {x['next_step']['words'][:200]}")
    return out


def _prio_line(st: Stage, place: str, f: dict | None, s: str, why: str, load: str, sid: str) -> str:
    head = f"{place}" + (f" | {f.get('finding')}" if f else "") + (f" | id {sid}" if sid and not f else "")
    tables = ", ".join(short(t) for t in ((st.sites.get(sid) or {}).get("tables") or (f or {}).get("tables") or [])[:4])
    return (head + (f" | tables {tables}" if tables else "") + f"\n   {load}\n   state: {STATE.get(s, s)}" + (f" ({why})" if why else ""))


# --- 2. statement ------------------------------------------------------------------------------------------------------

def _resolve(st: Stage, at: str) -> tuple[list[str], list[dict]]:
    """(site ids, findings) for a reference: Q-011 / O-002, a call-site id, file:line (the nearest site within 3 lines),
    or a file path (every site in it)."""
    at = (at or "").strip()
    f = st.finding(at)
    if f is not None:
        return st._site_ids_of(f), [f]
    if at in st.sites:
        return [at], st.by_site_finding.get(at) or []
    m = re.match(r"^(.*?):(\d+)$", at)
    path, line = (m.group(1), int(m.group(2))) if m else (at, None)
    path = path.lstrip("./")
    cands = [s for s in st.sites.values() if s.get("file") == path or (path and str(s.get("file", "")).endswith("/" + path))]
    if not cands and line is None and at:
        # a function or method name: Type::method, method, pkg.Func
        cands = [s for s in st.sites.values() if str(s.get("symbol") or "") == at or str(s.get("symbol") or "").endswith(("::" + at, "." + at))]
    if line is not None:
        near = sorted((abs(int(s.get("line") or 0) - line), s["id"]) for s in cands if abs(int(s.get("line") or 0) - line) <= 3
                      or (s.get("end_line") and int(s.get("line") or 0) <= line <= int(s["end_line"])))
        cands = [st.sites[i] for _, i in near[:1]]
    ids = [s["id"] for s in cands]
    fs = []
    for i in ids:
        fs += [x for x in st.by_site_finding.get(i) or [] if x not in fs]
    # the other kinds of finding at that place (a regex, a transaction): by their own file and line
    for x in st.other:
        site = x.get("site") or {}
        f_file = str(site.get("file") or "")
        if path and (f_file == path or f_file.endswith("/" + path)) and (line is None or abs(int(site.get("line") or 0) - line) <= 3):
            fs.append(x)
    return ids, fs


def statement(st: Stage, at: str) -> str:
    """The evidence for one statement or call site."""
    st.refresh()
    ids, fs = _resolve(st, at)
    files = ["findings.json", "inventory.json", "db_match.json", "scenarios.json"]
    if not ids and not fs:
        return (f"No call site or finding matches {at!r}. Give a file:line from the scan, a finding id (Q-001, O-002) or a "
                f"call-site id. The scan only knows the statements it found at its commit.\n\n" + _tail(st, files, "nothing found"))
    if len(ids) > 8 and not fs:
        return f"{len(ids)} call sites in {at}: give a line. First ones: " + ", ".join(st.place(i) for i in ids[:8]) + "\n\n" + _tail(st, files, "the inventory")
    out: list[str] = []
    for sid in ids[:8] if not fs else []:
        out += _site_block(st, sid)
    for f in fs[:4]:
        out += _finding_block(st, f)
    shown = [st.sites[i] for i in ids[:8] if i in st.sites]
    notes = st.notes_lines(tables=[t for x in shown + fs[:4] for t in x.get("tables") or []],
                           files=[x.get("file") or (x.get("site") or {}).get("file") for x in shown + fs[:4]],
                           statement=next((x.get("sql_hash") for x in shown if x.get("sql_hash")), ""),
                           finding=next((str(f.get("finding")) for f in fs[:1]), ""))
    if notes:
        out += [""] + notes
    return "\n".join(out + ["", _tail(st, files, "[production] the pulled query log; [sandbox] ratios measured on generated data; "
                                                  "[claimed] rules and code, not measured")])


def _site_block(st: Stage, sid: str) -> list[str]:
    s = st.sites.get(sid) or {}
    out = [f"## {st.place(sid)} (call site {sid}, {s.get('statement') or '?'} on {', '.join(short(t) for t in s.get('tables') or []) or 'unknown tables'})"]
    if s.get("sql"):
        out.append("SQL: " + for_display(re.sub(r"\s+", " ", s["sql"]).strip(), 600))
    row = st.site_load.get(sid)
    out.append(st.load_line(row) if isinstance(row, dict) else "[production] not seen in the query log" if st.site_load
               else "[production] no pull in this out dir: not measured")
    ls = s.get("loop_summary") or ((s.get("loop_context") or [None])[0] if s.get("loop_context") else None)
    if ls:
        out.append(f"[claimed] runs inside a loop ({ls.get('kind')}) at {ls.get('file')}:{ls.get('line')}: see `call_patterns`")
    for c in st.scen_by_site.get(sid, [])[:3]:
        o = c.get("outcome") or {}
        out.append(f"Kind of waste: {c.get('scenario', '').replace('_', ' ')} ({', '.join(c.get('rules') or [])}), proof {c.get('proof')}; "
                   f"state: {STATE.get(o.get('state') or '', o.get('state'))}")
    if not st.by_site_finding.get(sid) and not st.scen_by_site.get(sid):
        out.append("state: Not examined (no finding for this call site)")
    return out


def _fid(f: dict) -> tuple[str, str]:
    fid = f.get("fidelity") or {}
    g = fid.get("grade") or "unchecked"
    r = fid.get("ratios") or {}
    bits = ", ".join(f"{k.replace('_', ' ')} {ratio(v)}" for k, v in r.items() if isinstance(v, (int, float)) and k in ("rows_read", "bytes_read", "rows_returned"))
    return g, bits


def _kind_block(f: dict) -> list[str]:
    """A finding of another kind (kinds/): where, the state, the harm, the proof and the hand-off, generic for every kind."""
    from .kinds import get, handoff_text
    k = get(f.get("kind") or "")
    text = k.handoff(f) if k is not None else handoff_text(f)
    lines = text.splitlines()
    return [f"## {lines[0]}"] + lines[1:]


def _finding_block(st: Stage, f: dict) -> list[str]:
    if (f.get("kind") or "query") != "query":
        return _kind_block(f)
    site = f.get("site") or {}
    where = f"{site.get('file')}:{site.get('line')}" if site.get("file") else "no place in code (a statement production ran)"
    o = f.get("outcome") or {}
    s, why = st.state_of(None, f)
    out = [f"## {f.get('finding')} {where} {site.get('symbol') or ''}".rstrip(), f"Title [claimed]: {f.get('title', '')}",
           f"State: {STATE.get(s, s)}" + (f" ({why})" if why else "")]
    real = f.get("real") or {}
    if real:
        row = {"share_of_read_bytes": real.get("share_of_read_bytes"), "executions": real.get("executions"), "read_bytes": real.get("read_bytes"),
               "avg_ms": real.get("avg_ms"), "resources": {"busy_ms": real["busy_ms_per_run"] * real["executions"]}
               if real.get("busy_ms_per_run") is not None and real.get("executions") else {}}
        out.append("Today: " + st.load_line(row))
        cpu, mem = real.get("cpu") or {}, real.get("memory") or {}
        if cpu.get("seconds_per_day") is not None:
            out.append(f"[production] CPU {cpu['seconds_per_day'] / 3600:.3g} h a day" + (f" ({pct(cpu['share'])} of query CPU)" if cpu.get("share") is not None else ""))
        if mem.get("typical_bytes") is not None:
            out.append(f"[production] peak memory of one run: typical {size(mem['typical_bytes'])}, max {size(mem.get('max_bytes'))}")
    else:
        out.append("Today: [production] not measured (no pull, or the statement was not seen in the query log)")
    g, gbits = _fid(f)
    judged = g in ("close", "near")
    out.append(f"Sandbox like production: {GRADE.get(g, g)}" + (f" [{gbits}]" if gbits else "")
               + ("" if judged else " -> the ratios below are NOT judged for production; direction only"))
    variants = f.get("variants") or []
    if variants:
        out.append(f"Changes tried ({len(variants)}) [sandbox, ratios of the change against today]:")
    for v in variants[:6]:
        last = (v.get("scales") or [None])[-1] or {}
        b, a = last.get("baseline") or {}, last.get("variant") or {}
        bits = []
        for k, name in (("read_rows", "rows read"), ("read_bytes", "bytes read")):
            if isinstance(b.get(k), (int, float)) and b[k] and isinstance(a.get(k), (int, float)):
                bits.append(f"{name} {ratio(a[k] / b[k])}")
        res = v.get("resources") or {}
        for k, name in (("cpu", "CPU"), ("memory", "memory")):
            if isinstance((res.get(k) or {}).get("ratio"), (int, float)):
                bits.append(f"{name} {ratio(res[k]['ratio'])}")
        same = v.get("results_match") if v.get("results_match") is not None else v.get("same_results")
        ic = v.get("insert_cost") or {}
        ins = ""
        if ic.get("measured"):
            ins = (f"; insert cost: time {ratio(ic.get('insert_time_ratio'))}, storage {ratio(ic.get('storage_ratio'))}, "
                   + ("within the limits" if ic.get("within") else "over the limits (a trade-off)"))
        elif v.get("kind") in ("index", "projection", "order_by"):
            ins = "; insert cost: not measured"
        verdict = str(v.get("verdict") or "").replace("_", " ")
        out.append(f"- {v.get('change') or v.get('kind')} ({v.get('kind')}): verdict {verdict}; "
                   + (", ".join(bits) or "no read figures") + f"; same rows: {'yes' if same is True else 'no' if same is False else 'unknown'}" + ins
                   + (f"; trade-offs: {', '.join(v.get('tradeoffs'))}" if v.get("tradeoffs") else ""))
    est = f.get("resource_estimate") or {}
    if est.get("judged"):
        parts = [f"{n} {size(x['value']) if 'bytes' in k else str(round(x['value'] / 3600, 2)) + ' h'} a day (range {size(x['low']) if 'bytes' in k else round(x['low'] / 3600, 2)} to {size(x['high']) if 'bytes' in k else round(x['high'] / 3600, 2)})"
                 for k, n in (("read_bytes_per_day", "read"), ("cpu_seconds_per_day", "CPU")) for x in [est.get(k)] if x]
        if parts:
            out.append(f"Estimate in production with the fix (production x sandbox ratio, graded {est.get('grade')}; NOT a measurement, NOT a saving): " + "; ".join(parts))
    elif est.get("judged") is False and est.get("why") in ("graded_off", "not_graded"):
        out.append("Estimate in production: not judged (the sandbox is not like production for this query)")
    nxt = o.get("next_step")
    if nxt:
        out.append(f"Next step: {str(nxt).replace('_', ' ')}")
    out.append("Hand-off: " + _handoff(f, judged))
    return out


def _handoff(f: dict, judged: bool) -> str:
    """A few lines to paste into a PR or a task: the change, what was verified, what is not known. Ratios only."""
    v = next((x for x in f.get("variants") or [] if x.get("verdict") == "win"), None)
    if v is None:
        return ("No change verified for this statement. Do not ship a change for it on CodeCop's word; "
                + ("measure a proposal in the sandbox first (`codecop bench`)." if f.get("variants") else "CodeCop has no measured proposal."))
    last = (v.get("scales") or [None])[-1] or {}
    b, a = last.get("baseline") or {}, last.get("variant") or {}
    r = (a.get("read_bytes") / b["read_bytes"]) if isinstance(b.get("read_bytes"), (int, float)) and b["read_bytes"] and isinstance(a.get("read_bytes"), (int, float)) else None
    ic = v.get("insert_cost") or {}
    return (f"{v.get('change') or v.get('kind')}: verified in the sandbox, same rows, bytes read {ratio(r)} of today"
            + (f", insert time {ratio(ic.get('insert_time_ratio'))} and storage {ratio(ic.get('storage_ratio'))} of today" if ic.get("measured") else "")
            + ("." if judged else "; the sandbox is not like production for this query, so the size of the gain in production is not judged.")
            + " After the change, run `codecop db pull` and `codecop scan` to measure production again.")


# --- findings of any kind ---------------------------------------------------------------------------------------------

def findings_list(st: Stage, kind: str = "", state: str = "", limit: int = 20, agent: str = "", show_all: bool = False) -> str:
    """Findings of one kind (query, regex, transaction, ...) or of every kind, with their state, harm and best measure."""
    from . import reproduction
    from .kinds import HIGH_THROUGHPUT, STATE_WORDS, harm_words, high_throughput, proof_lines, reason_words
    from . import attribution, fixgroups, precision, showless
    st.refresh()
    limit = max(1, min(int(limit or 20), 200))
    index = attribution.site_index(st.docs["inventory.json"])
    by = {id(f): attribution.of_finding(f, index) for f in st.findings + st.other}
    rows = [f for f in st.findings + st.other if (not kind or (f.get("kind") or "query") == kind)
            and (not state or (f.get("outcome") or {}).get("state") == state)
            and (not agent or ((by[id(f)] or {}).get("agent") or "unknown").lower() == agent.lower())]
    # by default (no state asked): only what was proven, measured problems and possible fixes; the rest as counts
    left: dict[str, int] = {}
    if not show_all and not state:
        for f in rows:
            why = showless.finding_why(f)
            if why:
                left[why] = left.get(why, 0) + 1
        rows = [f for f in rows if not showless.finding_why(f)]
    if not kind:
        # every kind together: proven gain first, then how hot the code path is × the gain (heat.py); a finding without
        # heat keeps its place after those that have it
        from .heat import rank_key
        rows = sorted(rows, key=lambda f: rank_key(f) if f.get("heat") else (2, 0.0))
    counts = {"query": len(st.findings), **{k: int(v.get("findings") or 0) for k, v in st.kinds.items()}}
    out = ["Findings by kind: " + ", ".join(f"{k} {n}" for k, n in counts.items()) + f". Shown: {min(limit, len(rows))} of {len(rows)}"
           + (f" ({kind})" if kind else "") + (f" in state {state}" if state else "") + "."]
    if left:
        out.append(f"Not shown by default: {sum(left.values())} (" + " · ".join(f"{n} {showless.WORDS.get(r, r)}" for r, n in left.items())
                   + "); every one with all=true or a state.")
    for f in rows[:limit]:
        site, o = f.get("site") or {}, f.get("outcome") or {}
        k = f.get("kind") or "query"
        best = next((line[2:] for line in proof_lines(k, f.get("proof"))[1:2] if line.startswith("- ")), "")
        ps = fixgroups.proof_state(f)       # a possible or a minor fix is said as that, never as fixed
        said = (f"Possible fix: {precision.possible_words(f) or 'measured at a size nobody stated'}" if ps == "possible"
                else f"{fixgroups.GOOD_PRACTICE}{' [' + HIGH_THROUGHPUT + ']' if high_throughput(f) else ''}: "
                     f"{precision.good_practice_words(f)} (not counted as a fix)" if ps == "good_practice"
                else "Minor fix: same results, a small saving; worth doing only if you are already editing this code" if ps in fixgroups.MINOR
                else STATE_WORDS.get(o.get('state'), 'no state') + (f" ({reason_words(k, o['reason'])})" if o.get("reason") else ""))
        if status := reproduction.result(f):
            said = reproduction.label(status) + " · " + reproduction.method(f)
        out.append(f"- {f.get('finding')} [{k}] {site.get('file')}:{site.get('line')} | {f.get('title', '')} | {said}"
                   + (f" | {harm_words(k, f['harm'], f.get('rule') or f.get('scenario') or '')}" if f.get("harm") in ("correctness", "both") else "")
                   + (f" | {best}" if best else "")
                   + (f" | heat: {f['heat'].get('words')} [{f['heat'].get('source')}]" if isinstance(f.get("heat"), dict) else "")
                   + (f" | written by: {attribution.label(by[id(f)])} [best effort]" if by[id(f)] else ""))
        if k == "loop":         # event-loop flags of one file: one entry, its sites beneath
            from .kinds.loop import wide
            out += wide.site_lines(f)
    return "\n".join(out + ["", "Next: `statement` with a finding id for its proof and hand-off.",
                            _tail(st, ["findings.json"], "[sandbox] proof measured on generated inputs or schedules; [claimed] not measured")])


# --- 3. table ----------------------------------------------------------------------------------------------------------

def table(st: Stage, name: str) -> str:
    st.refresh()
    key = short(name)
    files = ["inventory.json", "db_catalog.json", "db_match.json", "advisor.json", "findings.json"]
    t = st.inv_tables.get(key)
    c = st.catalog.get(key)
    readers = [s for s in st.sites.values() if key in {short(x) for x in s.get("tables") or []}]
    if not t and not c and not readers:
        like = sorted(k for k in set(st.inv_tables) | set(st.catalog) if key.lower() in k.lower())[:8]
        return f"No table {name!r} in this scan." + (f" Similar: {', '.join(like)}." if like else "") + "\n\n" + _tail(st, files, "the inventory and the catalog")
    out = [f"## table {key}"]
    if c:
        out.append(f"[production] {count(c.get('rows'))} rows, {size(c.get('bytes_on_disk'))} on disk"
                   + (f" ({size(c.get('table_bytes'))} table, {size(c.get('index_bytes'))} indexes)" if c.get("index_bytes") is not None else "")
                   + (f"; {count(c.get('seq_scans'))} sequential scans, {count(c.get('index_scans'))} index scans since the statistics reset"
                      if c.get("seq_scans") is not None else "") + " (the real catalog, read once by `codecop db pull`)")
        for ix in (c.get("indexes") or [])[:12]:
            d = ix.get("definition") or ix.get("name")
            out.append(f"  index: {re.sub(r' ON [^ ]+ USING ', ' USING ', str(d))}" + (f" | {count(ix.get('scans'))} scans" if ix.get("scans") is not None else ""))
        if c.get("partition_key"):
            out.append(f"  partitioned by {c['partition_key']}")
        if c.get("engine") and c.get("engine") != "postgres":
            out.append(f"  engine {c.get('engine')}")
    if t:
        cols = [col.get("name") if isinstance(col, dict) else str(col) for col in t.get("columns") or []]
        out.append(f"[claimed] definition in code ({', '.join(str(d) for d in (t.get('defined_at') or [])[:2]) or 'inventory'}): "
                   f"{len(cols)} columns" + (f"; key {t.get('order_by')}" if t.get("order_by") else "") + (f"; primary key {t.get('primary_key')}" if t.get("primary_key") else "")
                   + (f"; partition {t.get('partition_by')}" if t.get("partition_by") else ""))
        if cols:
            out.append("  columns: " + ", ".join(str(x) for x in cols[:40]) + (" ..." if len(cols) > 40 else ""))
    loads = sorted(((st.site_load.get(s["id"]) or {}).get("share_of_read_bytes") or -1, s["id"]) for s in readers)
    loads.reverse()
    writes = [s for s in readers if key in {short(x) for x in s.get("writes") or []}]
    out.append(f"Statements on it in code: {len(readers)} ({len(writes)} write it). By measured load [production]:")
    shown = 0
    for share, sid in loads:
        if shown >= 10:
            break
        row = st.site_load.get(sid)
        if not isinstance(row, dict):
            continue
        s, _ = st.state_of(sid, (st.by_site_finding.get(sid) or [None])[0])
        out.append(f"- {st.place(sid)} | {pct(row.get('share_of_read_bytes'))} of all bytes read | state: {STATE.get(s, s)}")
        shown += 1
    if not shown:
        out.append("- none of them seen in the query log" if st.site_load else "- no pull: not measured")
    sug = [x for x in st.suggestions if short(x.get("table", "")) == key]
    if sug:
        out.append(f"Table changes proposed ({len(sug)}) [sandbox unless said]:")
    for x in sug[:8]:
        rg, wc, vd = x.get("read_gain") or {}, x.get("write_cost") or {}, x.get("verdict") or {}
        out.append(f"- {x.get('id')} {x.get('kind')} {'; '.join(x.get('ddl') or [])[:200]} | source {x.get('source')} | "
                   f"reads {ratio(rg.get('ratio'))} of today on {rg.get('statements_measured', 0)} measured statement(s), "
                   f"{rg.get('statements_won', 0)} won, {rg.get('statements_claimed', 0)} claimed not measured | "
                   + (f"insert time {ratio(wc.get('insert_time_ratio'))}, storage {ratio(wc.get('storage_ratio'))}, "
                      + ("within the limits" if wc.get("within") else "over the limits (a trade-off)") if wc.get("measured") else "insert cost not measured")
                   + f" | state: {STATE.get(vd.get('state') or '', vd.get('state'))}")
    fs = [f for f in st.findings if key in {short(x) for x in f.get("tables") or []}]
    if fs:
        out.append("Findings on it: " + ", ".join(f"{f.get('finding')} ({STATE.get((f.get('outcome') or {}).get('state') or '', '?')})" for f in fs[:12]))
    notes = st.notes_lines(tables=[key])
    if notes:
        out += [""] + notes
    return "\n".join(out + ["", _tail(st, files, "[production] the real catalog and query log; [sandbox] measured changes; [claimed] the code's definition")])


# --- 4. call patterns --------------------------------------------------------------------------------------------------

def call_patterns(st: Stage, at: str) -> str:
    """Loops that run a query per item, and queries that fire together, in a file or a function (symbol)."""
    st.refresh()
    files = ["patterns.json", "inventory.json", "db_match.json"]
    want = (at or "").strip().lstrip("./")
    m = re.match(r"^(.*?):(\d+)$", want)
    path = m.group(1) if m else want

    def hit(member: dict) -> bool:
        f, sym = str(member.get("file") or ""), str(member.get("symbol") or "")
        return bool(want) and (f == path or f.endswith("/" + path) or sym == want or sym.endswith("::" + want) or sym.endswith("." + want))
    pats = [p for p in (st.docs["patterns.json"] or {}).get("patterns") or []
            if any(hit(x) for x in p.get("members") or []) or any(hit(lp) for lp in p.get("loops") or [])]
    out = [f"Call patterns touching {at}: {len(pats)}"]
    for p in pats[:8]:
        meas = p.get("measured") or {}
        lp = (p.get("loops") or [{}])[0] or {}
        out.append(f"## {p.get('id')} {p.get('label') or p.get('kind')} ({p.get('kind')}; confidence {p.get('confidence')})")
        if lp:
            out.append(f"[claimed] loop at {lp.get('file')}:{lp.get('line')} over {str(lp.get('over') or lp.get('collection') or '?')[:80]}")
        for x in (p.get("members") or [])[:6]:
            out.append(f"- member {x.get('file')}:{x.get('line')} {x.get('symbol') or ''} on {', '.join(short(t) for t in x.get('tables') or [])}"
                       + (f" ({x.get('role')})" if x.get("role") else ""))
        if meas:
            w = st.window()
            runs = meas.get("executions")
            out.append(f"[production] {pct(meas.get('share_of_read_bytes'))} of all bytes read, "
                       + (f"{count(runs * 24 / w['hours'])} runs a day" if runs and w["hours"] else f"{count(runs)} runs") + f" ({w['text']})")
        batch = p.get("batch") or {}
        bo = batch.get("outcome") or {}
        if bo:
            out.append(f"Batched form [sandbox]: state {STATE.get(bo.get('state') or '', bo.get('state'))}"
                       + (f" ({str(bo.get('reason')).replace('_', ' ')})" if bo.get("reason") else ""))
        elif "batched_query_not_benchmarked" in (p.get("unknowns") or []):
            out.append("Batched form: not benchmarked (no measurement)")
        for ch in (p.get("changes") or [])[:3]:
            out.append(f"Possible change [claimed]: {str(ch.get('change')).replace('_', ' ')} (touches {ch.get('touches')}; proof {str(ch.get('proof')).replace('_', ' ')})")
        if p.get("unknowns"):
            out.append("Not known: " + ", ".join(str(u).replace("_", " ") for u in p["unknowns"][:5]))
        out.append(f"Hand-off text: `codecop handoff {p.get('id')}`")
    # loops the inventory saw around statements in the file, even without a pattern
    loose = [s for s in st.sites.values() if hit(s) and (s.get("loop_summary") or s.get("loop_context"))]
    if loose:
        out.append(f"Statements inside loops in {at} (inventory) : {len(loose)}")
        for s in loose[:10]:
            ls = s.get("loop_summary") or (s.get("loop_context") or [{}])[0]
            out.append(f"- {st.place(s['id'])} in a {ls.get('kind')} loop at {ls.get('file')}:{ls.get('line')}"
                       + (" (query per item)" if ls.get("query_per_item") else ""))
    if not pats and not loose:
        out.append("None found. CodeCop sees loops it can trace statically; a loop through a helper it could not follow is not listed.")
    return "\n".join(out + ["", _tail(st, files, "[claimed] loops traced in code; [production] the pattern's measured load; [sandbox] the batched form")])


# --- 5. not asked ------------------------------------------------------------------------------------------------------

def not_asked(st: Stage, limit: int = 15) -> str:
    """What CodeCop has not asked its agent about yet (budget), and the statements waiting on an agent, with the command."""
    st.refresh()
    files = ["findings.json", "agent_plan.json", "patterns.json"]
    fd = st.docs["findings.json"] or {}
    plan = st.docs["agent_plan.json"] or {}
    after = (fd.get("agent_budget") or {}) or (plan.get("after") or {})
    items = list(after.get("not_asked_items") or [])
    if not items and plan.get("queue"):
        items = [i for i in plan["queue"] if not i.get("fits")]
    waiting = [f for f in st.findings if str((f.get("outcome") or {}).get("next_step") or "").startswith("ask_agent")
               or (f.get("outcome") or {}).get("reason") in ("variants_not_asked", "join_not_asked", "budget_reached")]
    out = []
    if items:
        hi = sum(float(i.get("est_high_usd") or 0) for i in items)
        by: dict[str, int] = {}
        for i in items:
            by[i.get("kind", "?")] = by.get(i.get("kind", "?"), 0) + 1
        out.append(f"Not asked yet (the run's budget stopped before them): {len(items)} item(s): "
                   + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(by.items(), key=lambda kv: -kv[1]))
                   + f"; estimated agent cost up to ${hi:.2f} [claimed: CodeCop's estimate]")
        for i in sorted(items, key=lambda i: -(float(i.get("share") or 0)))[:limit]:
            out.append(f"- {i.get('kind')} {i.get('label') or i.get('ref')}" + (f" at {i.get('file')}:{i.get('line')}" if i.get("file") else "")
                       + (f" | {pct(i.get('share'))} of all bytes read [production]" if i.get("share") else ""))
        out.append(f"Command: `codecop scan --budget {math.ceil(hi + 0.5)}` (asks them, then measures the answers in the sandbox)")
    else:
        out.append("Budget: nothing left unasked in the last run's plan" if plan or fd.get("agent_budget") else
                   "Budget: this out dir has no run plan (agent_plan.json): run `codecop scan` to see what would be asked")
    if waiting:
        out.append(f"Statements waiting on an agent's variant: {len(waiting)}")
        for f in waiting[:limit]:
            site = f.get("site") or {}
            out.append(f"- {f.get('finding')} " + (f"{site['file']}:{site.get('line')}" if site.get("file") else "no place in code")
                       + f" | {str((f.get('outcome') or {}).get('reason') or '').replace('_', ' ')}"
                       + (f" | {pct((f.get('real') or {}).get('share_of_read_bytes'))} of all bytes read [production]" if (f.get("real") or {}).get("share_of_read_bytes") else ""))
        out.append("Command: `codecop scan` (with a budget that covers them) asks for variants; `codecop bench` measures what comes back.")
    pats = [p for p in (st.docs["patterns.json"] or {}).get("patterns") or [] if "batched_query_not_benchmarked" in (p.get("unknowns") or [])]
    if pats:
        out.append(f"Loop patterns whose batched form was never measured: {len(pats)} (`codecop patterns --agent-variants`, then `codecop bench`)")
    return "\n".join(out + ["", _tail(st, files, "[claimed] CodeCop's plan and estimates; [production] shares where pulled")])


# --- the tool table (mcpserver.py) ---------------------------------------------------------------------------------------

TOOLS = [
    {"name": "priorities",
     "description": "What to fix first: the application's database statements ranked by their MEASURED share of all bytes "
                    "the production database read (from the pulled query log), each with its file:line and its state "
                    "(Fixed = verified in the sandbox, Needs another fix, Not judged, Nothing to gain, Not examined). " + SHOWN + " Use "
                    "it before choosing database work; code alone cannot rank statements by cost. "
                    "Then the Flagged list: risks, savings that matter only at a larger size (estimates), trade-offs, "
                    "what a rule noticed and did not prove, ordered by estimated impact, each with its next step; never verified wins.",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "How many statements (default 10)."},
         "state": {"type": "string", "enum": ["", "fixed", "blocked", "not_judged", "nothing_to_gain"],
                   "description": "Only statements in this state (blocked = problem found, no fix yet; printed as \"Needs another fix\")."}, "all": {"type": "boolean", "description": "Everything, not only what was proven on trustworthy ground (default: fixes measured with the same output, measured problems, possible fixes; the rest as one line of counts)."}}, "additionalProperties": False}},
    {"name": "statement",
     "description": "The evidence for one statement or call site: give file:line (as in the code), a finding id (Q-011, "
                    "O-002) or a call-site id. Returns today's production load, every change CodeCop measured in the sandbox "
                    "(rows/bytes read, CPU and memory as ratios of today, same-rows check, insert cost), how like "
                    "production the sandbox was (fidelity; off = not judged), the verdict and a hand-off text. Call it "
                    "before proposing or reviewing a query or index change.",
     "inputSchema": {"type": "object", "properties": {"at": {"type": "string", "description": "file:line, a file, a function name (Type::method), a finding id or a call-site id."}},
                     "required": ["at"], "additionalProperties": False}},
    {"name": "table",
     "description": "Facts of one table: its definition and keys or indexes, real row count and size (when pulled), the "
                    "statements that read it ranked by measured load with their state, and the table changes CodeCop "
                    "proposed with their measured read gain, insert cost and state.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string", "description": "Table name (schema optional)."}},
                     "required": ["name"], "additionalProperties": False}},
    {"name": "call_patterns",
     "description": "Loops that run a query per item and queries that fire together, for a file path or a function name: "
                    "the loop, its member statements, the measured load, whether the batched form was measured and its "
                    "state, and what is not known.",
     "inputSchema": {"type": "object", "properties": {"at": {"type": "string", "description": "A file path or a function/method name."}},
                     "required": ["at"], "additionalProperties": False}},
    {"name": "findings",
     "description": "Findings of every kind CodeCop checks (query: database statements; regex; transaction; others as they are "
                    "added), or of one kind: each with its place, state (Fixed = verified, Needs another fix, Not judged, "
                    "Nothing to gain), whether it is a correctness bug (a wrong result measured) or fails at scale (an error past a size "
                    "the sandbox reached, the size stated), and its best measure before -> after. " + SHOWN,
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "description": "query, regex, transaction, ... (empty: every kind)."},
         "state": {"type": "string", "enum": ["", "fixed", "blocked", "not_judged", "nothing_to_gain"]},
         "agent": {"type": "string", "description": "Best effort, from git history: the coding agent that wrote the line (Claude, "
                                                    "Codex, Cursor, ...), `none` (no agent signal) or `unknown`."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "all": {"type": "boolean", "description": "Everything, not only what was proven on trustworthy ground (default: fixes measured with the same output, measured problems, possible fixes; the rest as one line of counts)."}}, "additionalProperties": False}},
    {"name": "not_asked",
     "description": "What CodeCop has not asked its agent about yet (the run's budget stopped before it) and the statements "
                    "waiting for a variant, with the command that asks them. Use it when a statement is Not judged.",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, "additionalProperties": False}},
]
from .learnmcp import READ_TOOL as _LEARNINGS_TOOL  # noqa: E402

TOOLS.append(_LEARNINGS_TOOL)


def call(st: Stage, name: str, args: dict) -> str:
    """Run one tool by name; ValueError for an unknown tool or a missing argument."""
    args = args if isinstance(args, dict) else {}
    if name == "priorities":
        return priorities(st, int(args.get("limit") or 10), str(args.get("state") or ""), args.get("all") is True)
    if name == "statement":
        if not args.get("at"):
            raise ValueError("`at` is required: file:line, a finding id or a call-site id")
        return statement(st, str(args["at"]))
    if name == "table":
        if not args.get("name"):
            raise ValueError("`name` is required")
        return table(st, str(args["name"]))
    if name == "call_patterns":
        if not args.get("at"):
            raise ValueError("`at` is required: a file path or a function name")
        return call_patterns(st, str(args["at"]))
    if name == "not_asked":
        return not_asked(st, int(args.get("limit") or 15))
    if name == "learnings":
        from . import learnmcp
        return learnmcp.read(st, args)
    if name == "findings":
        return findings_list(st, str(args.get("kind") or ""), str(args.get("state") or ""), int(args.get("limit") or 20),
                             str(args.get("agent") or ""), args.get("all") is True)
    raise ValueError(f"unknown tool {name!r}")
