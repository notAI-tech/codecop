"""Phase 1, fetch: clone through the gateway into the job's `src` volume, in the job image, as the fetch user.

A scoped job (job.scope.paths: folders of the repository) gets a sparse checkout of those folders and the files at the
top; what was left out is counted (fetched.scope). No submodules, no LFS, hooks off (core.hooksPath=/dev/null), core.symlinks=false, only the http protocol (the
gateway), no credential in the container: the gateway adds it. The head commit is checked out (not a merge commit:
line numbers must match the head); a pull request also gets the base branch as origin/<base>. Execute bits are
stripped. A pull-request job's out volume is seeded with a copy of the repository's state volume (earlier agent
answers, read but never written back).
"""

from __future__ import annotations

import json
import re

from . import Phase, PhaseResult

FETCH_SCRIPT = r"""
set -eu
umask 022
d="/src/$QJ_NAME"
if [ -n "$QJ_SAFE" ]; then git config --global --add safe.directory "$QJ_SAFE"; fi
git init -q "$d"
cd "$d"
git config core.hooksPath /dev/null
git config core.fsmonitor false
git config core.symlinks false
git config protocol.allow never
git config "protocol.$QJ_PROTOCOL.allow" always
git config fetch.recurseSubmodules false
git config advice.detachedHead false
git config remote.origin.url "$QJ_REMOTE"
if [ "$QJ_BASE_REF" = "@default" ] || [ "$QJ_BRANCH" = "@default" ]; then
  default=$(git ls-remote --symref origin HEAD | sed -n 's#^ref: refs/heads/\(.*\)[[:space:]]HEAD$#\1#p' | head -n1)
  [ "$QJ_BASE_REF" = "@default" ] && QJ_BASE_REF="$default"
  [ "$QJ_BRANCH" = "@default" ] && QJ_BRANCH="$default"
fi
set -- "+$QJ_REF:refs/remotes/origin/codecop-head"
if [ -n "$QJ_BASE_REF" ]; then
  set -- "$@" "+refs/heads/$QJ_BASE_REF:refs/remotes/origin/$QJ_BASE_REF"
fi
depth=""
if [ "${QJ_DEPTH:-0}" -gt 0 ]; then depth="--depth=$QJ_DEPTH"; fi
git -c credential.helper= fetch -q --no-tags --no-recurse-submodules $depth origin "$@"
target="${QJ_HEAD_SHA:-refs/remotes/origin/codecop-head}"
# a branch, not a detached head: the scan records the branch it ran on (the base a pull request is compared with)
if [ -n "$QJ_BRANCH" ]; then
  git checkout -q -B "$QJ_BRANCH" "$target"
else
  git checkout -q --detach "$target"
fi
# what the repository holds at the top: folders with their file counts, files at the top, submodules (never fetched)
git ls-tree -r HEAD | awk -F'\t' '{split($1, a, " "); if (a[2] != "blob") next; n = split($2, p, "/"); if (n > 1) c[p[1]]++; else r++}
  END {for (k in c) printf "@top %d\t%s\n", c[k], k; printf "@root %d\n", r + 0}'
git ls-tree -r HEAD | awk -F'\t' '{split($1, a, " "); if (a[2] == "commit") print "@sub " $2}'
if [ -n "${QJ_PATHS:-}" ]; then
  # a job scoped to some folders: only those (and the files at the top) are in the working tree
  printf '%s\n' "$QJ_PATHS" > /tmp/qj-scope
  git sparse-checkout set --cone --stdin < /tmp/qj-scope
  while IFS= read -r p; do
    printf '@path %d\t%s\n' "$(git ls-tree -r HEAD -- "$p" | awk -F'\t' '{split($1, a, " "); if (a[2] == "blob") n++} END {print n + 0}')" "$p"
  done < /tmp/qj-scope
  printf '@kept %d\n' "$(git ls-files -t | grep -c '^H ' || true)"
fi
chmod -R a-x+X "$d"
head=$(git rev-parse HEAD)
files=$(git ls-files | wc -l)
printf '@fetch {"head_sha": "%s", "base_ref": "%s", "branch": "%s", "files": %s}\n' "$head" "$QJ_BASE_REF" "$QJ_BRANCH" "$files"
"""

