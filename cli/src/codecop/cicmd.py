"""`codecop ci`: what a CI job needs after `codecop scan`.

    codecop ci compare   the scan in the out dir against the base branch's latest run on the console:
                      which findings are new, which queries read more than before. Writes the
                      pull-request comment and sets the exit code from --fail-on.
    codecop ci comment   post that comment on the pull request, or update the one posted before.

Credentials come from the environment and are never printed: CODECOP_TOKEN (an organisation token with
`runs:read`) for the console, GITHUB_TOKEN for the comment.

Exit codes: 0 nothing over the threshold (or `--fail-on never`), 1 the command itself failed
(no findings to read, console or GitHub unreachable), 2 wrong usage, 3 the threshold was crossed.
"""

from __future__ import annotations

import json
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

from . import __version__, fixgroups

ci_app = typer.Typer(add_completion=False, no_args_is_help=True,
                     help="For CI: compare a scan with the base branch, and keep one pull-request comment up to date.")
out = Console()
err = Console(stderr=True)

MARKER = "<!-- codecop-scan -->"
EXIT_THRESHOLD = 3
SEVERITIES = ("low", "medium", "high", "critical")
FAIL_ON = ("never", "new", "worse", "any") + SEVERITIES
WORSE_RATIO = 1.15          # the benchmark's own rule: reading more than 115% of before is worse
MAX_COMMENT_CHARS = 60000   # GitHub refuses a comment body over 65,536 characters
MAX_ROWS = 25               # findings listed per table; the rest are counted


# ---- reading the scan -------------------------------------------------------------------

def head_runs(out_dir: Path) -> list[dict]:
    """The engine runs an out dir holds: one for a single-engine scan, one per engine directory otherwise."""
    dirs = [out_dir]
    index = out_dir / "engines.json"
    if index.exists():
        dirs = [out_dir / e["dir"] for e in json.loads(index.read_text()).get("engines") or []]
    runs = []
    for d in dirs:
        path = d / "findings.json"
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        runs.append({"engine": data.get("engine") or "", "dir": d, "findings": data})
    return runs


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
    return {"finding": f.get("finding", ""), "id": f.get("id", ""), "title": f.get("title", ""), "severity": f.get("severity", ""),
            "status": f.get("status", ""), "summary": f.get("summary", ""), "engine": engine,
            "file": site.get("file", ""), "line": site.get("line"), "symbol": site.get("symbol", ""),
            # the fix it shares with other findings, if any (fixgroups.py); only a proven finding is a verified fix (a
            # trade-off, or reads verified with the insert side not measured, is not)
            "fix": {k: fix[k] for k in ("key", "label", "text")} if fix else None, "trade_off": fixgroups.is_trade_off(f),
            "proof": fixgroups.proof_state(f)}


def compare(head: list[dict], base: list[dict] | None, engine: str = "", scope_ids: set[str] | None = None,
            tables_changed: set[str] | None = None) -> dict:
    """New findings and queries that got worse, for one engine. Findings are matched by `id`: the call site's
    fingerprint (its SQL, file and function), which does not move when lines above it do.

    `base` None: there is nothing to compare with, so nothing is called new or worse.
    A query "got worse" when both runs benchmarked it and it now reads more than WORSE_RATIO times what it read
    on the base, in rows or in bytes. The two sandboxes may have built the table at different sizes, so when
    both know the table's size the comparison is of the share of the table read.
    `tables_changed` (a --changed-since scan: the tables whose definition the change touched): a query whose SQL is the
    same, on tables the change did not touch, measured on tables built at another size, is not called worse. Nothing in
    the change can make it read more; the share of a small table read does not scale (ClickHouse reads whole granules)."""
    touched = {str(t).replace('"', "").split(".")[-1].lower() for t in tables_changed or ()}
    result = {"engine": engine, "compared": base is not None, "new": [], "worse": [], "gone": [], "unchanged": 0}
    if base is None:
        return result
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
        if old is None:
            result["new"].append(_row(f, engine))
            continue
        now_cost, old_cost = _cost(f), _cost(old)
        ratio, metric = None, ""
        resized = bool(now_cost and old_cost and now_cost["table_rows"] and old_cost["table_rows"]
                       and now_cost["table_rows"] != old_cost["table_rows"])
        if tables_changed is not None and not edited and resized \
                and not touched & {str(t).replace('"', "").split(".")[-1].lower() for t in f.get("tables") or []}:
            result["unchanged"] += 1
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
        if ratio is not None and ratio > WORSE_RATIO:
            result["worse"].append({**_row(f, engine), "metric": metric, "ratio": round(ratio, 3), "before": old_cost, "after": now_cost,
                                    "query_edited": edited})
        else:
            result["unchanged"] += 1
    # A base finding the scan could have reported again and did not. In a --changed-since scan only the
    # call sites in scope count: the rest were not looked at.
    for fid, f in before.items():
        if fid not in seen and (scope_ids is None or fid in scope_ids):
            result["gone"].append(_row(f, engine))
    return result


