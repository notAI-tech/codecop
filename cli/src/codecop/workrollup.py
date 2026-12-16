"""Work item totals shared by the CLI and console. The server ships independently.
The server tests enforce an identical copy of these rules in both packages.
"""

from collections import Counter

GAP_FIELDS = ("pause_seconds", "pause_count", "longest_pause_seconds", "interruption_seconds", "interruption_count")
INTERRUPTION = 30 * 60
MODEL_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,99}"
DEFAULT_TAGS = {"bug": ("bug_fix",), "feature": ("feature",)}


def gaps(sessions):
    """Pool measured sessions. Divide by the number of pauses when displaying the mean."""
    return {k: (max if k == "longest_pause_seconds" else sum)(s[k] for s in sessions) for k in GAP_FIELDS}


def rollup(sessions):
    """One item within an already scoped project. Preserve attempts, including retests."""
    sessions = sorted(sessions, key=lambda s: s["updated"])
    first, last = sessions[0], sessions[-1]
    seconds = Counter()
    repos, prs = {}, {}
    for s in sessions:
        seconds.update(s["seconds"])
        repos[s["repo"]] = None
        for number in s.get("prs", []):
            prs[s["repo"], number] = None

    # Count overlapping intervals once, excluding gaps between sessions.
    elapsed = end = 0
    for s in sorted(sessions, key=lambda s: s["started"]):
        elapsed += max(0, s["updated"] - max(s["started"], end))
        end = max(end, s["updated"])

    item = dict(id=first["item_id"], kind=first["kind"], title=first["title"], status=last["status"],
                started=min(s["started"] for s in sessions), updated=last["updated"], elapsed_seconds=elapsed,
                seconds=dict(seconds), sessions=sessions, repos=list(repos), test_requests=None,
                prs=[dict(repo=repo, number=n) for repo, n in prs],
                scenarios=[t for s in sessions for t in s.get("scenarios", [])],
                tags=sorted(set(DEFAULT_TAGS.get(first["kind"], ())).union(*(s.get("tags", []) for s in sessions))),
                events=[e for s in sessions for e in s.get("events", [])])

    # Reports do not carry the exact active intervals needed to deduplicate overlaps.
    overlap = elapsed != sum(s["elapsed_seconds"] for s in sessions)
    for field in ("test_requests", "tests_added", "developer_turns", "active_seconds"):
        if overlap and field == "active_seconds":
            continue
        if all(s.get(field) is not None for s in sessions):
            item[field] = sum(s[field] for s in sessions)
    if "active_seconds" in item and all(set(GAP_FIELDS) <= s.keys() for s in sessions):
        item.update(gaps(sessions))
    return item
