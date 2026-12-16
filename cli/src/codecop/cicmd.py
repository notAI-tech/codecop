"""`codecop ci`: what a CI job needs after `codecop scan`.

    codecop ci compare   the scan in the out dir against the base branch's latest run on the console:
                      which findings are new, which queries read more than before. Writes the
                      pull-request comment and sets the exit code from --fail-on.
    codecop ci comment   post that comment on the pull request, or update the one posted before.

Credentials come from the environment and are never printed: CODECOP_TOKEN (an organisation token with
`runs:read`) for the console, GITHUB_TOKEN for the comment.

What counts as the change's own (`compare`): a pull request is judged on the problems it adds or touches, never on what
was in the repository before it. `--fail-on new_code` is the "New code" gate: it fails only on such a problem that was
measured against the original, returned the same results and has a fix.

Exit codes: 0 nothing over the threshold (or `--fail-on never`), 1 the command itself failed
(no findings to read, console or GitHub unreachable), 2 wrong usage, 3 the threshold was crossed.
"""

from __future__ import annotations

import json
from . import statedir
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from . import __version__, fixgroups, reproduction

ci_app = typer.Typer(add_completion=False, no_args_is_help=True,
                     help="For CI: compare a scan with the base branch, and keep one pull-request comment up to date.")
out = Console()
err = Console(stderr=True)

MARKER = "<!-- codecop-scan -->"
EXIT_THRESHOLD = 3
SEVERITIES = ("low", "medium", "high", "critical")
FAIL_ON = ("never", "new_code", "new", "worse", "any") + SEVERITIES
GATE_WORDS = {"new_code": "New code"}       # the named gate; the other words are plain thresholds
# proof states (fixgroups.proof_state) that are not a problem: nothing to fix, or nothing that could be tested
NOT_A_PROBLEM = ("negligible", "already_indexed", "rare_path", "same_fix", "nothing_to_gain", "not_judged")
WORSE_RATIO = 1.15          # the benchmark's own rule: reading more than 115% of before is worse
MAX_COMMENT_CHARS = 60000   # GitHub refuses a comment body over 65,536 characters
MAX_ROWS = 25               # findings listed per table; the rest are counted


# ---- reading the scan -------------------------------------------------------------------

def head_runs(out_dir: Path) -> list[dict]:
    """The engine runs an out dir holds: one for a single-engine scan, one per engine directory otherwise."""
    dirs = [out_dir]
    index = out_dir / "engines.json"
    if index.exists():
        named = {e["dir"]: e.get("engine") or "" for e in json.loads(index.read_text()).get("engines") or []}
        dirs = [out_dir / d for d in named]
    else:
        named = {}
    runs = []
    for d in dirs:
        path = d / "findings.json"
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        # an engine whose scan had nothing to measure writes findings.json without its engine: engines.json names it
        runs.append({"engine": data.get("engine") or named.get(d.name) or "", "dir": d, "findings": data})
    return runs


def _site_ids(out_dir: Path) -> set | None:
    """The call-site fingerprints of an out dir's inventory (None without one)."""
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError, TypeError):
        return None
    return {str(s["id"]) for s in inv.get("call_sites") or [] if isinstance(s, dict) and s.get("id")}


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _cost(finding: dict) -> dict | None:
    """What the query read in the sandbox before any fix: rows, bytes, and the size of the table it ran on."""
    scan = finding.get("scan") if isinstance(finding.get("scan"), dict) else None
    if not scan or _num(scan.get("read_rows")) is None:
        return None
    return {"read_rows": _num(scan.get("read_rows")), "read_bytes": _num(scan.get("read_bytes")),
            "table_rows": _num(scan.get("table_rows"))}


def _row(f: dict, engine: str) -> dict:
    site = f.get("site") or {}
    fix = fixgroups.fix_of(f, engine)
    return {**reproduction.result(f), "finding": f.get("finding", ""), "id": f.get("id", ""), "title": f.get("title", ""), "severity": f.get("severity", ""),
            "status": f.get("status", ""), "summary": f.get("summary", ""), "engine": engine,
            "file": site.get("file", ""), "line": site.get("line"), "symbol": site.get("symbol", ""),
            # the fix it shares with other findings, if any (fixgroups.py); only a proven finding is a verified fix (a
            # trade-off, or reads verified with the insert side not measured, is not)
            "fix": {k: fix[k] for k in ("key", "label", "text")} if fix else None, "trade_off": fixgroups.is_trade_off(f),
            "proof": fixgroups.proof_state(f), "kind": f.get("kind") or "query", "harm": f.get("harm") or "speed", "rule": f.get("rule") or f.get("scenario") or "",
            "state": (f.get("outcome") or {}).get("state") if isinstance(f.get("outcome"), dict) else "",
            "lead": f.get("hunt") if isinstance(f.get("hunt"), str) else "",
            # the event-loop flags of one file are one finding: its sites, listed beneath it (kinds/loop/wide.py)
            **({"sites": f["loop"]["sites"], "sites_total": f["loop"].get("sites_total")}
               if isinstance(f.get("loop"), dict) and f["loop"].get("sites") else {})}


def on_lines(file: str, first: int, last: int, lines: dict) -> bool:
    """Whether lines first..last of `file` hold a line the change added or changed (`lines`: {file: [(first, last)]})."""
    for f, ranges in lines.items():
        if f == file or file.endswith("/" + f) or f.endswith("/" + file):
            return any(a <= last and b >= first for a, b in ranges)
    return False


def site_span(f: dict, spans: dict | None) -> tuple[str, int, int]:
    """(file, first line, last line) of a finding's call site; the last line from the inventory (`spans`: {id: end_line})."""
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    line = site.get("line") if isinstance(site.get("line"), int) else 0
    return str(site.get("file") or ""), line, max(line, int((spans or {}).get(f.get("id")) or 0))


