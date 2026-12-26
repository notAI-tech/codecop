"""A repository's merged pull requests of the last year, as text for one fresh agent that learns the mistakes that keep
coming back (CodeCop makes no model call), and the checks a lesson resting on them passes before it is stored."""
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import home, scope
from .contracts import digest
from .review import DATA

LIMIT = 200
CAP = 400_000  # characters of history.md: newest first, a pull request that would pass it is left out with the older ones
QUERY = """query($owner:String!,$name:String!,$cursor:String){repository(owner:$owner,name:$name){
 pullRequests(states:MERGED,first:25,after:$cursor,orderBy:{field:CREATED_AT,direction:DESC}){
  pageInfo{hasNextPage endCursor}
  nodes{number title body createdAt mergedAt author{__typename}
   files(first:60){nodes{path}}
   closingIssuesReferences(first:5){nodes{number title}}
   reviews(first:20){nodes{state body author{__typename}}}
   reviewThreads(first:30){nodes{path comments(first:2){nodes{body author{__typename}}}}}
   comments(first:6){nodes{body author{__typename}}}}}}}"""
OFFER = ("Then ask the developer once (CodeCop never asks again in this repository, whatever the answer): should CodeCop"
         f" read this repository's merged pull requests of the last year (up to {LIMIT}) to learn the mistakes that keep"
         " coming back here? It"
         " runs in the background as one more agent of theirs and takes a few minutes. On yes, call context with goal"
         f" history:{LIMIT}.")


def _repo(rt):
    from .publish import _repo  # publish reads notes, which reads this module
    return _repo(rt)


def _file(project, name):
    return home.state_dir() / f"{digest(project)}.{name}"


def offer(rt):
    """The question for the end of a piece of work: once per repository with a GitHub origin and gh, else nothing."""
    marker = _file(rt.store.project, "history-offered")
    try:
        _repo(rt)
        if marker.exists() or _file(rt.store.project, "history").exists() or not shutil.which("gh"):  # asked, or read already
            return ""
        marker.touch()
    except (ValueError, OSError):
        return ""
    return OFFER


def _human(x):
    return (x.get("author") or {}).get("__typename") != "Bot"  # the API's own author type; nothing else is guessed


def _flat(text, n):
    return " ".join(re.sub(r"<!--.*?-->", "", text or "", flags=re.S).split())[:n]


def read(rt, limit=LIMIT):
    """At most `limit` merged pull requests of the last 12 months, newest first, bots' changes and words left out."""
    owner, name = _repo(rt).split("/")
    since = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
    kept, cursor, more = [], None, True
    while more and len(kept) < limit:
        try:
            out = subprocess.run(["gh", "api", "graphql", "--hostname", "github.com", "-f", "query=" + QUERY, "-f", "owner=" + owner,
                                  "-f", "name=" + name, *(["-f", "cursor=" + cursor] if cursor else [])], capture_output=True, text=True,
                                 check=True, timeout=120, env={**os.environ, "GH_PROMPT_DISABLED": "1"})
            page = json.loads(out.stdout)["data"]["repository"]["pullRequests"]
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            raise ValueError("GitHub could not be read with gh, so no history was read: start no agent.") from exc
        for n in page["nodes"]:
            if n["createdAt"] < since:
                more = False
                break
            if n["mergedAt"] >= since and _human(n):
                kept.append({"number": n["number"], "title": n["title"], "merged": n["mergedAt"][:10], "body": _flat(n["body"], 1500),
                             "files": [f["path"] for f in n["files"]["nodes"]],
                             "issues": [f"#{i['number']} {i['title']}" for i in n["closingIssuesReferences"]["nodes"]],
                             "reviews": [f"review ({r['state'].lower().replace('_', ' ')}): " + _flat(r["body"], 800) for r in n["reviews"]["nodes"]
                                         if _human(r) and ((r["body"] or "").strip() or r["state"] == "CHANGES_REQUESTED")]
                                        + [f"on {t['path']}: " + " -> reply: ".join(_flat(c["body"], 500) for c in t["comments"]["nodes"] if _human(c))
                                           for t in n["reviewThreads"]["nodes"] if t["comments"]["nodes"] and _human(t["comments"]["nodes"][0])],
                             "comments": [_flat(c["body"], 400) for c in n["comments"]["nodes"] if _human(c)][:4]})
        more = more and page["pageInfo"]["hasNextPage"]
        cursor = page["pageInfo"]["endCursor"]
    return kept[:limit]


