"""Advisory questions about a changed boundary."""
import re
from dataclasses import replace
from pathlib import Path

from . import facts, frozen, home, index, inventory, repos, runs, scope


def removed(root, s):
    revisions = (s.merge_base, s.head) if s.mode == "committed" else (s.merge_base,)
    paths = [f.path for f in s.files if not (f.new or f.skipped or frozen.excluded(f.path) or inventory._IGNORE.search(f.path))
             and not runs.SKIP.search(f.path)
             and (Path(f.path).suffix in index.SOURCE or any(pattern.search(f.path) for _, pattern in runs.FILES))]
    for offset in range(0, len(paths), 32):
        diff = scope._git(root, *scope._DIFF, "-U0", *revisions, "--", *paths[offset:offset+32])
        for patch in diff.decode(errors="replace").split("\ndiff --git "):
            deleted, added = [], []
            for line in patch.splitlines():
                if not line.startswith(("-", "+")) or line.startswith(("--- ", "+++ ")):
                    continue
                if line[1:].lstrip().startswith(("#", "//")):
                    continue
                targets = deleted if line[0] == "-" else added
                if any(re.search(inventory.RUNTIME[k], line, re.I) for k in ("listener", "bind")):
                    targets.extend(re.findall(r"(?<![.\w])\d{1,5}(?![.\w])", line))
                targets.extend(re.findall(r"""["'`](/[^"'\s`]*)["'`]""", line))
            present = set(added)
            yield from (target for target in deleted if target not in present)


def refresh(rt, run, info, items):
    try:
        review(rt, run, info, items)
    except Exception:  # Optional deployment files cannot stop a review.
        return


def review(rt, run, info, items):
    s = run.scope
    all_files, paired, copies = {}, {}, []
    bases = [i.data.basis for i in items]
    checkouts = [rt, *(home.open(p) for p in repos.linked(rt.store.project)[0])]
    repo_names = {Path(other.store.project).name.lower() for other in checkouts}
    for other in checkouts:
        repo = other.root.name
        data, files = runs.scan(other, s if other is rt else replace(s, mode="working"), repo_names)
        if other is rt:
            catalog = data
        else:
            if old := other.store.catalog(kind="RuntimeFiles"):
                data = replace(data, checks=old.data.checks, set_in=old.data.set_in)
            other.store.save_catalog(other, data)
        all_files.update({(repo, p): lines for p, lines in files.items()})
        for e in data.entries:
            if other is rt or runs.paired(rt.store.project, vars(e), repo, bases):
                paired.update({(repo, p): files[p] for p in (e.path, *e.members)})
                copies.extend((v, repo, p, n) for k, v, p, n in e.declarations if k in runs.COPIES and int(v) > 1)
    settings = rt.store.catalog()
    names = (e.name for e in settings.data.entries) if settings else ()
    locations = tuple((name, *hit) for name in names if (hit := runs.mention(paired, name)))
    rt.store.save_catalog(rt, replace(catalog, set_in=locations, checks=facts.refresh(rt, items)))
    if not info or not all_files:
        return

    previous = {p[3] for r in rt.store.lineage(run.id) if r.scope.merge_base == s.merge_base
                for p in (rt.store.handout(r.id) or {}).get("places", ()) if p[0] == "deployment"}

    def ask(subject, question):
        if subject in previous:
            return
        key = "P" + str(1 + sum(k.startswith("P") for k in info["ids"]))
        info["ids"][key] = [question, "", ""]
        info["places"].append(["deployment", "", question, subject, False, key])

    if paired:
        for target in removed(rt.root, s):
            if hit := runs.mention(paired, target):
                repo, path, n = hit
                ask("reachability", f"Deployment reaches this at {target} ({repo} {path}:{n}). Will callers and health checks still reach it? Show the deployment change, or say why none is needed.")
                break
    missing = [c["name"] for c in info["setting_changes"] if c["kind"] == "added" and not
               (c["after"] or c.get("defaulted") or runs.mention(all_files, c["name"]))]
    if missing:
        ask("setting", f"No deployment file mentions {', '.join(missing)}. Where does each new setting come from for real users?")
    kinds = {p[0] for p in info["places"]}
    if copies and kinds.intersection(("background work", "migration")):
        count, repo, path, n = copies[0]
        question = "What runs the migration before the new code needs it?" if "migration" in kinds else "What prevents doing the work twice, and what survives a restart?"
        ask("copies", f"Deployment declares {count} copies ({repo} {path}:{n}). {question}")