def not_reviewed(f: dict) -> bool:
    """A finding measured whose review never ran (no money left): not judged, so neither a problem nor fine."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    return o.get("state") == "not_judged" and o.get("reason") == "measured_not_reviewed"


def compare(head: list[dict], base: list[dict] | None, engine: str = "", scope_ids: set[str] | None = None,
            tables_changed: set[str] | None = None, lines: dict | None = None, spans: dict | None = None,
            counted: set | None = None, owner: dict | None = None, head_sites: set | None = None) -> dict:
    """New findings and queries that got worse, for one engine. Findings are matched by `id`: the call site's
    fingerprint (its SQL, file and function), which does not move when lines above it do.

    `base` None: no run of the base branch. With the changed lines (`lines`) the change is judged on them alone, as a
    base run with no finding would be: a problem is the change's when a line on its cited path is changed code, nothing
    is "worse" or "no longer reported", and `judged_by` in the result says `changed_lines`. Without the lines either,
    there is nothing to judge by, so nothing is called new (`compared` false, `judged_by` `nothing`).
    A query "got worse" when both runs benchmarked it and it now reads more than WORSE_RATIO times what it read
    on the base, in rows or in bytes. The two sandboxes may have built the table at different sizes, so when
    both know the table's size the comparison is of the share of the table read.
    `tables_changed` (a --changed-since scan: the tables whose definition the change touched): a query whose SQL is the
    same, on tables the change did not touch, measured on tables built at another size, is not called worse. Nothing in
    the change can make it read more; the share of a small table read does not scale (ClickHouse reads whole granules).

    What the change introduced (`new` and `worse` hold nothing else). The base run and the fingerprints decide first, the
    changed lines second (`lines`: the lines the change added or changed, {file: [(first, last)]}; None: no diff to read,
    so the fingerprints alone decide, as a compare outside a checkout always did):
      - a finding whose fingerprint the base run has is not the change's, whatever lines moved around it; it is `worse`
        only when its query was edited in place, a table it reads had its definition changed, or its own lines changed;
      - ... unless the change gave it a new way in: a call on its cited path is changed code and the base finding's path
        has no such entry point or file (prowner.new_way_in): then it is new;
      - a finding the base run does not have is the change's only when a line on its cited path is changed code
        (prowner.why: its call site, first to last line (`spans`), its hunt lead's lines (`owner["head"]`), or a call on
        its path from an entry point). Otherwise it was there before and the base scan had not listed it (not reached
        within its budget, or the base run is older than the branch point); when only other lines of the function
        holding it changed (`owner["scope"]`), it is an older problem in a touched function, said as that;
      - a new finding that is not a problem (already fast, too small to matter, could not be tested) is counted in
        `new_fine`, not listed.
    `already_there` counts the problems of this scan that are not the change's (`already`: their rows). They are never
    listed in a pull request as new; the comment names the top two.
    `counted`: one set for every engine of a scan, so a finding two engines both report (a client, a call) is counted once.
    `head_sites`: the call-site fingerprints of the head's inventory. A base finding whose site is still there (moved lines
    keep the fingerprint) and that this run did not judge again is not "no longer reported" (`not_judged_again`); a
    statement gone from the head's code is, when it sat in a file the change touched."""
    from . import prowner
    touched = {str(t).replace('"', "").split(".")[-1].lower() for t in tables_changed or ()}
    result = {"engine": engine, "compared": base is not None or lines is not None, "new": [], "worse": [], "gone": [], "unchanged": 0,
              "already_there": 0, "new_fine": 0, "already": [], "not_judged_again": 0, "not_reviewed": [],
              "judged_by": "base_run" if base is not None else "changed_lines" if lines is not None else "nothing"}
    counted = counted if counted is not None else set()
    sc = None if lines is None else {**((owner or {}).get("scope") or {"functions": {}}), "lines": lines}
    head_leads, base_leads = (owner or {}).get("head") or {}, (owner or {}).get("base") or {}

    def was_there(f: dict, problem: bool, touched: bool = False) -> None:
        key = (f.get("id"), f.get("scenario") or f.get("title"))
        if problem and key not in counted:
            counted.add(key)
            result["already_there"] += 1
            result["already"].append({**_row(f, engine), **({"in_touched_function": True} if touched else {})})
    if base is None:
        if lines is None:
            return result
        base = []       # judged on the changed lines alone
    before = {f.get("id"): f for f in base if f.get("id")}
    head_ids = {f.get("id") for f in head}

    def place(f: dict) -> tuple:
        site = f.get("site") or {}
        return (site.get("file"), site.get("symbol"))

    # A query edited in place has a new fingerprint. When exactly one base finding and one head finding that match
    # nothing by id sit in the same function of the same file, they are the same query, changed: compared, not "new".
    loose_base: dict[tuple, list[dict]] = {}
    for fid, f in before.items():
        if fid not in head_ids and all(place(f)):
            loose_base.setdefault(place(f), []).append(f)
    loose_head: dict[tuple, int] = {}
    for f in head:
        if f.get("id") not in before and all(place(f)):
            loose_head[place(f)] = loose_head.get(place(f), 0) + 1
    seen = set()
    for f in head:
        fid = f.get("id")
        seen.add(fid)
        old = before.get(fid)
        edited = False
        if old is None and loose_head.get(place(f)) == 1 and len(loose_base.get(place(f), [])) == 1:
            old, edited = loose_base[place(f)][0], True
            seen.add(old.get("id"))
        row = _row(f, engine)
        problem = row["proof"] not in NOT_A_PROBLEM
        touched_lines = lines is None or on_lines(*site_span(f, spans), lines)
        outcome = f.get("outcome") or {}
        evidence = outcome.get("evidence") or {}
        origin = evidence.get("change_origin")
        if outcome.get("reason") == "ui.shown_on_base":
            origin = "pre_existing"
        if outcome.get("reason") in ("transaction.test_pins_it", "transaction.intent_not_stated") and evidence.get("check"):
            if touched_lines or old is None:
                question = ("Check the assertion in the cited test. Which result does it require?"
                            if outcome["reason"] == "transaction.test_pins_it" else "Which behavior is intended?")
                result.setdefault("disputed", []).append({**row, "question": question})
            continue
        if problem and origin in ("new", "worse", "pre_existing", "unknown"):
            if origin == "pre_existing":
                was_there(f, True, touched=True)
            elif origin == "unknown":
                result.setdefault("origin_unknown", []).append(row)
            else:
                result[origin].append({**row, "introduced": "base_replay"})
            continue
        if old is None:
            own = "not_in_base" if sc is None else prowner.why(f, sc, head_leads, site_span(f, spans)[2])
            if not prowner.blames(own):
                # nothing it cites is changed code (at most other lines of its function): it was there before
                was_there(f, problem, touched=own == "changed_function")
            elif problem:
                result["new"].append({**row, "introduced": own})
            elif not_reviewed(f):
                # measured and the review never ran (budget): said as not reviewed, never counted as fine
                result["not_reviewed"].append({**row, "introduced": own})
            else:
                result["new_fine"] += 1
            continue
        now_cost, old_cost = _cost(f), _cost(old)
        ratio, metric = None, ""
        resized = bool(now_cost and old_cost and now_cost["table_rows"] and old_cost["table_rows"]
                       and now_cost["table_rows"] != old_cost["table_rows"])
        if tables_changed is not None and not edited and resized \
                and not touched & {str(t).replace('"', "").split(".")[-1].lower() for t in f.get("tables") or []}:
            result["unchanged"] += 1
            was_there(f, problem)
            continue
        if now_cost and old_cost:
            scale = 1.0
            if now_cost["table_rows"] and old_cost["table_rows"]:
                scale = old_cost["table_rows"] / now_cost["table_rows"]     # bring today's reads to the base's table size
            for name in ("read_rows", "read_bytes"):
                a, b = now_cost[name], old_cost[name]
                if a is None or not b:
                    continue
                r = a * scale / b
                if ratio is None or r > ratio:
                    ratio, metric = r, name
        table_changed = bool(touched & {str(t).replace('"', "").split(".")[-1].lower() for t in f.get("tables") or []})
        # the same fingerprint reading more is the change's only when it edited the query, a table it reads, or its lines
        if ratio is not None and ratio > WORSE_RATIO and (edited or table_changed or touched_lines):
            result["worse"].append({**row, "metric": metric, "ratio": round(ratio, 3), "before": old_cost, "after": now_cost,
                                    "query_edited": edited,
                                    "introduced": "query_edited" if edited else "table_definition_changed" if table_changed
                                    else "changed_lines" if lines is not None else "not_in_base"})
        elif edited and ratio is None and problem and lines is not None:
            # edited in place and the two runs cannot be compared (one of them did not measure it): the change touched it
            result["new"].append({**row, "introduced": "query_edited"})
        elif problem and prowner.new_way_in(f, old, sc, head_leads, base_leads):
            # there before, but the change added the caller or entry point that reaches it
            result["new"].append({**row, "introduced": "new_way_in"})
        else:
            result["unchanged"] += 1
            was_there(f, problem)
    result["new"] = prowner.one_per_bug(result["new"], head_leads)     # one bug two hunt passes read: one row
    # A base finding the scan could have reported again and did not. In a --changed-since scan only the
    # call sites in scope count: the rest were not looked at.
    # With a diff and no recorded scope, only what was in a file the change touched.
    for fid, f in before.items():
        if fid in seen or (head_sites is not None and _row(f, engine)["proof"] in NOT_A_PROBLEM):
            continue        # (with the head's sites known, a base item that was no problem is not "no longer reported")
        if head_sites is not None and fid in head_sites:
            result["not_judged_again"] += 1     # still in the code, at whatever lines: this run did not judge it again
            continue
        if head_sites is not None and scope_ids is not None and (f.get("kind") or "query") == "query":
            if lines is None or on_lines(site_span(f, None)[0], 0, 10 ** 9, lines):
                result["gone"].append(_row(f, engine))      # the statement left the code in a file the change touched
            continue
        if (fid in scope_ids) if scope_ids is not None else (lines is None or on_lines(site_span(f, None)[0], 0, 10 ** 9, lines)):
            result["gone"].append(_row(f, engine))
    return result


def threshold(results: list[dict], fail_on: str) -> list[str]:
    """Why the threshold was crossed, as short reasons; empty when it was not."""
    new = [f for r in results for f in r["new"]]
    worse = [f for r in results for f in r["worse"]]
    reasons = []
    if fail_on == "new_code":
        # the New code gate: a problem the change introduced, measured against the original with the same results, with a fix
        proven = [f for f in new + worse if f.get("proof") == "proven"]
        if proven:
            reasons.append(f"{len(proven)} problem{'s' if len(proven) != 1 else ''} added by this change with a tested fix")
    if fail_on in ("new", "any") and new:
        reasons.append(f"{len(new)} new finding{'s' if len(new) != 1 else ''}")
    if fail_on in ("worse", "any") and worse:
        if any(f.get("introduced") == "base_replay" for f in worse):
            reasons.append(f"{len(worse)} worsened findings")
        else:
            reasons.append(f"{len(worse)} quer{'ies' if len(worse) != 1 else 'y'} got worse")
    if fail_on in SEVERITIES:
        level = SEVERITIES.index(fail_on)
        hits = [f for f in new + worse if f["severity"] in SEVERITIES and SEVERITIES.index(f["severity"]) >= level]
        if hits:
            reasons.append(f"{len(hits)} new or worse at severity {fail_on} or above")
    return reasons


# ---- the base branch's latest run, from the console ---------------------------------------

def _runs(client, org: str, project: str, engine: str, branch: str | None):
    """Completed runs with their bundle, of this project and engine, newest first (`branch` None: any branch)."""
    cursor = ""
    for _ in range(20):
        query = {"engine": engine, "state": "completed", "limit": "100"}
        if branch is not None:
            query["branch"] = branch
        if cursor:
            query["cursor"] = cursor
        page = client.request("GET", f"/api/v1/orgs/{urllib.parse.quote(org)}/runs?{urllib.parse.urlencode(query)}", timeout=30)
        for run in page.get("data") or []:
            if (run.get("project") or {}).get("name") == project and run.get("bundle_received_at"):
                yield run
        cursor = page.get("next_cursor") or ""
        if not cursor:
            break


def base_ref_of(root: Path | None, branch: str) -> str | None:
    """The local ref that holds the base branch: `origin/<branch>` (a CI or hosted checkout), else `<branch>`."""
    if root is None:
        return None
    from . import changed
    for ref in (f"origin/{branch}", branch):
        try:
            changed._git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
            return ref
        except changed.ChangedError:
            continue
    return None


def on_branch(root: Path, commit: str, ref: str) -> bool:
    """Whether `commit` is in the history of `ref` (git merge-base --is-ancestor)."""
    try:
        proc = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", commit, ref], capture_output=True)
    except OSError:
        return False
    return proc.returncode == 0


def base_run(client, org: str, project: str, branch: str, engine: str, root: Path | None = None) -> dict | None:
    """The run a pull request is compared with, for this project and engine. Needs `runs:read`. The rule, in order:

    1. `branch`: the newest completed run the CLI recorded on the base branch;
    2. `commit_on_base`: else the newest completed run, of any recorded branch, whose commit is in the base branch's
       history in this checkout (`origin/<branch>`, else `<branch>`). A scan of a detached checkout (a hosted runner,
       CI checking out a commit) records its branch as `HEAD`, but its commit says where it was taken.

    The run comes back with `base_rule` naming which rule found it. None when neither finds one: nothing is called new."""
    for run in _runs(client, org, project, engine, branch):
        return {**run, "base_rule": "branch"}
    ref = base_ref_of(root, branch)
    if ref is None:
        return None
    for run in _runs(client, org, project, engine, None):
        commit = str(run.get("commit") or "")
        if commit and on_branch(root, commit, ref):
            return {**run, "base_rule": "commit_on_base"}
    return None


def org_of(client, org: str | None) -> str:
    if org:
        return org
    me = client.me()
    slug = (me.get("token") or {}).get("org")
    if slug:
        return slug
    orgs = me.get("orgs") or []
    if len(orgs) == 1:
        return orgs[0]["slug"]
    raise typer.BadParameter("this token belongs to more than one organisation: pass --org")


# ---- the comment --------------------------------------------------------------------------

def _human(n: float | None) -> str:
    if n is None:
        return "?"
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:.0f}"