def learn(rt, wanted):
    """context history:N. Writes history.md and the brief into the latest hand-out folder, keeps each change's files."""
    if not re.fullmatch(r"\d*", wanted.strip()) or not 0 < int(wanted.strip() or LIMIT) <= LIMIT:
        raise ValueError(f"The goal is history:N, N merged pull requests up to {LIMIT}, e.g. history:{LIMIT}.")
    run = rt.store.for_checkout(rt.root, scope._git(rt.root, "branch", "--show-current").decode().strip())
    info = run and rt.store.handout(run.id)
    if not info:
        raise ValueError("Call review on a change first: the history goes into its folder.")
    prs, folder = read(rt, int(wanted.strip() or LIMIT)), Path(info["folder"])
    reviewed = sum(bool(p["reviews"]) for p in prs)
    if len(prs) < 20 or reviewed < 3:
        return (f"Too little history to learn from: {len(prs)} merged pull requests in the last year, {reviewed} with review"
                " text. Start no agent; CodeCop learns from its own reviews instead.")
    texts, size = [], 0
    for p in prs:  # newest first, until the text would pass CAP characters
        text = "\n".join([f"## #{p['number']} {p['title']} (merged {p['merged']})", "files: " + ", ".join(p["files"])]
                         + ["closes " + i for i in p["issues"]] + ["description: " + p["body"]] * bool(p["body"])
                         + p["reviews"] + ["comment: " + c for c in p["comments"]])
        if texts and size + len(text) > CAP:
            break
        texts.append(text)
        size += len(text) + 2
    prs, reviewed = prs[:len(texts)], sum(bool(p["reviews"]) for p in prs[:len(texts)])
    busy = [f"{path} ({n})" for path, n in Counter(f for p in prs for f in set(p["files"])).most_common() if n * 8 > len(prs)]
    home.save_text(folder / "history.md", f"# {len(prs)} merged pull requests of {_repo(rt)}, {prs[-1]['merged']} to"
                   f" {prs[0]['merged']}, newest first\n\n" + ("Files touched by more than one change in eight, with how many"
                   " (a lesson on one of these needs a regex): " + ", ".join(busy) + "\n\n") * bool(busy) + "\n\n".join(texts) + "\n")
    home.save_text(folder / "history-brief.md", (DATA / "history.txt").read_text().format(folder=folder))
    home.save_text(_file(rt.store.project, "history"), json.dumps({str(p["number"]): p["files"] for p in prs}))
    return (f"history.md holds {len(prs)} merged pull requests ({reviewed} with review text), {prs[-1]['merged']} to"
            f" {prs[0]['merged']}, about {max(1, size // 4000)} thousand tokens of text (the agent's whole run uses more); tell"
            f" the developer that size. It is in {folder}. Start one fresh"
            f" agent in the background now with {folder}/history-brief.md as its whole prompt, never your context, and go on"
            " with your work. When it has written history-lessons.json, send that list in note `learnings` and show the"
            " developer CodeCop's reply. If a preview is waiting for the developer's answer, send the list after they"
            " have answered it: sent earlier, the note changes the review and the preview must be shown again.")


def check(lesson, project):
    """A lesson from history is refused, naming the fix, unless it rests on two or more changes of the history read that
    touched its files, and its files would have been asked on at most one in eight of them."""
    from .learning import _Rule
    try:
        prs = json.loads(_file(project, "history").read_text())
    except (OSError, ValueError):
        raise ValueError(f"no history was read in this repository: call context with goal history:{LIMIT} first") from None
    seen, rule = list(dict.fromkeys(lesson.seen)), _Rule(lesson)
    if len(seen) < 2:
        raise ValueError("seen names fewer than two pull requests: a lesson from history rests on two or more; add the"
                         " other change it rests on, or leave the lesson out")
    if gone := [f"#{n}" for n in seen if str(n) not in prs]:
        raise ValueError(f"{', '.join(gone)} not in the history read: cite only pull requests from history.md")
    if off := [f"#{n}" for n in seen if not any(rule.select(p) for p in prs[str(n)])]:
        raise ValueError(f"{', '.join(off)} touched none of the lesson's files: take globs from the files the cited pull"
                         " requests touched")
    reach = sum(any(rule.select(p) for p in files) for files in prs.values())
    if not lesson.regex and reach * 8 > len(prs):  # a regex narrows to lines the history read cannot measure
        raise ValueError(f"its files would have been asked on {reach} of the {len(prs)} past pull requests read (at most"
                         " one in eight): narrow the files or add a regex")
