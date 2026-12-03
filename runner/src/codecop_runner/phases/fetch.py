"""Phase 1, fetch: clone through the gateway into the job's `src` volume, in the job image, as the fetch user.

No submodules, no LFS, hooks off (core.hooksPath=/dev/null), core.symlinks=false, only the http protocol (the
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
chmod -R a-x+X "$d"
head=$(git rev-parse HEAD)
files=$(git ls-files | wc -l)
printf '@fetch {"head_sha": "%s", "base_ref": "%s", "branch": "%s", "files": %s}\n' "$head" "$QJ_BASE_REF" "$QJ_BRANCH" "$files"
"""

SEED_SCRIPT = "set -eu; cp -a /state/. /out/ 2>/dev/null || true; echo '@seed done'"

# git's words for a failure of the network or of the server, not of the request: worth an automatic retry
TRANSIENT = re.compile(r"returned error: 5\d\d|error: 5\d\d|Could not resolve host|Connection (?:refused|reset|timed out)|"
                       r"Operation timed out|early EOF|RPC failed|unexpected disconnect|upstream unreachable|502|503|504", re.I)
NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
REF = re.compile(r"^[A-Za-z0-9._/@^~-]{1,250}$")
SHA = re.compile(r"^[0-9a-f]{7,64}$")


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


class FetchPhase(Phase):
    name = "fetch"

    def applies(self, ctx) -> bool:
        return bool(ctx.job.get("repo")) and ctx.job.get("kind") in ("scan", "pr_scan", "build")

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
        env = {"QJ_NAME": name, "QJ_REF": ref, "QJ_BASE_REF": base, "QJ_HEAD_SHA": head_sha, "QJ_REMOTE": remote,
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
        ctx.fetched = {"head_sha": got_sha, "base_ref": got_base or base, "files": info.get("files")}
        if ctx.seed_from:       # a pull request: copy of the state volume, never the volume itself
            ctx.run_container("seed", ["sh", "-c", SEED_SCRIPT], mounts=[(ctx.seed_from, "/state", True),
                                                                        (ctx.volumes["out"], "/out", False)],
                              networks=[], user=ctx.SCAN_UID)
        return PhaseResult(True, code, f"{got_sha[:12]} checked out, {info.get('files')} files")