def _cell(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ").replace("\r", " ").strip()


def _code(text) -> str:
    return "`" + str(text).replace("`", "'") + "`" if text else ""


def _where(f: dict) -> str:
    place = _code(f"{f['file']}:{f['line']}" if f.get("line") else f["file"])
    return _cell(place + (f" {_code(f['symbol'])}" if f.get("symbol") else ""))


def _reads(c: dict) -> str:
    rows = f"{_human(c['read_rows'])} rows"
    if c.get("table_rows"):
        share = 100 * c["read_rows"] / c["table_rows"]
        rows += f" of {_human(c['table_rows'])} ({share:.0f}%)" if share >= 10 else f" of {_human(c['table_rows'])} ({share:.1f}%)"
    return rows + (f", {_human(c['read_bytes'])} bytes" if c.get("read_bytes") is not None else "")


STATUS_WORDS = {"verified": "Fixed", "unverified": "Not confirmed", "no_change": "No difference", "rejected": "Slower or wrong results",
                "failed": "Couldn't test"}


# fixgroups.proof_state values of a finding that was checked and needs no fix
SMALL_PROOFS = ("nothing_to_gain", "negligible", "already_indexed", "rare_path", "same_fix")


def _kind_label(kind: str, n: int) -> str:
    if kind == "query":
        return "query" if n == 1 else "queries"
    from . import kinds
    return (getattr(kinds.get(kind), "label", "") or kind.replace("_", " ")).lower()


def _fix_groups(results: list[dict]) -> dict[str, dict]:
    """The verified fixes of the new or worse findings: findings that share one fix (fixgroups.py) are one, with the call
    sites it was verified at. Only a proven finding (`fixgroups.proof_state`) is a verified fix; a compare.json written
    before `proof` existed falls back to verified and not a trade-off."""
    groups: dict[str, dict] = {}
    for r in results:
        for f in r["new"] + r["worse"]:
            if f.get("proof", "proven" if f.get("status") == "verified" and not f.get("trade_off") else "") != "proven":
                continue
            fix = f.get("fix") or {}
            g = groups.setdefault(fix.get("key") or f"#{r.get('engine')}#{f.get('id') or f.get('finding')}",
                                  {"label": fix.get("label") or "", "text": fix.get("text") or "", "sites": []})
            where = (f.get("file"), f.get("line")) if f.get("file") else ("#", f.get("id") or f.get("finding"))
            if where not in g["sites"]:
                g["sites"].append(where)
    return groups


def verified_fixes(results: list[dict]) -> int:
    """New or worse findings' fixes the sandbox verified in this scan, findings that share one fix counted once: the only
    ones called a win."""
    return len(_fix_groups(results))


def verified_sites(results: list[dict]) -> int:
    """The call sites those fixes were verified at, one by one."""
    return len({s for g in _fix_groups(results).values() for s in g["sites"]})


def headline(results: list[dict], flagged: int = 0, nothing_in_scope: bool = False, questions: int = 0) -> str:
    """The comment's heading, counts first: `### CodeCop · 2 flagged · 2 new · 1 worse · 1 verified fix · 2 call sites`, or
    `· No new findings`, or `· Nothing in scope`. Only what the change introduced is counted. Flagged (prflags.py): new-code
    problems with evidence, not measured. Questions (changequestions.py) are counted last and are never a finding."""
    new = sum(1 for r in results for f in r["new"] if f.get("proof") not in SMALL_PROOFS)
    worse = sum(len(r["worse"]) for r in results)
    fixes = verified_fixes(results)
    parts = ([f"{flagged} flagged"] if flagged else []) + ([f"{new} new"] if new else []) + ([f"{worse} worse"] if worse else [])
    if not parts:
        parts = ["Nothing in scope" if nothing_in_scope else "No new findings"]
    possible = sum(1 for r in results for f in r["new"] + r["worse"] if f.get("proof") == "possible")
    good = sum(1 for r in results for f in r["new"] + r["worse"] if f.get("proof") == "good_practice")
    minor = sum(1 for r in results for f in r["new"] if f.get("proof") in fixgroups.MINOR)
    if possible or good or minor:   # beside the proven count, never a fix: a size nobody stated, right at any size, too small
        parts.append(f"{fixes} proven" + (f" · {possible} possible" if possible else "")
                     + (f" · {good} {fixgroups.GOOD_PRACTICE.lower()}" if good else "") + (f" · {minor} minor" if minor else ""))
    elif fixes:
        sites = verified_sites(results)
        parts.append(f"{fixes} verified fix{'es' if fixes != 1 else ''} · {sites} call site{'s' if sites != 1 else ''}")
    from .kinds import is_bug      # a wrong result measured: its own figure, never inside the proven count
    bugs = sum(1 for r in results for f in r["new"] + r["worse"] if is_bug(f))
    if bugs:
        parts.append(f"{bugs} correctness bug{'s' if bugs != 1 else ''}")
    failures = [f for r in results for f in r["new"] + r["worse"] if f.get("reproduced")]
    if failures:
        parts.append(reproduction.counts(failures))
    from .kinds import is_scale
    scale = sum(1 for r in results for f in r["new"] + r["worse"] if is_scale(f))
    if scale:
        parts.append(f"{scale} fail{'' if scale != 1 else 's'} at scale")
    if questions:
        parts.append(f"{questions} question{'s' if questions != 1 else ''}")
    return "### CodeCop · " + " · ".join(parts)


def context_line(head_commit: str, base_branch: str, behind: dict | None, scope: dict | None, agent: dict) -> str:
    """`a1b2c3d` vs `main` scan of `9f8e7d6` (3 commits behind) · 14 call sites in scope of 212 · est. cost $1.84"""
    bits = []
    against = f"`{base_branch}`"
    if behind and behind.get("commit"):
        against += f" scan of {_code(str(behind['commit'])[:7])}"
        n, ahead = behind.get("commits"), behind.get("ahead")
        if isinstance(n, int) and n > 0:
            against += f" ({n} commit{'s' if n != 1 else ''} behind)"
        elif isinstance(ahead, int) and ahead > 0:
            against += f" ({ahead} commit{'s' if ahead != 1 else ''} past the branch point)"
        elif n == 0:
            against += " (at the branch point)"
    bits.append((f"{_code(head_commit[:7])} vs " if head_commit else "vs ") + against)
    if scope:
        bits.append(f"{scope.get('sites', 0):,} call sites in scope of {scope.get('sites_total', 0):,}")
    if agent.get("no_agent"):
        n = (scope or {}).get("sites")
        bits.append("Free look: rules and advisor" + (f", {n:,} call site{'s' if n != 1 else ''} not judged by the agent" if n else ", no agent"))
    elif agent.get("cost_usd") is not None:
        billed = agent.get("billing") == "api_key" and agent.get("key_of") != "codecop"
        bits.append(("cost" if billed else "est. cost") + f" ${agent['cost_usd']:.2f}")
    return " · ".join(bits)


def render(results: list[dict], *, base_branch: str, bases: dict[str, dict | None], scope: dict | None, agent: dict,
           fail_on: str, reasons: list[str], project: str, head_commit: str = "", behind: dict | None = None,
           flags: list[dict] | None = None, nothing_in_scope: bool = False, questions: list[dict] | None = None,
           questions_shown: int = 10, questions_more: int = 0, likely: list[dict] | None = None, left=None,
           cover: str = "", mostly_unread: bool = False, frontend: list[str] | None = None, proof: list[str] | None = None,
           look: list[dict] | None = None, unreviewed: list[dict] | None = None) -> str:
    """The pull-request comment. Its first line is the marker `codecop ci comment` finds it again by; the second the counts
    (new, worse, verified fixes), the third what was compared with what. `behind`: {commit, commits} of the base run.
    It leads with what the change introduced and stays short: what was there before, what was
    not asked, what is gone and the details of each proof row are on the console."""
    new = [f for r in results for f in r["new"]]
    worse = [f for r in results for f in r["worse"]]
    compared = [r for r in results if r["compared"]]
    several = len(results) > 1
    lines = [MARKER]
    if not compared:
        total = sum(r.get("head_findings", 0) for r in results)
        lines.append(f"### CodeCop · no run of `{base_branch}` to compare with")
        lines.append(context_line(head_commit, base_branch, None, scope, agent))
        lines.append(f"There is no completed run of `{base_branch}` for `{project}`, and the change's lines could not be read "
                     f"(no git checkout, or `{base_branch}` was not fetched), so nothing can be called new. "
                     f"This scan reported {total} finding{'s' if total != 1 else ''}.")
    else:
        head = headline(results, len(flags or []), nothing_in_scope, len(questions or []))
        if likely:
            word = f"{len(likely)} likely issue{'s' if len(likely) != 1 else ''}"
            head = head.replace("No new findings", word) if head.endswith("No new findings") else f"{head} · {word}"
        from . import prcomment as _pc     # leads the reviews disagree on, and leads never reviewed: counted, never "nothing"
        head = _pc.head_with(head, look or [], len(unreviewed or []))
        if mostly_unread and head.endswith("No new findings"):     # never "nothing" for what was not looked at
            head = head.replace("No new findings", "Nothing found in the part read; most of the change was not read")
        lines.append(head)
        lines.append(context_line(head_commit, base_branch, behind, scope, agent))
        if nothing_in_scope:
            lines.append(f"This change touches no database, regular expression or call code that CodeCop checks: none of the "
                         f"{(scope or {}).get('sites_total', 0):,} call sites is in a changed file, is reached from a changed "
                         f"function or reads a table whose definition changed, and no finding sits on a changed line.")
        against = []
        no_base = [r for r in compared if not bases.get(r["engine"])]
        for r in compared:
            if r in no_base:
                continue
            run = bases.get(r["engine"]) or {}
            link = (run.get("links") or {}).get("console")
            name = f"[{run.get('id', 'a local scan')}]({link})" if link else _code(run.get("id") or "a local scan")
            against.append(f"{name}{' (' + r['engine'] + ')' if several and r['engine'] else ''}"
                           + (f" at {_code(str(run.get('commit'))[:10])}" if run.get("commit") else ""))
        if against:
            lines.append(f"Compared with the latest run of `{base_branch}`: {', '.join(against)}.")
        missing = [r["engine"] for r in results if not r["compared"]]
        if missing:
            lines.append(f"No run of `{base_branch}` for {', '.join(missing)}: not compared.")
    # Keep context separate from the new/worse counts and gates.
    for key, title in (("disputed", "Worth a look · questions for the coding agent"),
                       ("already", "Pre-existing findings"), ("origin_unknown", "Origin unconfirmed")):
        rows = [f for r in results for f in r.get(key) or [] if not (frontend and f.get("kind") == "ui")]
        if rows:
            lines += ["", f"#### {title} · {len(rows)}"]
            for row in rows[:5]:
                question = f" · {row['question']}" if row.get("question") else ""
                lines.append(f"- {_where(row)} · {_cell(row.get('title'))}{question}")
            if len(rows) > 5:
                lines.append(f"- {len(rows) - 5} more in the scan report.")
    if cover:
        lines.append(cover)
    from . import prcomment as _pc
    if _pc.look_line(look or [], unreviewed or []):
        lines.append(_pc.look_line(look or [], unreviewed or []))
    lines += proof or []        # what the change must prove and what has none (proofs/ci.py), before the findings
    from . import prflags        # new-code problems first: flagged with evidence, apart from what the sandbox verified
    lines += prflags.lines(flags or [], several, _cell, _where, MAX_ROWS)
    from . import prcomment
    lines += prcomment.likely_lines(likely or [], _cell, _code)
    if frontend:        # the frontend part's own section (kinds/ui/show.py): its findings are not rows of the table below
        lines += frontend
        new = [f for f in new if f.get("kind") != "ui"]
    # checked and nothing to fix, minor fixes, one fix at several sites, what was there before, what is gone: on the console
    new = [f for f in new if f.get("proof") not in SMALL_PROOFS]
    if new:
        lines += ["", "#### New findings", "", "| Finding | Severity | Where | What | Result |", "|---|---|---|---|---|"]
        for f in new[:MAX_ROWS]:
            verdict = (fixgroups.PROOF_WORDS.get(f.get("proof") or "", "") if f.get("proof") in ("possible", "good_practice")
                       or (f["status"] == "verified" and f.get("proof") not in (None, "proven"))
                       else STATUS_WORDS.get(f["status"], f["status"])) + (f": {f['summary'][:110]}" if f.get("summary") else "")
            if f.get("reproduced"):
                verdict = reproduction.label(f)
            label = f["finding"] + (f" ({f['engine']})" if several and f["engine"] else "") + (f", also {', '.join(f['also'])}" if f.get("also") else "")
            lines.append(f"| {_cell(label)} | {_cell(f['severity'])} | {_where(f)} | {_cell(f['title'])} | {_cell(verdict)} |")
        if len(new) > MAX_ROWS:
            lines.append(f"\nand {len(new) - MAX_ROWS} more.")
        from .kinds.loop import wide
        for f in new[:MAX_ROWS]:        # a finding that lists its sites (the event-loop flags of one file): one entry, sites beneath
            listed = wide.site_lines({"loop": f}, code=_code) if f.get("sites") else []
            if listed:
                lines += ["", f"{_cell(f['finding'])} {_where(f)} {_cell(f['title'])}:"] + listed
    regressions = [f for f in worse if f.get("introduced") == "base_replay"]
    if regressions:
        lines += ["", "#### Additional failing cases"]
        lines.extend(f"- {_where(f)} · {_cell(f.get('title'))}" for f in regressions[:MAX_ROWS])
        worse = [f for f in worse if f.get("introduced") != "base_replay"]
    if worse:
        lines += ["", f"#### Queries that read more than on `{base_branch}`", "",
                  f"| Finding | Severity | Where | On `{base_branch}` | Now | |", "|---|---|---|---|---|---|"]
        for f in worse[:MAX_ROWS]:
            label = f["finding"] + (f" ({f['engine']})" if several and f["engine"] else "")
            lines.append(f"| {_cell(label)} | {_cell(f['severity'])} | {_where(f)} | {_cell(_reads(f['before']))} | "
                         f"{_cell(_reads(f['after']))} | {f['ratio']:.1f}x {'rows' if f['metric'] == 'read_rows' else 'bytes'}"
                         f"{', query edited' if f.get('query_edited') else ''} |")
        if len(worse) > MAX_ROWS:
            lines.append(f"\nand {len(worse) - MAX_ROWS} more.")
    if questions:
        from . import changequestions
        lines += changequestions.lines(questions, questions_shown, questions_more)
    lines.append("")
    notes = ["Each fix was run against the original on generated data and counts only if the results are identical. "
             "The figures compare runs: they are not production numbers."]
    if agent.get("cost_usd") is not None:
        amount = f"${agent['cost_usd']:.2f}"
        key_of = agent.get("key_of") or ""
        if agent.get("billing") == "api_key" and key_of == "codecop":
            notes.append(f"Agent est. cost {amount} at API rates.")        # CodeCop's own key paid: nothing billed to you
        elif agent.get("billing") == "api_key":
            notes.append(f"Agent cost {amount}, billed to {key_of or 'the API key'}.")
        else:
            notes.append(f"Agent est. cost {amount} at API rates (not billed per token).")
    if fail_on != "never":
        gate = f"Gate {GATE_WORDS[fail_on]}" if fail_on in GATE_WORDS else f"`--fail-on {fail_on}`"
        notes.append(f"{gate}: " + ("**failed** (" + "; ".join(reasons) + ")." if reasons else "passed."))
    if head_commit:
        notes.append(f"Commit {_code(head_commit[:10])}.")
    lines.append("<sub>" + " ".join(notes) + "</sub>")
    body = "\n".join(lines) + "\n"
    if len(body) > MAX_COMMENT_CHARS:
        body = body[:MAX_COMMENT_CHARS] + "\n\n(cut: the comment was too long)\n"
    return body


# a hosted job's billing source -> whose key paid ("qopt" is the stored code of CodeCop's own key)
KEY_OF = {"org": "your API key", "runner_key": "the runner's API key", "qopt": "codecop", "codecop": "codecop"}


def _agent(runs: list[dict]) -> dict:
    """Agent cost over every engine run, and how it was paid: `api_key` only when every run was. With the run budget's
    summary (findings.json `agent_budget`): the spend of the whole run and what it did not ask, by kind, with its estimate."""
    budgets = [r["findings"].get("agent_budget") for r in runs if isinstance(r["findings"].get("agent_budget"), dict)]
    costs = [(r["findings"].get("agent") or {}).get("cost_usd") for r in runs]
    costs = [c for c in costs if isinstance(c, (int, float))]
    if budgets:
        costs = [float(b.get("spent_usd") or 0) for b in budgets]
    modes = {(r["findings"].get("agent_budget") or {}).get("billing") or r["findings"].get("billing") or "" for r in runs}
    out = {"cost_usd": round(sum(costs), 4) if costs else None, "billing": "api_key" if modes == {"api_key"} else "plan" if modes == {"plan"} else ""}
    if out["billing"] == "api_key":
        # on a hosted runner the agent CLI sees a placeholder key; whose key the gateway puts on the calls is the job's
        # billing source (CODECOP_BILLING_SOURCE): the organisation's, the runner's, or CodeCop's own
        key_of = KEY_OF.get(os.environ.get("CODECOP_BILLING_SOURCE", "").strip(), "")
        if key_of:
            out["key_of"] = key_of
    if budgets:
        by_kind: dict[str, dict] = {}
        limited = 0
        for b in budgets:
            na = b.get("not_asked") or {}
            limited += int((na.get("usage_limit") or {}).get("items") or 0)
            for k, v in (na.get("by_kind") or {}).items():
                t = by_kind.setdefault(k, {"items": 0, "est_low_usd": 0.0, "est_high_usd": 0.0})
                t["items"] += int(v.get("items") or 0)
                t["est_low_usd"] = round(t["est_low_usd"] + float(v.get("est_low_usd") or 0), 2)
                t["est_high_usd"] = round(t["est_high_usd"] + float(v.get("est_high_usd") or 0), 2)
        out["budget_usd"] = budgets[0].get("budget_usd")
        out["not_asked"] = by_kind
        out["not_asked_limit"] = limited
        out["verified_fixes"] = sum(int(b.get("verified_fixes") or 0) for b in budgets)
        if all(b.get("no_agent") for b in budgets):
            out["no_agent"] = True
    return out


def behind_of(root: Path, bases: dict[str, dict | None], scope: dict | None) -> dict | None:
    """{commit, commits, ahead, rule, run}: the base run's commit; how many commits it is behind the merge base of this
    change (`commits`) and how many base-branch commits past it (`ahead`: the base moved on after the branch was made);
    the rule that chose it (`branch`, `commit_on_base`, or `local` for --base-out). Counts are None when git cannot tell
    (the commit was never fetched, or the scan was not a --changed-since scan)."""
    from . import changed
    run = next((b for b in bases.values() if b and b.get("commit")), None)
    if run is None:
        return None
    commit = str(run.get("commit"))
    merge_base = (scope or {}).get("base") or ""
    behind = ahead = None
    if merge_base:
        try:
            behind = int(changed._git(root, "rev-list", "--count", f"{commit}..{merge_base}").strip())
            ahead = int(changed._git(root, "rev-list", "--count", f"{merge_base}..{commit}").strip())
        except (changed.ChangedError, ValueError):
            behind = ahead = None
    return {"commit": commit, "commits": behind, "ahead": ahead, "rule": run.get("base_rule") or "local", "run": run.get("id")}


def _ci_settings(root: Path) -> dict:
    try:
        from .cli import load_config
        return load_config(root).get("ci") or {}
    except Exception:       # noqa: BLE001 -- a broken codecop.toml is said by the commands that read it
        return {}


@ci_app.command("compare")
def compare_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out_dir: Optional[Path] = typer.Option(None, "--out", help="Directory holding the scan. Default: its out dir in CodeCop's state dir, outside the repository"),
    base_branch: str = typer.Option("main", "--base-branch", help="The branch to compare with: its latest completed run on the console."),
    base_out: Optional[Path] = typer.Option(None, "--base-out", help="Compare with a scan in a local out dir instead of asking the console."),
    server: Optional[str] = typer.Option(None, "--server", help="Console URL. Default: CODECOP_SERVER or the saved one."),
    org: Optional[str] = typer.Option(None, "--org", help="Organisation slug. Default: the token's organisation."),
    project: Optional[str] = typer.Option(None, "--project", help="Project name on the console. Default: the repository's directory name."),
    fail_on: str = typer.Option("never", "--fail-on", help="Exit 3 when: `new_code` (the New code gate) a problem this change adds was "
                                "measured against the original, returned the same results and has a fix; "
                                "`new` a finding is new; `worse` a query reads more than on the base; "
                                "`any` either; `low`, `medium`, `high`, `critical` a new or worse finding has that severity or above. "
                                "`never` only reports."),
    markdown: Optional[Path] = typer.Option(None, "--markdown", help="Write the pull-request comment to this file."),
    json_out: Optional[Path] = typer.Option(None, "--json", help="Write the comparison as JSON to this file."),
    quiet: bool = typer.Option(False, "--quiet", help="Do not print the comment to stdout."),
    intended: list[str] = typer.Option([], "--intended", metavar="FUNCTION", help="A function whose result this change alters on "
                                       "purpose: no question is asked about it. Repeat for several."),
    require_proof: bool = typer.Option(False, "--require-proof", help="Exit 3 while a changed item that CodeCop can prove has "
                                       "no proof (the list `codecop ci proofs` wrote into the out dir). Approved rows, rows a person "
                                       "marked not needed and rows not checked yet never fail it. Off: rows without proof are only reported."),
) -> None:
    """Compare the scan in the out dir with the base branch: new findings, and queries whose cost got worse."""
    from . import changed
    from . import client as api
    from . import coverage as coverage_mod

    if fail_on not in FAIL_ON:
        err.print(f"[red]--fail-on must be one of {', '.join(FAIL_ON)}.[/red]")
        raise typer.Exit(2)
    root = path.resolve()
    scan_dir = out_dir or (statedir.default_out(root))
    runs = head_runs(scan_dir)
    if not runs:
        err.print(f"[red]No findings.json in {scan_dir}.[/red] Run `codecop scan` first; a scan that stopped early has nothing to compare.")
        raise typer.Exit(1)
    name = project or (runs[0]["findings"].get("repo") or {}).get("name") or root.name
    scope = changed.scope_of(scan_dir)
    scope_ids = set(scope["site_ids"]) if scope else None

    bases: dict[str, dict | None] = {}
    base_findings: dict[str, list | None] = {}
    base_share = None           # the base's judged share of the query and write sites (coverage.repository), for the comment's coverage line
    if base_out is not None:
        local = {r["engine"]: r for r in head_runs(base_out)}
        for r in runs:
            found = local.get(r["engine"])
            bases[r["engine"]] = {"id": str(base_out), "commit": (found["findings"].get("repo") or {}).get("commit", "")} if found else None
            base_findings[r["engine"]] = found["findings"].get("findings") or [] if found else None
        base_cov = coverage_mod.from_out_dir(base_out)
        base_share = base_cov["judged_share"] if base_cov else None
    else:
        url = api.server_url(server)
        token = api.load_token(url)
        if not token:
            err.print("[red]No console token.[/red] Set CODECOP_TOKEN to an organisation token with the `runs:read` scope.")
            raise typer.Exit(1)
        c = api.Client(url, token)
        try:
            slug = org_of(c, org or api.org_setting(api.load_settings()))
            for r in runs:
                run = base_run(c, slug, name, base_branch, r["engine"], root)
                bases[r["engine"]] = run
                base_findings[r["engine"]] = None
                if run is not None:
                    bundle = c.request("GET", f"/api/v1/orgs/{urllib.parse.quote(slug)}/runs/{urllib.parse.quote(run['id'])}/bundle", timeout=300)
                    base_findings[r["engine"]] = ((bundle or {}).get("findings") or {}).get("findings") or []
                    base_share = base_share if base_share is not None else \
                        (((bundle or {}).get("coverage") or {}).get("repository") or {}).get("judged_share")
        except api.ApiError as e:
            hint = " The token needs the `runs:read` scope." if e.status == 403 else ""
            err.print(f"[red]Could not read the base run from {url}:[/red] {e}.{hint}")
            raise typer.Exit(1)

    from . import scanparts     # `--parts`: a part this scan did not run is not compared (never "no longer reported")
    head_parts = next((r["findings"].get("parts") for r in runs if isinstance(r["findings"].get("parts"), dict)), None)
    shown = scanparts.shown_of(head_parts)
    if shown is not None:
        base_findings = {e: None if fs is None else [f for f in fs if scanparts.part_of_finding(f) in shown]
                         for e, fs in base_findings.items()}
    # the lines the change added or changed, exactly (no context): a finding beside a changed line is not the change's
    try:
        ref = (scope.get("base") or scope.get("ref")) if scope else base_ref_of(root, base_branch)
        lines = pr_hunks(root, ref, context=0) if ref else None
    except Exception:       # noqa: BLE001 -- no diff to read (not a git checkout): the fingerprints alone decide
        lines = None
    if lines:
        # a sparse checkout (a scan of some folders): a changed file it left out was not read, so nothing in it is gone
        out = left_out_of_checkout(root)
        lines = {f: v for f, v in lines.items() if f not in out}
    spans = site_spans(scan_dir)
    results = []
    counted: set = set()
    from . import prowner
    for r in runs:
        # whose each finding is: its cited path against the diff, the functions holding changed lines, the hunts' leads
        base_dir = (local.get(r["engine"]) or {}).get("dir") if base_out is not None else None
        owner = {"scope": prowner.scope(r["dir"]) or prowner.scope(scan_dir), "head": prowner.leads(r["dir"]) or prowner.leads(scan_dir),
                 "base": prowner.leads(base_dir) if base_dir else {}}
        res = compare(r["findings"].get("findings") or [], base_findings[r["engine"]], r["engine"], scope_ids,
                      set(scope.get("tables_changed") or ()) if scope else None, lines, spans, counted, owner, _site_ids(r["dir"]))
        res["head_findings"] = len(r["findings"].get("findings") or [])
        res["base_run"] = (bases[r["engine"]] or {}).get("id")
        results.append(res)
    reasons = threshold(results, fail_on)
    from .proofs import ci as proofci       # the change's proof list (`codecop ci proofs`): its own gate, whatever --fail-on is
    proof_doc = proofci.load(scan_dir)
    proof = proofci.gate(proof_doc.get("summary") or {"error": proof_doc.get("error") or "no summary"}, require_proof) if proof_doc else None
    reasons += (proof or {}).get("reasons") or []
    head_commit = (runs[0]["findings"].get("repo") or {}).get("commit", "")
    behind = behind_of(root, bases, scope)
    from . import changequestions, prflags
    base_ids = {f.get("id") for found in base_findings.values() for f in found or [] if f.get("id")}
    flags = prflags.collect(runs, lines, {f.get("id") for r in results for f in r["new"]}, _ci_settings(root),
                            skip_ids=base_ids, spans=spans)
    # nothing in scope: a scan scoped to the change (rank.json or scope.json `scope`) put no call site in scope, and no
    # finding of any kind (statements, calls, regular expressions, loops, clients) sits on a changed line
    on_changed = lines is not None and any(on_lines(*site_span(f, spans), lines)
                                           for r in runs for f in r["findings"].get("findings") or [])
    nothing_in_scope = bool(scope) and not scope.get("sites") and lines is not None and not on_changed and not flags \
        and not any(r["new"] or r["worse"] for r in results)
    # questions on the change: never a finding, never part of --fail-on (reasons is settled above)
    asked = changequestions.for_compare(root, scan_dir, _ci_settings(root), list(intended) + _intended_env(), head_commit)
    from . import prcomment
    import copy
    shown = copy.deepcopy(results)     # the comment's rows; the counts and the gate stay on every finding
    shown_flags, left = prcomment.fold(shown, flags)
    likely = prcomment.likely_rows(scan_dir, lines, on_lines, left)
    look = prcomment.look_rows(scan_dir, lines, on_lines)
    unreviewed = prcomment.unreviewed_rows(scan_dir, lines, on_lines) + [
        {"lead": f.get("finding"), "file": f.get("file"), "line": f.get("line"), "title": f.get("title"), "why": "measured, review not run"}
        for r in results for f in r.get("not_reviewed") or []]
    cov = prcomment.coverage(scan_dir, lines, scope) if scope else None
    short = bool(_agent(runs).get("not_asked") or _agent(runs).get("stopped_by_budget"))
    body = render(shown, base_branch=base_branch, bases=bases, scope=scope, agent=_agent(runs), fail_on=fail_on, reasons=reasons,
                  project=name, head_commit=head_commit, behind=behind, flags=shown_flags, nothing_in_scope=nothing_in_scope,
                  questions=asked["ask"], questions_shown=changequestions.settings_of(_ci_settings(root))["questions_max_shown"],
                  questions_more=asked["more"], likely=likely, left=left, cover=prcomment.coverage_text(cov, short),
                  mostly_unread=prcomment.mostly_unread(cov), frontend=_frontend_lines(runs, scan_dir),
                  proof=proofci.section(proof, _cell, _code), look=look, unreviewed=unreviewed)
    body = add_to_comment(body, scanparts.pr_line(head_parts)) if scanparts.pr_line(head_parts) else body
    body = add_to_comment(body, prcomment.budget_line(runs)) if prcomment.budget_line(runs) else body
    stopped = prcomment.incomplete(runs, scan_dir)     # a step that could not finish (a full disk, a crash) is said, not hidden
    body = add_to_comment(body, prcomment.incomplete_line(stopped)) if stopped else body
    head_cov = coverage_mod.from_out_dir(scan_dir)
    if head_cov and not (scope and cov):     # a pull request says its own coverage of the change (prcomment.coverage_text)
        # a scan scoped to the change judges only what it touches: its share is not comparable with the base's full scan,
        # so no "-25.0" on a pull request that changed no query
        comparable = base_share is not None and not scope
        body = coverage_line(body, coverage_mod.one_line(head_cov, {"judged_share": base_share} if comparable else None))
    summary = {"schema_version": 1, "tool_version": __version__, "project": name, "base_branch": base_branch, "fail_on": fail_on,
               "failed": bool(reasons), "reasons": reasons, "exit_code": EXIT_THRESHOLD if reasons else 0,
               "new": sum(len(r["new"]) for r in results), "worse": sum(len(r["worse"]) for r in results), "flagged": flags,
               "likely": likely, "worth_a_look": look, "not_reviewed": unreviewed, "comment_left_out": dict(left), "change_coverage": cov,
               "questions": asked["ask"], "questions_not_asked": asked["quiet"],
               "verified_fixes": verified_fixes(results), "verified_call_sites": verified_sites(results),
               "already_there": sum(r["already_there"] for r in results), "new_fine": sum(r["new_fine"] for r in results),
               "nothing_in_scope": nothing_in_scope, "incomplete": stopped, "introduced_by": ("base_run_and_changed_lines" if any(bases.values()) else "changed_lines") if lines is not None else "base_run",
               "head_commit": head_commit, "base": behind, "parts": head_parts,
               "gone": sum(len(r["gone"]) for r in results), "compared": any(r["compared"] for r in results),
               "scope": {k: v for k, v in scope.items() if k != "site_ids"} if scope else None, "agent": _agent(runs), "engines": results,
               # the proof list's counts, rows without proof and gate (proofs/ci.py judge); null: no list was built
               "proof": proof,
               # what the check spent on what: the agent's review (est.), and the proof step (0 unless a model picked the
               # questions in this job)
               "spent": {"review_usd": _agent(runs).get("cost_usd"),
                         "proof_usd": float(((proof or {}).get("ran") or {}).get("spent_usd") or 0.0) if proof else None,
                         "proof_rows_run": ((proof or {}).get("ran") or {}).get("rows")},
               "coverage": {"judged_share": head_cov["judged_share"], "judged_measured_share": head_cov["judged_measured_share"],
                            "sites": head_cov["sites"], "base_judged_share": base_share} if head_cov else None}
    if markdown is not None:
        markdown.parent.mkdir(parents=True, exist_ok=True)
        markdown.write_text(body)
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    if not quiet:
        from .proofs.brief import unlink        # no console publishes what is printed: its links are taken out
        print(unlink(body))
    if reasons:
        err.print(f"[red]--fail-on {fail_on}:[/red] {'; '.join(reasons)}.")
        raise typer.Exit(EXIT_THRESHOLD)