SEED_SCRIPT = "set -eu; cp -a /state/. /out/ 2>/dev/null || true; echo '@seed done'"
# a check of one finding's change (job.verify): the base scan's results kept apart, before the scan of the change
# replaces them in /out; `codecop verify-one --base /out/.verify-base` reads them
VERIFY_BASE_SCRIPT = (r"""rm -rf /out/.verify-base; mkdir -p /out/.verify-base; cp /state/*.json /out/.verify-base/ 2>/dev/null || true; """
                      r"""for d in /state/*/; do [ -f "$d/findings.json" ] || continue; n=$(basename "$d"); """
                      r"""mkdir -p "/out/.verify-base/$n"; cp "$d"*.json "/out/.verify-base/$n/"; done; echo '@verify-base done'""")

# git's words for a failure of the network or of the server, not of the request: worth an automatic retry
TRANSIENT = re.compile(r"returned error: 5\d\d|error: 5\d\d|Could not resolve host|Connection (?:refused|reset|timed out)|"
                       r"Operation timed out|early EOF|RPC failed|unexpected disconnect|upstream unreachable|502|503|504", re.I)
NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
REF = re.compile(r"^[A-Za-z0-9._/@^~-]{1,250}$")
SHA = re.compile(r"^[0-9a-f]{7,64}$")


PATH = re.compile(r"^[A-Za-z0-9._@+-][A-Za-z0-9._@+ /-]{0,299}$")
TOP = re.compile(r"^@top (\d+)\t(.+)$")
SUB = re.compile(r"^@sub (.+)$")
GOT = re.compile(r"^@path (\d+)\t(.+)$")


def scope_paths(job: dict) -> list[str] | None:
    """The folders a scoped job checks out (job.scope.paths), cleaned; [] for the whole repository; None when one is not
    a plain relative folder path (the console checks them too)."""
    raw = (job.get("scope") or {}).get("paths") or []
    if not isinstance(raw, list):
        return None
    out = []
    for p in raw:
        p = str(p).strip().strip("/")
        if not p or not PATH.match(p) or ".." in p.split("/") or "//" in p:
            return None
        if p not in out:
            out.append(p)
    return out


def tree_of(lines: list[str]) -> dict:
    """The repository's top level as the fetch saw it: folders with their file counts, files at the top, submodules."""
    folders, subs, root = [], [], 0
    for line in lines:
        m = TOP.match(line)
        if m and PATH.match(m.group(2)):
            folders.append({"name": m.group(2), "files": int(m.group(1))})
        elif line.startswith("@root "):
            root = int(line.split()[1]) if line.split()[1].isdigit() else 0
        elif (m := SUB.match(line)) and PATH.match(m.group(1)):
            subs.append(m.group(1))
    return {"folders": sorted(folders, key=lambda f: f["name"])[:500], "root_files": root, "submodules": sorted(subs)[:200]}


def scope_report(job: dict, paths: list[str], lines: list[str], tree: dict) -> dict:
    """What a scoped job looked at and what it left out, as counts: files in its folders and at the top, the rest by
    reason (outside the scope; a submodule, never fetched; a path that matched no file)."""
    got = {m.group(2): int(m.group(1)) for line in lines if (m := GOT.match(line))}
    kept = next((int(line.split()[1]) for line in lines if line.startswith("@kept ") and line.split()[1].isdigit()), None)
    total = sum(f["files"] for f in tree["folders"]) + tree["root_files"]
    subs = [p for p in paths if p in tree["submodules"] or any(p.startswith(s + "/") for s in tree["submodules"])]
    tops = {p.split("/", 1)[0] for p in paths}
    return {"parts": [str(x)[:100] for x in (job.get("scope") or {}).get("parts") or []][:50], "paths": paths,
            "files_total": total, "files_in": kept if kept is not None else sum(got.values()) + tree["root_files"],
            "files_at_top": tree["root_files"], "folders_total": len(tree["folders"]),
            "folders_in": sum(1 for f in tree["folders"] if f["name"] in tops),
            "paths_files": got, "matched_nothing": [p for p in paths if not got.get(p) and p not in subs],
            "submodules": subs, "submodules_total": len(tree["submodules"])}


