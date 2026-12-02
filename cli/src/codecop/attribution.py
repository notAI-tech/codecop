"""Best effort: which coding agent wrote the line of each site, from git history alone (blame, then the commit's signals).

Signals, strongest first: a Co-authored-by trailer, the author or committer account (a bot), a marker in the commit message,
the branch a merge commit brought it from. `authored_by` = {agent, evidence, commit, date}; agent is a name, `none` (the
commit carries no agent signal) or `unknown` (no history to read). Emails and author names are matched, never stored.
Patterns are settings: `[[discover.attribution.patterns]]` {agent, signal, match} come before the defaults.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SIGNALS = ("trailer", "account", "message", "branch")
EVIDENCE = {"trailer": "co-author trailer", "account": "commit account", "message": "commit message", "branch": "branch name"}
DEFAULT_PATTERNS = [
    # trailer lines are "Name <email>": names are anchored at the start, so a person called Cline or Devin is not an agent
    ("Claude", "trailer", r"^claude\b|@anthropic\.com"),
    ("Codex", "trailer", r"^(codex|chatgpt)\b|chatgpt-codex-connector"),
    ("Cursor", "trailer", r"^cursor( agent)?\s*<|cursoragent@"),
    ("Copilot", "trailer", r"copilot"),
    ("Devin", "trailer", r"^devin( ai)?\s*<|devin-ai-integration"),
    ("Aider", "trailer", r"^aider\b|aider\.chat"),
    ("Gemini", "trailer", r"^gemini\b|gemini-code-assist"),
    ("Jules", "trailer", r"google-labs-jules|^jules\s*<"),
    ("Amp", "trailer", r"^amp\s*<|ampcode\.com"),
    ("Windsurf", "trailer", r"^(windsurf|cascade)\b|codeium\.com"),
    ("Cline", "trailer", r"^cline\s*<"),
    ("OpenHands", "trailer", r"openhands|all-hands\.dev"),
    ("Factory", "trailer", r"factory-droid|factory\.ai"),
    ("Copilot", "account", r"copilot-swe-agent|copilot\[bot\]"),
    ("Devin", "account", r"devin-ai-integration"),
    ("Codex", "account", r"chatgpt-codex-connector|\bcodex\b"),
    ("Cursor", "account", r"cursoragent|cursor\[bot\]"),
    ("Claude", "account", r"claude\[bot\]|noreply@anthropic\.com"),
    ("Jules", "account", r"google-labs-jules"),
    ("Gemini", "account", r"gemini-code-assist"),
    ("OpenHands", "account", r"openhands"),
    ("Factory", "account", r"factory-droid"),
    ("{bot}", "account", r"\[bot\]"),
    ("Claude", "message", r"generated with \[?claude code|claude\.ai/code"),
    ("Codex", "message", r"chatgpt\.com/codex|generated (by|with) codex"),
    ("Aider", "message", r"^aider: "),
    ("Copilot", "message", r"generated (by|with) (github )?copilot"),
    ("Cursor", "message", r"cursor\.com/agents|generated (by|with) cursor"),
    ("Devin", "message", r"app\.devin\.ai"),
    ("Jules", "message", r"jules\.google"),
    ("Amp", "message", r"ampcode\.com/threads"),
    ("Claude", "branch", r"^claude[/-]"),
    ("Codex", "branch", r"^codex[/-]"),
    ("Cursor", "branch", r"^cursor[/-]"),
    ("Copilot", "branch", r"^copilot[/-]"),
    ("Devin", "branch", r"^devin[/-]"),
    ("Jules", "branch", r"^jules[/-]"),
    ("Aider", "branch", r"^aider[/-]"),
]
DEFAULTS = {"enabled": True, "workers": 8, "max_files": 200_000, "max_merges": 20_000, "max_commits_per_merge": 5_000, "timeout_s": 300,
            "cache": True}
MERGE_BRANCH = re.compile(r"^Merge (?:pull request #\d+ from [^/\s]+/(\S+)|(?:remote-tracking )?branch '([^']+)')")
ZERO = "0" * 40


def _patterns(settings: dict) -> list[tuple[str, str, re.Pattern]]:
    out = []
    for p in list(settings.get("patterns") or []) + [{"agent": a, "signal": s, "match": m} for a, s, m in DEFAULT_PATTERNS]:
        if isinstance(p, dict) and p.get("signal") in SIGNALS and p.get("agent") and p.get("match"):
            try:
                out.append((str(p["agent"])[:40], p["signal"], re.compile(str(p["match"]), re.I | re.M)))
            except re.error:
                continue
    return out


def _git(root: Path, *args: str, stdin: str | None = None, timeout: float = 300) -> str:
    try:
        return subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True, text=True, timeout=timeout,
                              errors="replace").stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _blame(root: Path, path: str, lines: list[int], timeout: float) -> dict[int, tuple[str, bool]]:
    """{line: (commit, boundary)} of one file in the working tree; uncommitted lines get the zero commit."""
    args = ["blame", "--porcelain", "-w"]
    for n in sorted(set(lines)):
        args += ["-L", f"{n},{n}"]
    out, cur, final, boundary = {}, None, 0, set()
    for row in _git(root, *args, "--", path, timeout=timeout).splitlines():
        if row.startswith("\t"):
            if cur:
                out[final] = cur
            continue
        parts = row.split(" ")
        if len(parts) >= 3 and len(parts[0]) == 40 and parts[1].isdigit() and parts[2].isdigit():
            cur, final = parts[0], int(parts[2])
        elif row == "boundary" and cur:
            boundary.add(cur)
    return {n: (c, c in boundary) for n, c in out.items()}


def _merged_branches(root: Path, st: dict) -> dict[str, str]:
    """{commit: branch} for commits a merge commit brought in from a branch an agent pattern names."""
    branch_pats = [p for p in st["pats"] if p[1] == "branch"]
    out: dict[str, str] = {}
    text = _git(root, "log", "--merges", f"--max-count={int(st['max_merges'])}", "--format=%H %P%x1f%s", timeout=st["timeout_s"])
    for row in text.splitlines():
        head, _, subject = row.partition("\x1f")
        shas = head.split()
        m = MERGE_BRANCH.match(subject)
        if len(shas) < 3 or not m:
            continue
        branch = (m.group(1) or m.group(2) or "").removeprefix("origin/")
        if not any(p.search(branch) for _, _, p in branch_pats):
            continue
        listed = _git(root, "rev-list", f"--max-count={int(st['max_commits_per_merge'])}", shas[2], f"^{shas[1]}", timeout=st["timeout_s"])
        for sha in listed.split():
            out.setdefault(sha, branch)
    return out


def _judge(info: dict, branch: str, pats) -> dict:
    trailers = "\n".join(re.findall(r"^co-authored-by:\s*(.+)$", info["body"], re.I | re.M))
    account = f"{info['an']} <{info['ae']}>\n{info['cn']} <{info['ce']}>"
    texts = {"trailer": trailers, "account": account, "message": info["body"], "branch": branch}
    for signal in SIGNALS:
        for agent, sig, pat in pats:
            if sig != signal or not texts[signal]:
                continue
            m = pat.search(texts[signal])
            if m:
                if agent == "{bot}":
                    bot = re.search(r"([\w.-]+)\[bot\]", account)
                    agent = (bot.group(1) if bot else "bot")[:40]
                return {"agent": agent, "evidence": EVIDENCE[signal] + (f" ({branch})" if signal == "branch" else "")}
    return {"agent": "none", "evidence": "no agent signal in the commit"}


def _commits(root: Path, shas: list[str], st: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not shas:
        return out
    fmt = "%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%aI%x1f%B%x1e"
    text = _git(root, "log", "--no-walk=unsorted", "--stdin", f"--format={fmt}", stdin="\n".join(shas) + "\n", timeout=st["timeout_s"])
    branches = None
    for rec in text.split("\x1e"):
        f = rec.strip("\n").split("\x1f")
        if len(f) < 7:
            continue
        info = dict(zip(("sha", "an", "ae", "cn", "ce", "date", "body"), f))
        got = _judge(info, "", st["pats"])
        if got["agent"] == "none":
            if branches is None:
                branches = _merged_branches(root, st)
            if info["sha"] in branches:
                got = _judge(info, branches[info["sha"]], [p for p in st["pats"] if p[1] == "branch"])
        out[info["sha"]] = {**got, "commit": info["sha"][:12], "date": info["date"][:10]}
    return out


def _cache_path(root: Path) -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "codecop" / "blame"
    return base / (hashlib.sha1(str(root.resolve()).encode()).hexdigest()[:16] + ".json")


def annotate(root: Path, site_lists: list[list[dict]], settings: dict | None = None, log=None) -> dict:
    """Add `authored_by` to every site with a file and a line. Returns the summary: {state, by_agent, why?}."""
    st = {**DEFAULTS, **{k: v for k, v in (settings or {}).items() if k in DEFAULTS}}
    st["pats"] = _patterns(settings or {})
    sites = [s for lst in site_lists for s in lst if isinstance(s, dict) and s.get("file") and isinstance(s.get("line"), int)]
    why = ""
    if not st["enabled"]:
        why = "turned off ([discover.attribution] enabled = false)"
    elif not (root / ".git").exists() or not _git(root, "rev-parse", "HEAD").strip():
        why = "no git history"
    if why:
        for s in sites:
            s["authored_by"] = {"agent": "unknown", "evidence": why}
        return {"state": "skipped", "why": why, "sites": len(sites)}
    shallow = _git(root, "rev-parse", "--is-shallow-repository").strip() == "true"
    by_file: dict[str, list[dict]] = {}
    for s in sites:
        by_file.setdefault(s["file"], []).append(s)
    files = sorted(by_file)[: int(st["max_files"])]
    blobs = {}
    for row in _git(root, "ls-tree", "-r", "HEAD", "--", timeout=st["timeout_s"]).splitlines():
        meta, _, path = row.partition("\t")
        blobs[path] = meta.split(" ")[-1]
    dirty = set(_git(root, "diff", "--name-only", "HEAD").split("\n"))
    cache_file = _cache_path(root)
    cache = {"lines": {}, "commits": {}}
    if st["cache"]:
        try:
            cache = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            pass
    pats_key = hashlib.sha1(repr([(a, g, p.pattern) for a, g, p in st["pats"]]).encode()).hexdigest()[:12]
    if cache.get("patterns") != pats_key:       # judged with other patterns: the blame stays, the verdicts do not
        cache = {"lines": cache.get("lines") or {}, "commits": {}, "patterns": pats_key}
    if log:
        log(f"attribution: blaming {len(files)} files")

    def one(path: str) -> tuple[str, dict]:
        key = f"{path}:{blobs.get(path, '')}"
        wanted = sorted({s["line"] for s in by_file[path]})
        known = cache["lines"].get(key, {}) if path not in dirty and blobs.get(path) else {}
        missing = [n for n in wanted if str(n) not in known]
        got = {str(n): list(v) for n, v in _blame(root, path, missing, st["timeout_s"]).items()} if missing else {}
        return key, {**known, **got}

    with ThreadPoolExecutor(max_workers=max(1, int(st["workers"]))) as pool:
        blamed = dict(zip(files, pool.map(one, files)))
    shas = sorted({c for _, lines in blamed.values() for c, b in lines.values() if c != ZERO} - set(cache["commits"]))
    cache["commits"].update(_commits(root, shas, st))
    counts: dict[str, int] = {}
    for path, (key, lines) in blamed.items():
        if path not in dirty and blobs.get(path):
            cache["lines"][key] = lines
        for s in by_file[path]:
            c, boundary = (lines.get(str(s["line"])) or [None, False])
            if not c:
                a = {"agent": "unknown", "evidence": "line not found by blame"}
            elif c == ZERO:
                a = {"agent": "unknown", "evidence": "not committed yet"}
            elif boundary and shallow:
                a = {"agent": "unknown", "evidence": "history cut (shallow clone)", "commit": c[:12]}
            else:
                a = dict(cache["commits"].get(c) or {"agent": "unknown", "evidence": "commit not readable", "commit": c[:12]})
            s["authored_by"] = a
            counts[a["agent"]] = counts.get(a["agent"], 0) + 1
    for s in sites:
        s.setdefault("authored_by", {"agent": "unknown", "evidence": "file over the max_files setting"})
    if st["cache"]:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(cache))
        except OSError:
            pass
    return {"state": "shallow" if shallow else "read", "sites": len(sites), "files": len(files),
            "by_agent": dict(sorted(counts.items(), key=lambda kv: -kv[1]))}


def site_index(inventory: dict | None) -> dict:
    """{(file, line): authored_by} and {site id: authored_by} over the query and kind sites of an inventory."""
    inv = inventory or {}
    out: dict = {}
    sites = list(inv.get("call_sites") or []) + [s for k in (inv.get("kinds") or {}).values() if isinstance(k, dict) for s in k.get("sites") or []]
    for s in sites:
        if isinstance(s, dict) and isinstance(s.get("authored_by"), dict):
            out[(s.get("file"), s.get("line"))] = s["authored_by"]
            if s.get("id"):
                out[s["id"]] = s["authored_by"]
    return out


def of_finding(f: dict, index: dict) -> dict | None:
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    return f.get("authored_by") or index.get(site.get("id")) or index.get((site.get("file"), site.get("line")))


def attach(findings: list, inventory: dict | None) -> list:
    """Findings with `authored_by` from their site, when the inventory has it."""
    index = site_index(inventory)
    if not index:
        return findings
    out = []
    for f in findings or []:
        a = of_finding(f, index) if isinstance(f, dict) else None
        out.append({**f, "authored_by": a} if a else f)
    return out


def label(a: dict | None) -> str:
    if not isinstance(a, dict) or a.get("agent") in (None, "", "unknown"):
        return "not known"
    if a["agent"] == "none":
        return "no agent signal"
    return f"{a['agent']} ({a.get('evidence', '')})"