@ci_app.command("proofs")
def proofs_cmd(
    path: Path = typer.Argument(Path("."), help="Repository (a git checkout at the change's head)."),
    out_dir: Optional[Path] = typer.Option(None, "--out", help="The check's out dir: proofs.json and proofs/ are written here."),
    base: Optional[str] = typer.Option(None, "--base", help="The base the change is read against (for example origin/main)."),
    head: Optional[str] = typer.Option("HEAD", "--head", help="The change's head; it must be the commit checked out."),
    came: Optional[Path] = typer.Option(None, "--came", help="The proof records that came with the change (one a line). "
                                        "Default: <out>/proofs/came.jsonl when it is there; no file: none came."),
    own: Optional[Path] = typer.Option(None, "--own", help="CodeCop's own records of an earlier push of this change, as the "
                                       "console stored them from a job (one a line). Default: <out>/proofs/own.jsonl. A record "
                                       "saying `by: codecop` is taken from here only; in --came it is refused."),
    run_missing: bool = typer.Option(True, "--run/--no-run", help="Run the rows that have no proof (queries, indexes, loops, "
                                     "model calls; screens with a render profile). No model is asked for a row."),
    only_codecop_proof: bool = typer.Option(False, "--only-codecop-proof", help="Only CodeCop's own proof counts: a recording "
                                            "or an answer the agent made is not done (the hosted setting proof.only_codecop_proof)."),
    required: Optional[str] = typer.Option(None, "--required", help="Comma-separated: the asks that fail the pull-request check "
                                           "when proof is required and they are not answered (query_figures, event_loop, pattern, "
                                           "timeout, per_item, filter; the hosted setting proof.required). Default: [prove] required. "
                                           "\"none\": nothing."),
    query_ms: Optional[str] = typer.Option(None, "--query-ms", metavar="HOT,OTHER", help="A new query's time budget in ms: on a "
                                           "request or per-item path, and elsewhere (the hosted settings proof.query_ms_hot and "
                                           "proof.query_ms). Default: [prove] query_ms_hot and query_ms."),
    query_read_mb: Optional[str] = typer.Option(None, "--query-read-mb", metavar="HOT,OTHER", help="What a new query may read, in MB: "
                                                "on a request or per-item path, and elsewhere (the hosted settings proof.query_read_mb_hot "
                                                "and proof.query_read_mb). Default: [prove] query_read_mb_hot and query_read_mb."),
    query_memory_mb: Optional[float] = typer.Option(None, "--query-memory-mb", help="The memory a new query may use, in MB (the "
                                                    "hosted setting proof.query_memory_mb), on every engine. Default: [prove] query_memory_mb, "
                                                    "else 2000 on ClickHouse and 50 on other engines."),
    sizes_max: Optional[int] = typer.Option(None, "--sizes-max", help="How many new queries CodeCop runs at three sizes in this "
                                            "check (the hosted setting proof.ci_sizes_max). Default: [prove] ci_sizes_max."),
    sizes_max_rows: Optional[int] = typer.Option(None, "--sizes-max-rows", help="The most rows loaded into the table that grows "
                                                 "(the hosted setting proof.sizes_max_rows). Default: [prove] sizes_max_rows."),
) -> None:
    """What this change must prove, with the proof that came with it and CodeCop's own run of the rest: proofs.json."""
    from .proofs import change, ci as proofci
    root = path.resolve()
    scan_dir = out_dir or statedir.default_out(root)
    scan_dir.mkdir(parents=True, exist_ok=True)
    try:
        ms = [float(x) for x in (query_ms or "").split(",") if x.strip().replace(".", "", 1).isdigit()]
        mb = [float(x) for x in (query_read_mb or "").split(",") if x.strip().replace(".", "", 1).isdigit()]
        budgets = {**({"query_ms_hot": ms[0], "query_ms": ms[1]} if len(ms) == 2 and min(ms) > 0 else {}),
                   **({"query_read_mb_hot": mb[0], "query_read_mb": mb[1]} if len(mb) == 2 and min(mb) > 0 else {}),
                   **({"query_memory_mb": float(query_memory_mb)} if query_memory_mb and query_memory_mb > 0 else {}),
                   **({"ci_sizes_max": int(sizes_max)} if sizes_max is not None and sizes_max >= 0 else {}),
                   **({"sizes_max_rows": int(sizes_max_rows)} if sizes_max_rows and sizes_max_rows > 0 else {})}
        doc = proofci.run(root, scan_dir, base, head, came=came, own=own, run_missing=run_missing, only_codecop_proof=only_codecop_proof,
                          say=lambda text: print(text, flush=True),
                          budgets=budgets or None,
                          required=None if required is None else [x.strip() for x in required.split(",") if x.strip() and x.strip() != "none"])
    except change.ChangeError as e:
        (scan_dir / proofci.FILE).write_text(json.dumps({"schema_version": 1, "error": str(e)[:500]}))
        err.print(f"codecop: the change could not be read: {e}", markup=False, highlight=False)
        raise typer.Exit(1)
    s = doc["summary"]
    from .proofs import store as proofstore
    print(f"{proofstore.count_line(s)}: {s['by']['change']} recorded by the agent, {s['by']['codecop']} run by CodeCop. {s['coverage']}")