def branch_for(job: dict) -> str:
    """The local branch the checkout gets: the scanned branch (refs/heads/X), the pull request's head branch (or
    pull/<n> when the job document does not name it), the remote's default branch for HEAD."""
    ref = job.get("ref") or "HEAD"
    if ref.startswith("refs/heads/"):
        name = ref[len("refs/heads/"):]
    elif ref.startswith("refs/pull/"):
        name = (job.get("pr") or {}).get("head_ref") or f"pull/{job.get('pr_number') or ref.split('/')[2]}"
    elif ref == "HEAD":
        name = "@default"
    else:
        name = ""
    return name if REF.match(name or "x") and ".." not in name else ""


def fetch_package_sources(ctx, mounts) -> list[dict]:
    """The frontend part's package sources (job.frontend.package_sources: connected repositories the server could
    clone) into /src/.codecop-pkg-<n>, through the gateway's gitsrc route, the same script as the repository's clone
    (no hooks, no submodules, no credential in the container). [{name, repo (the path for the CLI), subdir, ref, shown,
    unavailable}]: the CLI builds and packs each in its sandbox (CODECOP_UI_PACKAGE_SOURCES)."""
    srcs = ((ctx.job.get("frontend") or {}).get("package_sources") or [])[:20]
    out = []
    for i, s in enumerate(srcs):
        if not isinstance(s, dict):
            continue
        ref = str(s.get("ref") or "HEAD")
        rec = {"name": str(s.get("name") or ""), "repo": f"/src/.codecop-pkg-{i}", "subdir": str(s.get("subdir") or ""),
               "ref": "", "shown": f"{s.get('repo') or '?'}@{ref}"}
        if s.get("unavailable") or ctx.local_source or not REF.match(ref):
            out.append({**rec, "unavailable": str(s.get("unavailable") or "not cloned in a local run" if ctx.local_source
                                                    else s.get("unavailable") or "the ref has unexpected characters")})
            continue
        env = {"QJ_NAME": f".codecop-pkg-{i}", "QJ_REF": ref, "QJ_PATHS": "", "QJ_BASE_REF": "", "QJ_HEAD_SHA": "",
               "QJ_REMOTE": f"http://gateway:8080/gitsrc/{i}", "QJ_BRANCH": "", "QJ_DEPTH": "1", "QJ_PROTOCOL": "http",
               "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1", "GIT_CONFIG_NOSYSTEM": "1", "HOME": "/home/codecop",
               "QJ_SAFE": ""}
        ctx.gateway.open("gitsrc")
        try:
            code = ctx.run_container(f"fetch-pkg-{i}", ["sh", "-c", FETCH_SCRIPT], env=env, mounts=mounts[:1],
                                     networks=[ctx.networks["ctl"]], user=ctx.FETCH_UID, on_line=lambda _l: None,
                                     on_err=lambda _l: None)
        finally:
            ctx.gateway.close("gitsrc")
        out.append(rec if code == 0 else {**rec, "unavailable": f"could not be cloned (exit {code})"})
    return out