def threshold(results: list[dict], fail_on: str) -> list[str]:
    """Why the threshold was crossed, as short reasons; empty when it was not."""
    new = [f for r in results for f in r["new"]]
    worse = [f for r in results for f in r["worse"]]
    reasons = []
    if fail_on in ("new", "any") and new:
        reasons.append(f"{len(new)} new finding{'s' if len(new) != 1 else ''}")
    if fail_on in ("worse", "any") and worse:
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


STATUS_WORDS = {"verified": "Verified win", "unverified": "Unverified", "no_change": "No change", "rejected": "Rejected",
                "failed": "Not benchmarked"}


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


def headline(results: list[dict], flagged: int = 0) -> str:
    """The comment's heading, counts first: `### CodeCop · 2 flagged · 2 new · 1 worse · 1 verified fix · 2 call sites`, or
    `· No new findings`. Flagged (prflags.py): new-code problems with evidence, not sandbox-verified."""
    new = sum(len(r["new"]) for r in results)
    worse = sum(len(r["worse"]) for r in results)
    fixes = verified_fixes(results)
    parts = ([f"{flagged} flagged"] if flagged else []) + ([f"{new} new"] if new else []) + ([f"{worse} worse"] if worse else [])
    if not parts:
        parts = ["No new findings"]
    if fixes:
        sites = verified_sites(results)
        parts.append(f"{fixes} verified fix{'es' if fixes != 1 else ''} · {sites} call site{'s' if sites != 1 else ''}")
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
           flags: list[dict] | None = None) -> str:
    """The pull-request comment. Its first line is the marker `codecop ci comment` finds it again by; the second the counts
    (new, worse, verified fixes), the third what was compared with what. `behind`: {commit, commits} of the base run."""
    new = [f for r in results for f in r["new"]]
    worse = [f for r in results for f in r["worse"]]
    gone = [f for r in results for f in r["gone"]]
    compared = [r for r in results if r["compared"]]
    several = len(results) > 1
    lines = [MARKER]
    if not compared:
        total = sum(r.get("head_findings", 0) for r in results)
        lines.append(f"### CodeCop · no run of `{base_branch}` to compare with")
        lines.append(context_line(head_commit, base_branch, None, scope, agent))
        lines.append(f"The console has no completed run of `{base_branch}` for `{project}` yet, so nothing can be called new. "
                     f"This scan reported {total} finding{'s' if total != 1 else ''}. A scheduled scan of `{base_branch}` creates the base.")
    else:
        lines.append(headline(results, len(flags or [])))
        lines.append(context_line(head_commit, base_branch, behind, scope, agent))
        against = []
        for r in compared:
            run = bases.get(r["engine"]) or {}
            link = (run.get("links") or {}).get("console")
            name = f"[{run.get('id', 'a local scan')}]({link})" if link else _code(run.get("id") or "a local scan")
            against.append(f"{name}{' (' + r['engine'] + ')' if several and r['engine'] else ''}"
                           + (f" at {_code(str(run.get('commit'))[:10])}" if run.get("commit") else ""))
        lines.append(f"Compared with the latest run of `{base_branch}`: {', '.join(against)}.")
        missing = [r["engine"] for r in results if not r["compared"]]
        if missing:
            lines.append(f"No run of `{base_branch}` for {', '.join(missing)}: not compared.")
    if scope:
        by = scope.get("by_reason") or {}
        tables = scope.get("tables_changed") or []
        lines.append(f"Scanned what this change touches: {scope.get('sites', 0):,} of {scope.get('sites_total', 0):,} call sites "
                     f"({by.get('changed_file', 0):,} in {scope.get('files_changed', 0):,} changed files, "
                     f"{by.get('reached_from_changed_code', 0):,} reached from {scope.get('functions_changed', 0):,} changed functions"
                     + (f", {by.get('table_definition_changed', 0):,} reading {len(tables):,} table{'s' if len(tables) != 1 else ''} "
                        f"whose definition changed" if tables else "")
                     + "). The rest of the repository was not ranked.")
    from . import prflags        # new-code problems first: flagged with evidence, apart from what the sandbox verified
    lines += prflags.lines(flags or [], several, _cell, _where, MAX_ROWS)
    if new:
        lines += ["", "#### New findings", "", "| Finding | Severity | Where | What | Sandbox result |", "|---|---|---|---|---|"]
        for f in new[:MAX_ROWS]:
            verdict = (fixgroups.PROOF_WORDS.get(f.get("proof") or "", "") if f["status"] == "verified" and f.get("proof") not in (None, "proven")
                       else STATUS_WORDS.get(f["status"], f["status"])) + (f": {f['summary'][:110]}" if f.get("summary") else "")
            label = f["finding"] + (f" ({f['engine']})" if several and f["engine"] else "")
            lines.append(f"| {_cell(label)} | {_cell(f['severity'])} | {_where(f)} | {_cell(f['title'])} | {_cell(verdict)} |")
        if len(new) > MAX_ROWS:
            lines.append(f"\nand {len(new) - MAX_ROWS} more.")
    shared = sorted((g for g in _fix_groups(results).values() if len(g["sites"]) > 1), key=lambda g: -len(g["sites"]))
    if shared:
        lines += ["", "#### One fix, several call sites", "", "| Fix | Verified at |", "|---|---|"]
        for g in shared[:MAX_ROWS]:
            at = ", ".join(_code(f"{file}:{line}" if line else str(file)) for file, line in g["sites"][:8] if file != "#")
            more = len(g["sites"]) - min(len(g["sites"]), 8)
            lines.append(f"| {_cell(g['label'])}: {_cell(_code(g['text'][:160]))} | {len(g['sites'])} call sites: {_cell(at)}"
                         + (f" and {more} more" if more else "") + " |")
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
    if gone:
        lines += ["", f"<details><summary>No longer reported: {len(gone)}</summary>", ""]
        lines += [f"- {_cell(f['finding'])} {_where(f)} {_cell(f['title'])}" for f in gone[:MAX_ROWS]]
        lines += ["", "Not reported again means fixed, or not picked by this run's agent.", "</details>"]
    lines += _not_asked_lines(agent)
    lines.append("")
    notes = ["Sandbox figures are measured on generated data: they compare runs, they are not production numbers."]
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
        notes.append(f"`--fail-on {fail_on}`: " + ("**failed** (" + "; ".join(reasons) + ")." if reasons else "passed."))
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