@ci_app.command("logic")
def logic_cmd(
    path: Path = typer.Argument(Path("."), help="Repository (a git checkout at the change's head)."),
    out_dir: Optional[Path] = typer.Option(None, "--out", help="The check's out dir: logic.json is written here, stored answers "
                                           "and call graphs under logic/. The pull request's title and description are read "
                                           "from logic/pr.json ({title, body}) when it is there."),
    base: str = typer.Option(..., "--base", help="The base the change is read against (for example origin/main)."),
    no_model: bool = typer.Option(False, "--no-model", help="No model: the entry points touched and the changed lines in each."),
) -> None:
    """The change's logic per entry point, before and after (archmap/change.py), for the pull-request job: logic.json. One
    model call when a model is set up for the check (CODECOP_LOGIC_USD caps it, else [logic] max_usd), none otherwise.
    Never fails the check: `codecop ci proofs` carries it into the proof list and `ci compare` gives it one line."""
    from .archmap import change as C
    root = path.resolve()
    scan_dir = out_dir or statedir.default_out(root)
    scan_dir.mkdir(parents=True, exist_ok=True)
    cfg = {}
    try:
        from .cli import load_config
        cfg = load_config(root)
    except Exception:       # noqa: BLE001 -- a broken codecop.toml: the defaults
        cfg = {}
    cap = os.environ.get("CODECOP_LOGIC_USD")
    if cap:
        try:
            cfg = {**cfg, "logic": {**(cfg.get("logic") or {}), "max_usd": max(float(cap), 0.0)}}
        except ValueError:
            pass
    try:
        rec = C.run_job(root, scan_dir, base, config=cfg, use_model=not no_model and os.environ.get("CODECOP_LOGIC") != "off",
                        log=lambda s: print(s, flush=True))
    except (C.ChangeError, subprocess.CalledProcessError, OSError) as e:
        C.save({"version": C.VERSION, "shown": False, "why": f"the change could not be read: {str(e)[:300]}"}, scan_dir / C.FILE)
        err.print(f"codecop: the logic change could not be read: {e}", markup=False, highlight=False)
        return
    line = C.comment_line(rec)
    print(line or f"No logic change: {rec.get('why') or 'nothing to describe'}.")