class FetchPhase(Phase):
    name = "fetch"

    def applies(self, ctx) -> bool:
        return bool(ctx.job.get("repo")) and ctx.job.get("kind") in ("scan", "pr_scan", "build", "map")

    def run(self, ctx) -> PhaseResult:
        job = ctx.job
        name = job["repo"]["name"]
        if not NAME.match(name):
            return PhaseResult(False, message="repository name is not usable as a directory", state_reason="clone_failed")
        ref = job.get("ref") or "HEAD"
        base = job.get("base_ref") or ""
        head_sha = job.get("head_sha") or ""
        for value, pat in ((ref, REF), (base or "x", REF), (head_sha or "0" * 7, SHA)):
            if not pat.match(value):
                return PhaseResult(False, message="ref or sha has unexpected characters", state_reason="clone_failed")
        mounts = [(ctx.volumes["src"], "/src", False)]
        protocol = "http"
        remote = "http://gateway:8080/git"
        if ctx.local_source:
            # `codecop-runner local --repo PATH`: the directory, read-only, as file://. Still cloned (hooks, config and
            # untracked files of the source never reach /src).
            mounts.append((ctx.local_source, "/upstream", True))
            protocol, remote = "file", "file:///upstream"
        else:
            ctx.gateway.open("git")
        paths = scope_paths(job)
        if paths is None:
            return PhaseResult(False, message="the job's scope names a path that is not a plain folder path", state_reason="clone_failed")
        env = {"QJ_NAME": name, "QJ_REF": ref, "QJ_PATHS": "\n".join(paths), "QJ_BASE_REF": base, "QJ_HEAD_SHA": head_sha, "QJ_REMOTE": remote,
               "QJ_BRANCH": branch_for(job), "QJ_DEPTH": str(int(getattr(ctx.opts, "attribution_depth", 0) or 0)),
               "QJ_PROTOCOL": protocol, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1",
               "GIT_CONFIG_NOSYSTEM": "1", "HOME": "/home/codecop",
               # the local source belongs to another uid: the upload-pack git starts for file:// drops GIT_CONFIG_*
               # variables, so the exception goes into the (tmpfs) global config of this container only
               "QJ_SAFE": "/upstream/.git" if ctx.local_source else ""}
        lines: list[str] = []

        def keep(line: str) -> None:
            lines.append(line)
        try:
            code = ctx.run_container("fetch", ["sh", "-c", FETCH_SCRIPT], env=env, mounts=mounts,
                                     networks=[ctx.networks["ctl"]] if not ctx.local_source else [],
                                     user=ctx.FETCH_UID, on_line=keep, on_err=keep)
        finally:
            if not ctx.local_source:
                ctx.gateway.close("git")        # the clone route exists only while fetch runs
        if code != 0:
            text = "\n".join(lines[-50:]) + "\n" + "\n".join(ctx.gateway_lines[-20:] if hasattr(ctx, "gateway_lines") else [])
            return PhaseResult(False, code, "git fetch failed", state_reason="clone_failed", retry=bool(TRANSIENT.search(text)))
        info = {}
        for line in lines:
            if line.startswith("@fetch "):
                try:
                    info = json.loads(line[len("@fetch "):])
                except ValueError:
                    pass
        got_sha, got_base = str(info.get("head_sha", "")), str(info.get("base_ref", ""))
        if not SHA.match(got_sha) or (got_base and not REF.match(got_base)):
            return PhaseResult(False, code, "fetch did not report the checked-out commit", state_reason="clone_failed")
        ctx.fetched = {"head_sha": got_sha, "base_ref": got_base or base, "files": info.get("files"), "tree": tree_of(lines)}
        if paths:
            ctx.fetched["scope"] = scope_report(job, paths, lines, ctx.fetched["tree"])
        ctx.package_sources = fetch_package_sources(ctx, mounts)
        if ctx.seed_from:       # a pull request: copy of the state volume, never the volume itself
            script = SEED_SCRIPT + ("; " + VERIFY_BASE_SCRIPT if isinstance(job.get("verify"), dict) else "")
            ctx.run_container("seed", ["sh", "-c", script], mounts=[(ctx.seed_from, "/state", True),
                                                                        (ctx.volumes["out"], "/out", False)],
                              networks=[], user=ctx.SCAN_UID)
        return PhaseResult(True, code, f"{got_sha[:12]} checked out, {info.get('files')} files")