NOT_ASKED_WORDS = {"statement": "statements", "observed_variant": "observed statements' variants", "scenario_variant": "scenario variants",
                   "loop": "loop members", "group": "scan groups", "table_profile": "table sizes", "areas": "code areas"}


def _not_asked_lines(agent: dict) -> list[str]:
    """What the run did not ask the agent, by kind, with its estimate and the command that asks it."""
    na = agent.get("not_asked") or {}
    if not na:
        return []
    items = sum(v["items"] for v in na.values())
    lo, hi = sum(v["est_low_usd"] for v in na.values()), sum(v["est_high_usd"] for v in na.values())
    lines = ["", f"<details><summary>Not asked yet: {items:,} item{'s' if items != 1 else ''} · est. ${lo:,.2f}–{hi:,.2f}</summary>", "",
             "| What | Items | Estimate |", "|---|---|---|"]
    for k, v in sorted(na.items(), key=lambda kv: -kv[1]["est_high_usd"]):
        lines.append(f"| {_cell(NOT_ASKED_WORDS.get(k, k))} | {v['items']:,} | est. ${v['est_low_usd']:,.2f}–{v['est_high_usd']:,.2f} |")
    if agent.get("not_asked_limit"):
        lines.append(f"\n{agent['not_asked_limit']:,} of them were not asked because the agent's usage limit was reached, not the budget.")
    lines += ["", "A larger `budget` (or `pr-budget`) for this job asks them; answers already given are never paid for again.", "</details>"]
    return lines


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
    out_dir: Optional[Path] = typer.Option(None, "--out", help="Directory holding the scan. Default: <path>/.codecop"),
    base_branch: str = typer.Option("main", "--base-branch", help="The branch to compare with: its latest completed run on the console."),
    base_out: Optional[Path] = typer.Option(None, "--base-out", help="Compare with a scan in a local out dir instead of asking the console."),
    server: Optional[str] = typer.Option(None, "--server", help="Console URL. Default: CODECOP_SERVER or the saved one."),
    org: Optional[str] = typer.Option(None, "--org", help="Organisation slug. Default: the token's organisation."),
    project: Optional[str] = typer.Option(None, "--project", help="Project name on the console. Default: the repository's directory name."),
    fail_on: str = typer.Option("never", "--fail-on", help="Exit 3 when: `new` a finding is new; `worse` a query reads more than on the base; "
                                "`any` either; `low`, `medium`, `high`, `critical` a new or worse finding has that severity or above. "
                                "`never` only reports."),
    markdown: Optional[Path] = typer.Option(None, "--markdown", help="Write the pull-request comment to this file."),
    json_out: Optional[Path] = typer.Option(None, "--json", help="Write the comparison as JSON to this file."),
    quiet: bool = typer.Option(False, "--quiet", help="Do not print the comment to stdout."),
) -> None:
    """Compare the scan in the out dir with the base branch: new findings, and queries whose cost got worse."""
    from . import changed
    from . import client as api
    from . import coverage as coverage_mod

    if fail_on not in FAIL_ON:
        err.print(f"[red]--fail-on must be one of {', '.join(FAIL_ON)}.[/red]")
        raise typer.Exit(2)
    root = path.resolve()
    scan_dir = out_dir or (root / ".codecop")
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

    results = []
    for r in runs:
        res = compare(r["findings"].get("findings") or [], base_findings[r["engine"]], r["engine"], scope_ids,
                      set(scope.get("tables_changed") or ()) if scope else None)
        res["head_findings"] = len(r["findings"].get("findings") or [])
        res["base_run"] = (bases[r["engine"]] or {}).get("id")
        results.append(res)
    reasons = threshold(results, fail_on)
    head_commit = (runs[0]["findings"].get("repo") or {}).get("commit", "")
    behind = behind_of(root, bases, scope)
    from . import prflags
    try:
        ref = (scope.get("base") or scope.get("ref")) if scope else base_ref_of(root, base_branch)
        hunks = pr_hunks(root, ref) if ref else None
    except Exception:       # noqa: BLE001 -- no diff to read (not a git checkout): compare's new findings only
        hunks = None
    flags = prflags.collect(runs, hunks, {f.get("id") for r in results for f in r["new"]}, _ci_settings(root))
    body = render(results, base_branch=base_branch, bases=bases, scope=scope, agent=_agent(runs), fail_on=fail_on, reasons=reasons,
                  project=name, head_commit=head_commit, behind=behind, flags=flags)
    head_cov = coverage_mod.from_out_dir(scan_dir)
    if head_cov:
        # a scan scoped to the change judges only what it touches: its share is not comparable with the base's full scan,
        # so no "-25.0" on a pull request that changed no query
        comparable = base_share is not None and not scope
        body = coverage_line(body, coverage_mod.one_line(head_cov, {"judged_share": base_share} if comparable else None))
    summary = {"schema_version": 1, "tool_version": __version__, "project": name, "base_branch": base_branch, "fail_on": fail_on,
               "failed": bool(reasons), "reasons": reasons, "exit_code": EXIT_THRESHOLD if reasons else 0,
               "new": sum(len(r["new"]) for r in results), "worse": sum(len(r["worse"]) for r in results), "flagged": flags,
               "verified_fixes": verified_fixes(results), "verified_call_sites": verified_sites(results),
               "head_commit": head_commit, "base": behind,
               "gone": sum(len(r["gone"]) for r in results), "compared": any(r["compared"] for r in results),
               "scope": {k: v for k, v in scope.items() if k != "site_ids"} if scope else None, "agent": _agent(runs), "engines": results,
               "coverage": {"judged_share": head_cov["judged_share"], "judged_measured_share": head_cov["judged_measured_share"],
                            "sites": head_cov["sites"], "base_judged_share": base_share} if head_cov else None}
    if markdown is not None:
        markdown.parent.mkdir(parents=True, exist_ok=True)
        markdown.write_text(body)
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    if not quiet:
        print(body)
    if reasons:
        err.print(f"[red]--fail-on {fail_on}:[/red] {'; '.join(reasons)}.")
        raise typer.Exit(EXIT_THRESHOLD)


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