def _intended_env() -> list[str]:
    return [x.strip() for x in (os.environ.get("CODECOP_INTENDED") or "").split(",") if x.strip()]


@ci_app.command("questions")
def questions_cmd(
    path: Path = typer.Argument(Path("."), help="Repository to check."),
    changed_since: str = typer.Option(..., "--changed-since", metavar="REF", help="The base of the change, such as origin/main."),
    out_dir: Optional[Path] = typer.Option(None, "--out", help="Out dir: change_questions.json is written there. Default: its out dir in CodeCop's state dir, outside the repository"),
    intended: list[str] = typer.Option([], "--intended", metavar="FUNCTION", help="A function whose result changes on purpose. Repeat for several."),
    json_out: Optional[Path] = typer.Option(None, "--json", help="Write the questions as JSON to this file."),
) -> None:
    """Questions on a change: functions that give a different result than before for some inputs. Each changed Python
    function that can be run on its own is run as it was and as it is, in the isolated container, on generated inputs.
    Prints only differences; a function with none found is not mentioned. Exit code 0 always: a question is not a failure."""
    from . import changed, changequestions
    root = path.resolve()
    scan_dir = out_dir or (statedir.default_out(root))
    try:
        doc = changequestions.run(root, scan_dir, changed_since, _ci_settings(root))
    except changed.ChangedError as e:
        err.print(f"[red]--changed-since {changed_since}:[/red] {e}")
        raise typer.Exit(2)
    text = changequestions.change_text(root, doc.get("base") or "")
    ask, quiet = changequestions.to_ask(doc, text, list(intended) + _intended_env(), listing=True)
    on_pr = changequestions.to_ask(doc, text, list(intended) + _intended_env(), _ci_settings(root))[0]
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps({"schema_version": 1, "questions": [changequestions.public(q) for q in ask],
                                        "questions_not_asked": quiet}, indent=1, ensure_ascii=False))
    c = doc["counts"]
    print(f"{c['changed']} changed function{'s' if c['changed'] != 1 else ''} with the same signature, {c['ran']} run on generated inputs"
          + (f" (execution level {doc['exec_level']})" if doc.get("exec_level") and doc["exec_level"] == "replay" else "") + ".")
    print("\n".join(changequestions.lines(ask, max(len(ask), 1))).strip() or "No question to ask.")
    if ask and not on_pr:
        print("None of these is asked on the pull request: its title, description and commit messages do not say it keeps "
              "behaviour (a refactor, a cleanup, a rename; `[ci] questions_when = \"always\"` asks on every pull request).")
    elif len(on_pr) < len(ask):
        print(f"The pull request is asked about {len(on_pr)} of them ([ci] questions_asked).")
    for q in quiet:
        print(f"Not asked: {q['function']} ({'marked intended' if q['why'] == 'intended' else 'the change names it'}).")