def add_to_comment(body: str, line: str) -> str:
    """`line` placed above the comment's closing notes (`<sub>`), replacing a line written there before."""
    rows = [r for r in body.split("\n") if not r.startswith("Suggested on the diff:")]
    at = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith("<sub>")), len(rows))
    rows[at:at] = [line, ""]
    return "\n".join(rows)


@ci_app.command("suggest")
def suggest_cmd(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned, checked out at the pull request's head."),
    out_dir: Optional[Path] = typer.Option(None, "--out", help="Directory holding the scan and `codecop apply`'s plans. Default: <path>/.codecop"),
    changed_since: str = typer.Option(..., "--changed-since", help="The base the pull request is compared with, e.g. origin/main."),
    json_out: Optional[Path] = typer.Option(None, "--json", help=f"Write the suggestions here. Default: <out>/{SUGGEST_FILE}"),
    markdown: Optional[Path] = typer.Option(None, "--markdown", help="Add the 'Suggested on the diff' line to this comment "
                                            "(written by `codecop ci compare --markdown`)."),
) -> None:
    """Inline fixes for the pull request: each sandbox-verified rewrite whose code change lands on lines of the diff.

    Reads `codecop apply`'s code.diff files; writes suggestions.json. Posting them is the console's job (or a later step)."""
    from . import changed
    root = path.resolve()
    scan_dir = out_dir or (root / ".codecop")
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
    if markdown is not None and markdown.exists():
        markdown.write_text(add_to_comment(markdown.read_text(), suggest_line(doc)))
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