def site_spans(out_dir: Path) -> dict[str, int]:
    """{call site id: its last line} from the scan's inventory: a statement spans lines, and a change to any of them is a
    change to it."""
    for path in [out_dir / "inventory.json", *sorted(out_dir.glob("*/inventory.json"))]:
        try:
            sites = json.loads(path.read_text()).get("call_sites") or []
        except (OSError, ValueError, AttributeError):
            continue
        return {s["id"]: int(s["end_line"]) for s in sites if s.get("id") and isinstance(s.get("end_line"), int)}
    return {}


def coverage_line(body: str, line: str) -> str:
    """The repository coverage line ("coverage 60.0% of 1,000 query and write sites (… measured), -0.4") above the comment's
    closing notes (`<sub>`)."""
    rows = [r for r in body.split("\n") if not r.startswith("coverage ")]
    at = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith("<sub>")), len(rows))
    rows[at:at] = [line, ""]
    return "\n".join(rows)


# ---- inline suggestions ----------------------------------------------------------------------

SUGGEST_FILE = "suggestions.json"
DIFF_CONTEXT = 3            # GitHub's pull-request diff: a review comment may sit on a changed line or its 3 lines of context


def left_out_of_checkout(root: Path) -> set[str]:
    """Tracked files a sparse checkout left out of the working tree (git's skip-worktree bit); empty otherwise."""
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-t", "-z"], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return set()
    return {e[2:] for e in out.decode("utf-8", "replace").split("\0") if e.startswith("S ")}


def pr_hunks(root: Path, ref: str, context: int = DIFF_CONTEXT) -> dict[str, list[tuple[int, int]]]:
    """{file: [(first, last)]}: the head-side line ranges of each hunk of the pull request's diff (merge base of `ref` and
    HEAD, to HEAD), as GitHub shows it. A suggestion can only be placed inside one of these."""
    from . import changed
    base = changed._git(root, "merge-base", ref, "HEAD").strip()
    files: dict[str, list[tuple[int, int]]] = {}
    current, old_left, new_left = None, 0, 0
    for line in changed._git(root, "diff", f"--unified={context}", "--no-color", "--no-ext-diff", "--relative", "-M", base, "HEAD",
                             "--", ".").splitlines():
        if old_left > 0 or new_left > 0:        # inside a hunk: a changed line may itself start with `+++ ` or `@@`
            tag = line[:1]
            if tag in (" ", ""):
                old_left, new_left = old_left - 1, new_left - 1
            elif tag == "-":
                old_left -= 1
            elif tag == "+":
                new_left -= 1
            continue
        if line.startswith("+++ "):
            name = line[4:].strip()
            current = None if name == "/dev/null" else name[2:] if name.startswith("b/") else name
            continue
        m = changed.HUNK.match(line)
        if m:
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            start, count = int(m.group(2)), int(m.group(3)) if m.group(3) is not None else 1
            new_left = count
            if current is not None and count > 0:
                files.setdefault(current, []).append((start, start + count - 1))
    return files


def replaced_lines(diff: str) -> list[dict]:
    """The changes of a unified diff (`codecop apply`'s code.diff) as {path, start_line, line, replacement}: the old-side lines
    one change replaces, first to last, and the text that stands in their place. Lines between two changes of one hunk are
    carried in the replacement unchanged. A change that only inserts lines has nothing to replace and is left out."""
    out: list[dict] = []
    path = ""
    old_no = 0
    group: dict | None = None
    pending_context: list[str] = []

    def close() -> None:
        nonlocal group
        if group and group["first"] is not None:
            out.append({"path": path, "start_line": group["first"], "line": group["last"], "replacement": "".join(group["new"])})
        group = None

    for raw in diff.splitlines(keepends=True):
        if raw.startswith("+++ "):
            name = raw[4:].strip()
            path = name[2:] if name.startswith("b/") else name
            continue
        if raw.startswith("--- "):
            continue
        m = re.match(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", raw)
        if m:
            close()
            old_no = int(m.group(1))
            pending_context = []
            continue
        if raw.startswith("\\"):
            continue
        tag, text = raw[:1], raw[1:]
        if tag == " ":
            if group is not None:
                pending_context.append(text)
            old_no += 1
        elif tag == "-":
            if group is None:
                group = {"first": None, "last": None, "new": []}
            elif pending_context:
                group["new"] += pending_context
            pending_context = []
            group["first"] = old_no if group["first"] is None else group["first"]
            group["last"] = old_no
            old_no += 1
        elif tag == "+":
            if group is None:
                group = {"first": None, "last": None, "new": []}
            elif pending_context:
                group["new"] += pending_context
            pending_context = []
            group["new"].append(text)
    close()
    # Several changes in one hunk: one suggestion from the first replaced line to the last, context between them kept.
    merged: list[dict] = []
    for c in out:
        if merged and merged[-1]["path"] == c["path"] and c["start_line"] - merged[-1]["line"] <= 2 * DIFF_CONTEXT:
            merged[-1] = {**merged[-1], "line": c["line"], "replacement": merged[-1]["replacement"] + c["replacement"]}
        else:
            merged.append(c)
    return merged


def _proof(finding: dict) -> dict | None:
    """{metric, before, after} of the finding's verified variant at the largest scale the sandbox measured."""
    best = next((v for v in finding.get("variants") or [] if v.get("verdict") == "win"), None)
    last = ((best or {}).get("scales") or [None])[-1] or {}
    b, v = last.get("baseline") or {}, last.get("variant") or {}
    for key, metric in (("read_rows", "rows read"), ("read_bytes", "bytes read")):
        if isinstance(b.get(key), (int, float)) and isinstance(v.get(key), (int, float)):
            return {"metric": metric, "before": b[key], "after": v[key]}
    return None


# What a fix costs besides its gain (report.TRADEOFF_LABEL). `code_change` is how a rewrite is delivered (the suggestion
# itself), not a cost of it: a rewrite whose only "trade-off" is that it changes code is a plain verified win.
DELIVERY_ONLY = {"code_change"}


def trade_offs(variant: dict) -> list:
    """The variant's real trade-offs: those that make it a trade-off, not a win (changes results, needs a setting, ...)."""
    return [t for t in variant.get("tradeoffs") or [] if t not in DELIVERY_ONLY]


def _rewrite_patch(findings_doc: dict, finding: dict, root: Path) -> dict | None:
    """The code change for the finding's best sandbox-verified rewrite (no trade-off), made by `codecop apply`'s own planner
    (apply.plan_finding: the same exact-location rules as `codecop apply`). Used when apply planned a schema change for the
    finding (an index or projection won by more) but a rewrite was verified too: the rewrite can be suggested on the
    diff, the schema change is counted and linked. None when there is no such variant or apply could not place it."""
    variant = next((v for v in finding.get("variants") or []
                    if v.get("kind") == "rewrite" and v.get("verdict") == "win" and not trade_offs(v)), None)
    if variant is None:
        return None
    from .apply import plan_finding
    try:
        entry = plan_finding(findings_doc, finding, variant, catalog=None, bench=None, rank=None, inventory=None, repo=root)
    except Exception:  # noqa: BLE001 - apply refusing to plan is "not located", never a failed command
        return None
    patch = entry.get("patch") or {}
    return patch if patch.get("diff") else None


def _site_in_diff(finding: dict, hunks: dict) -> bool:
    """Whether the finding's call site is on a line of the pull request's diff (a hunk of its file)."""
    site = finding.get("site") if isinstance(finding.get("site"), dict) else {}
    line = site.get("line")
    return isinstance(line, int) and any(lo <= line <= hi for lo, hi in hunks.get(str(site.get("file") or ""), []))


def suggestions(root: Path, out_dir: Path, ref: str) -> dict:
    """suggestions.json for a scan whose `codecop apply` ran: one entry per sandbox-verified rewrite whose code change
    replaces lines that are all inside one hunk of the pull request's diff. The code change is apply's
    code.diff; when apply chose a schema change for a finding that also has a verified rewrite, the rewrite's change is
    made with apply's own planner. Everything not suggested is counted in `skipped` by why: not verified (or a
    trade-off), not located exactly in the code, outside the diff; `schema_change` counts the schema changes (linked in
    the comment, never inline) of findings whose call site is on a line of the pull request's diff, whether or not a
    rewrite of the same finding was suggested. An advisor's table suggestion (no finding of its own) and a finding
    elsewhere in the repository come from the whole scan, not from the pull request: never counted here."""
    import hashlib
    hunks = pr_hunks(root, ref)
    entries: list[dict] = []
    skipped = {"not_verified": 0, "trade_off": 0, "no_exact_location": 0, "outside_diff": 0, "schema_change": 0}
    not_suggested: list[dict] = []

    def why(key: str, fid: str, reason: str) -> None:
        skipped[key] += 1
        not_suggested.append({"finding_id": fid, "engine": run["engine"], "why": key, "reason": reason})

    for run in head_runs(out_dir):
        doc = run["findings"]
        findings = {f.get("finding"): f for f in doc.get("findings") or []}
        plan_path = run["dir"] / "apply" / "plan.json"
        plans = {p.get("finding"): p for p in (json.loads(plan_path.read_text()).get("plans") or [])} if plan_path.exists() else {}
        for fid, finding in findings.items():
            if (finding.get("kind") or "query") != "query":
                continue
            if finding.get("status") != "verified":
                skipped["not_verified"] += 1
                continue
            plan = plans.get(fid) or {}
            variant = plan.get("variant") or {}
            migration = "migration" in (plan.get("delivery") or "") and variant.get("verdict") == "win"
            if migration and _site_in_diff(finding, hunks):
                skipped["schema_change"] += 1
            patch = None
            diff_file = run["dir"] / "apply" / plan.get("dir", "") / "code.diff"
            traded = bool(plan and not migration and trade_offs(variant))
            if plan and not migration and variant.get("verdict") == "win" and not traded \
                    and (plan.get("patch") or {}).get("diff") and diff_file.exists():
                patch = {**plan["patch"], "diff": diff_file.read_text()}
            else:
                patch = _rewrite_patch(doc, finding, root)
            if patch is None:
                if traded:
                    why("trade_off", fid, "the verified rewrite is a trade-off: " + "; ".join(map(str, trade_offs(variant)))[:200])
                elif not migration:
                    why("no_exact_location" if plan else "not_verified", fid,
                        (plan.get("patch") or {}).get("reason") or ("apply wrote no code change" if plan else "apply planned nothing"))
                continue
            changes = replaced_lines(patch["diff"])
            if len(changes) != 1:
                why("no_exact_location", fid, f"the code change has {len(changes)} separate places, not one")
                continue
            c = changes[0]
            if not any(lo <= c["start_line"] and c["line"] <= hi for lo, hi in hunks.get(c["path"], [])):
                why("outside_diff", fid, f"{c['path']}:{c['start_line']}-{c['line']} is not in the pull request's diff")
                continue
            entries.append({"finding_id": fid, "fingerprint": finding.get("id") or "", "engine": run["engine"],
                            "title": finding.get("title") or "", "path": c["path"], "start_line": c["start_line"], "line": c["line"],
                            "replacement": c["replacement"],
                            "variant_hash": hashlib.sha256((patch.get("new_sql") or c["replacement"]).encode()).hexdigest()[:8],
                            "proof": _proof(finding)})
    return {"schema_version": 1, "tool_version": __version__, "ref": ref, "suggestions": entries, "skipped": skipped,
            "not_suggested": not_suggested}


def suggest_line(doc: dict) -> str:
    """The comment's line about what was suggested on the diff and what was not inline (schema changes)."""
    s = doc.get("skipped") or {}
    bits = [f"Suggested on the diff: {len(doc.get('suggestions') or [])}"]
    if s.get("schema_change"):
        bits.append(f"Schema changes: {s['schema_change']} (open in CodeCop)")
    return " · ".join(bits)


def _frontend_lines(runs: list[dict], scan_dir: Path) -> list[str]:
    """The frontend part's section of the comment (kinds/ui/show.py): shown problems ranked, the rest behind "more",
    predictions no probe showed under "not proven"."""
    from .kinds.ui import show, states as ui_states
    found = [f for r in runs for f in r["findings"].get("findings") or [] if f.get("kind") == "ui"]
    return show.comment_lines(found, ui_states.load(scan_dir), _cell, _code)


def add_to_comment(body: str, line: str) -> str:
    """`line` placed above the comment's closing notes (`<sub>`), replacing a line written there before."""
    rows = [r for r in body.split("\n") if not r.startswith("Suggested on the diff:")]
    at = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith("<sub>")), len(rows))
    rows[at:at] = [line, ""]
    return "\n".join(rows)


@ci_app.command("suggest")
def suggest_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned, checked out at the pull request's head."),
    out_dir: Optional[Path] = typer.Option(None, "--out", help="Directory holding the scan and `codecop apply`'s plans. Default: its out dir in CodeCop's state dir, outside the repository"),
    changed_since: str = typer.Option(..., "--changed-since", help="The base the pull request is compared with, e.g. origin/main."),
    json_out: Optional[Path] = typer.Option(None, "--json", help=f"Write the suggestions here. Default: <out>/{SUGGEST_FILE}"),
    markdown: Optional[Path] = typer.Option(None, "--markdown", help="Add the 'Suggested on the diff' line to this comment "
                                            "(written by `codecop ci compare --markdown`)."),
) -> None:
    """Inline fixes for the pull request: each sandbox-verified rewrite whose code change lands on lines of the diff.

    Reads `codecop apply`'s code.diff files; writes suggestions.json. Posting them is the console's job (or a later step)."""
    from . import changed
    root = path.resolve()
    scan_dir = out_dir or (statedir.default_out(root))
    if not head_runs(scan_dir):
        err.print(f"[red]No findings.json in {scan_dir}.[/red] Run `codecop scan` and `codecop apply` first.")
        raise typer.Exit(1)
    try:
        doc = suggestions(root, scan_dir, changed_since)
    except changed.ChangedError as e:
        err.print(f"[red]Cannot read the pull request's diff:[/red] {e}")
        raise typer.Exit(2)
    target = json_out or (scan_dir / SUGGEST_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    if markdown is not None and markdown.exists() and (doc.get("suggestions") or (doc.get("skipped") or {}).get("schema_change")):
        markdown.write_text(add_to_comment(markdown.read_text(), suggest_line(doc)))       # nothing suggested: no line
    out.print(f"{len(doc['suggestions'])} suggestion(s) on the diff; skipped: "
              + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in doc["skipped"].items() if v) + f". Wrote {target}.",
              markup=False)


# ---- GitHub -------------------------------------------------------------------------------

class GitHubError(RuntimeError):
    pass


def _github(method: str, url: str, token: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"codecop/{__version__}", **({"Content-Type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        try:
            message = str(json.loads(e.read().decode("utf-8", "replace")).get("message", ""))[:200]
        except (ValueError, AttributeError):
            message = ""
        raise GitHubError(f"GitHub answered {e.code} to {method} {urllib.parse.urlsplit(url).path}" + (f": {message}" if message else "")) from e
    except urllib.error.URLError as e:
        raise GitHubError(f"cannot reach {urllib.parse.urlsplit(url).netloc}: {e.reason}") from e


def upsert_comment(api_url: str, repo: str, number: int, token: str, body: str, marker: str = MARKER,
                   *, evidence: str = "") -> tuple[str, dict]:
    """Update the comment that carries `marker`, or create it. ('updated' | 'created', the comment)."""
    from .proofs.github import MARKER as evidence_marker

    def combined(old: str = ""):
        scan, _, previous = old.partition(evidence_marker)
        kept = evidence or (evidence_marker + previous if previous else "")
        text = (body or scan or marker).rstrip()
        return text + ("\n\n" + kept if kept else "")

    base = f"{api_url.rstrip('/')}/repos/{repo}"
    for page in range(1, 31):
        comments = _github("GET", f"{base}/issues/{number}/comments?per_page=100&page={page}", token) or []
        for c in comments:
            if marker in (c.get("body") or ""):
                return "updated", _github("PATCH", f"{base}/issues/comments/{c['id']}", token, {"body": combined(c["body"])}) or {}
        if len(comments) < 100:
            break
    return "created", _github("POST", f"{base}/issues/{number}/comments", token, {"body": combined()}) or {}


def _pull_number() -> int | None:
    """The pull request a GitHub Actions job runs for: from the event file, else from refs/pull/<n>/merge."""
    path = os.environ.get("GITHUB_EVENT_PATH")
    if path and Path(path).exists():
        try:
            event = json.loads(Path(path).read_text())
            number = (event.get("pull_request") or {}).get("number") or event.get("number")
            if isinstance(number, int):
                return number
        except ValueError:
            pass
    parts = (os.environ.get("GITHUB_REF") or "").split("/")
    return int(parts[2]) if len(parts) >= 3 and parts[1] == "pull" and parts[2].isdigit() else None


def _comment_token(token_env: str, api_url: str) -> str:
    token = os.environ.get(token_env) or ""
    if token or token_env != "GITHUB_TOKEN" or api_url != "https://api.github.com" or os.environ.get("GITHUB_ACTIONS"):
        return token
    try:
        result = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=10)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


@ci_app.command("comment")
def comment_cmd(
    file: Optional[Path] = typer.Option(None, "--file", help="The comment, as written by `codecop ci compare --markdown`."),
    repo: Optional[str] = typer.Option(None, "--repo", help="owner/name. Default: GITHUB_REPOSITORY."),
    pr: Optional[int] = typer.Option(None, "--pr", help="Pull request number. Default: from the GitHub Actions event."),
    api_url: Optional[str] = typer.Option(None, "--api-url", help="Default: GITHUB_API_URL, else https://api.github.com."),
    token_env: str = typer.Option("GITHUB_TOKEN", "--token-env", help="Name of the environment variable holding the GitHub token."),
    evidence: bool = typer.Option(False, "--evidence", help="Update the PR with local proof without a scan file. Requires --pr. Media uses a separate branch (contents:write)."),
    include_logs: bool = typer.Option(False, "--include-logs", help="Also publish reviewed UTF-8 log attachments."),
    base: Optional[str] = typer.Option(None, "--base", help="Base reference for --evidence."),
) -> None:
    """Post the comparison on the pull request, or update the comment a previous push posted. One comment per pull request."""
    from .proofs import github, change, push
    from .proofs.brief import unlink
    api_url = (api_url or os.environ.get("GITHUB_API_URL") or github.API).rstrip("/")
    if evidence and (file or pr is None or api_url != github.API):
        raise typer.BadParameter("Use --evidence --pr N without --file, on GitHub.com.")
    if not evidence and not file:
        raise typer.BadParameter("Use --file for the scan comment or --evidence --pr N for local proof.")
    root = Path.cwd()
    repo = repo or os.environ.get("GITHUB_REPOSITORY") or (push.team_remote_name(root) if evidence else "")
    number = pr if isinstance(pr, int) else _pull_number()
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or number is None or number < 1:
        err.print("[red]Which pull request?[/red] Pass --repo owner/name and --pr N (GitHub Actions sets both for pull_request events).")
        raise typer.Exit(2)
    token = _comment_token(token_env, api_url)
    if not token:
        err.print(f"[red]{token_env} is not set.[/red] The job needs `permissions: pull-requests: write`.")
        raise typer.Exit(1)
    body = ""
    if file:
        if not file.is_file():
            err.print(f"[red]No file {file}.[/red]")
            raise typer.Exit(2)
        body = unlink(file.read_text())
        if MARKER not in body:
            body = MARKER + "\n" + body
    section = ""
    scan_dir = file.parent if file else None
    if evidence or (api_url == github.API and github.available(root, scan_dir)):
        try:
            section = github.section(root, repo, number, token, base, include_logs, scan_dir)
        except (change.ChangeError, ValueError, OSError, GitHubError) as e:
            err.print(f"Local evidence omitted: {e}", markup=False)
            if evidence:
                raise typer.Exit(1)
    try:
        action, comment = upsert_comment(api_url, repo, number, token, body, evidence=section)
    except GitHubError as e:
        err.print(f"[red]Comment not posted:[/red] {e}")
        raise typer.Exit(1)
    out.print(f"Comment {action} on {repo}#{number}" + (f": {comment.get('html_url')}" if comment.get("html_url") else ""), markup=False)