def upsert_comment(api_url: str, repo: str, number: int, token: str, body: str, marker: str = MARKER) -> tuple[str, dict]:
    """Update the comment that carries `marker`, or create it. ('updated' | 'created', the comment)."""
    base = f"{api_url.rstrip('/')}/repos/{repo}"
    for page in range(1, 31):
        comments = _github("GET", f"{base}/issues/{number}/comments?per_page=100&page={page}", token) or []
        for c in comments:
            if marker in (c.get("body") or ""):
                return "updated", _github("PATCH", f"{base}/issues/comments/{c['id']}", token, {"body": body}) or {}
        if len(comments) < 100:
            break
    return "created", _github("POST", f"{base}/issues/{number}/comments", token, {"body": body}) or {}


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


@ci_app.command("comment")
def comment_cmd(
    file: Path = typer.Option(..., "--file", help="The comment, as written by `codecop ci compare --markdown`."),
    repo: Optional[str] = typer.Option(None, "--repo", help="owner/name. Default: GITHUB_REPOSITORY."),
    pr: Optional[int] = typer.Option(None, "--pr", help="Pull request number. Default: from the GitHub Actions event."),
    api_url: Optional[str] = typer.Option(None, "--api-url", help="Default: GITHUB_API_URL, else https://api.github.com."),
    token_env: str = typer.Option("GITHUB_TOKEN", "--token-env", help="Name of the environment variable holding the GitHub token."),
) -> None:
    """Post the comparison on the pull request, or update the comment a previous push posted. One comment per pull request."""
    repo = repo or os.environ.get("GITHUB_REPOSITORY") or ""
    number = pr if isinstance(pr, int) else _pull_number()
    token = os.environ.get(token_env) or ""
    if not repo or "/" not in repo or number is None:
        err.print("[red]Which pull request?[/red] Pass --repo owner/name and --pr N (GitHub Actions sets both for pull_request events).")
        raise typer.Exit(2)
    if not token:
        err.print(f"[red]{token_env} is not set.[/red] The job needs `permissions: pull-requests: write`.")
        raise typer.Exit(1)
    if not file.exists():
        err.print(f"[red]No file {file}.[/red]")
        raise typer.Exit(2)
    body = file.read_text()
    if MARKER not in body:
        body = MARKER + "\n" + body
    try:
        action, comment = upsert_comment(api_url or os.environ.get("GITHUB_API_URL") or "https://api.github.com", repo, number, token, body)
    except GitHubError as e:
        err.print(f"[red]Comment not posted:[/red] {e}")
        raise typer.Exit(1)
    out.print(f"Comment {action} on {repo}#{number}" + (f": {comment.get('html_url')}" if comment.get("html_url") else ""), markup=False)
