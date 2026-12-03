"""Phase 3, scan: the existing CodeCop CLI, unchanged, in the job image.

Nothing of the scan is re-implemented here: this module only builds the command lines and runs each one in a fresh
container (src read-only, out read-write, tmpfs /tmp, $HOME and /work) on the job's control and sandbox networks.

  scan     codecop scan /src/<name> --out /out --engine E --yes --budget B (--upload | --no-upload) [--no-agent]
  pr_scan  codecop scan … --changed-since origin/<base> --no-upload
           codecop ci compare /src/<name> --out /out --base-branch <base> --fail-on F --markdown /out/comment.md --json /out/compare.json
           codecop apply /src/<name> --out /out/<engine>          (per engine dir of /out/engines.json)
           codecop ci suggest … --json /out/suggestions.json --markdown /out/comment.md   (skipped while the CLI lacks it)

`ci compare` exit 3 (threshold crossed) is a result, not a failure. A failing apply or suggest is reported and does
not fail the job: the comparison is the result.
"""

from __future__ import annotations

import json
import re

from . import Phase, PhaseResult



def scan_env(ctx) -> dict[str, str]:
    """Placeholders only: the gateway replaces them with the real credentials on the way out."""
    env = {
        "CODECOP_EVENTS_FILE": "/out/events.jsonl",
        "DOCKER_HOST": "tcp://gateway:2375",
        "CODECOP_SANDBOX_NETWORK": ctx.networks["sbx"],
        # the CLI's own sandbox caps, told the job's share (the Docker filter enforces it whatever the CLI asks)
        "CODECOP_SANDBOX_CPUS": f"{ctx.limits.sandbox_cpus:g}",
        "CODECOP_SANDBOX_MEMORY": f"{int(ctx.limits.sandbox_memory_bytes) // 2**20}m",
        # the CPUs the job's sandboxes may be pinned to: the engines of a scan measuring at the same time split them
        **({"CODECOP_SANDBOX_CPUSET": ctx.limits.sandbox_cpuset} if getattr(ctx.limits, "sandbox_cpuset", "") else {}),
        "PYTHONSAFEPATH": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        # the repository's .git belongs to the fetch user; read it, run nothing from it
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": f"/src/{(ctx.job.get('repo') or {}).get('name') or 'none'}",
        "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": "/dev/null",
        "GIT_CONFIG_KEY_2": "core.fsmonitor", "GIT_CONFIG_VALUE_2": "false",
        "HOME": "/home/codecop",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "NO_COLOR": "1",
        "COLUMNS": "160",
        "CODECOP_HOSTED": "1",                # hosted defaults: families evaluate builders (pure slice) in isolation
        # the learnings store of a hosted scan: seeded from the job document, never the checkout's .codecop-learnings/
        "CODECOP_LEARNINGS_DIR": "/out/learnings",
        # whose key the gateway puts on the agent calls (org, runner_key, or CodeCop's own): the comment says who paid
        "CODECOP_BILLING_SOURCE": str(ctx.job.get("billing_source") or ""),
        # the project the run uploads to; it may hold several repositories, whose tables the scan reads from the server
        "CODECOP_PROJECT": str(ctx.job.get("project") or ""),
    }
    env.update(exec_env(ctx))
    if ctx.console:
        env.update({"CODECOP_SERVER": "http://gateway:8080/codecop", "CODECOP_TOKEN": "job"})
    if ctx.agent_mode == "agent":
        env.update({"ANTHROPIC_BASE_URL": "http://gateway:8080/anthropic", "ANTHROPIC_API_KEY": "job"})
    return env


def exec_env(ctx) -> dict[str, str]:
    """The execution level and the exec container's settings (job.exec). A fork pull request is `replay` here too, whatever
    the document says; the install step's network and the cache volume are the job's own."""
    ex = ctx.job.get("exec") if isinstance(ctx.job.get("exec"), dict) else {}
    fork = bool(ex.get("fork")) or bool((ctx.job.get("pr") or {}).get("fork"))
    level = str(ex.get("level") or "snippets")
    out = {"CODECOP_EXEC_LEVEL": "replay" if fork or level not in ("replay", "snippets", "functions") else level,
           "CODECOP_EXEC_LEVEL_BY": "the console", "CODECOP_EXEC_VOLUME": f"qj-{ctx.job['id']}-pip"}
    if fork:
        out["CODECOP_EXEC_FORK"] = "1"
    if ctx.networks.get("pip"):
        out["CODECOP_EXEC_INSTALL_NETWORK"] = ctx.networks["pip"]
    if ex.get("runtime"):
        out["CODECOP_EXEC_RUNTIME"] = str(ex["runtime"])
    for key, var in (("cpus", "CODECOP_EXEC_CPUS"), ("timeout_seconds", "CODECOP_EXEC_TIMEOUT"), ("max_seconds", "CODECOP_EXEC_MAX_SECONDS"),
                     ("max_runs", "CODECOP_EXEC_MAX_RUNS")):
        if ex.get(key) is not None:
            out[var] = f"{ex[key]:g}" if isinstance(ex[key], float) else str(ex[key])
    if ex.get("memory_mb"):
        out["CODECOP_EXEC_MEMORY"] = f"{int(ex['memory_mb'])}m"
    if ex.get("install") is not None:
        out["CODECOP_EXEC_INSTALL"] = "1" if ex["install"] else "0"
    return out


def scan_command(ctx) -> list[str]:
    job = ctx.job
    src = f"/src/{job['repo']['name']}"
    budget = job.get("budget_usd")
    argv = ["codecop", "scan", src, "--out", "/out", "--engine", job.get("engine") or "auto", "--yes"]
    if budget is not None and ctx.agent_mode == "agent":
        argv += ["--budget", f"{float(budget):g}"]
    if ctx.agent_mode != "agent":
        argv.append("--no-agent")
    if job.get("kind") == "pr_scan":
        return argv + ["--changed-since", f"origin/{base_branch(ctx)}", "--no-upload"]
    return argv + (["--upload"] if ctx.console else ["--no-upload"])


def base_branch(ctx) -> str:
    job = ctx.job
    return ctx.fetched.get("base_ref") or job.get("base_ref") or (job.get("repo") or {}).get("default_branch") or "main"


def engine_dirs(engines_json: bytes | None) -> list[str]:
    """The out dirs of one scan: /out/<engine> per engine of a multi-engine scan (engines.json), else /out."""
    try:
        data = json.loads(engines_json or b"{}")
    except ValueError:
        data = {}
    dirs = [str(e.get("dir")) for e in data.get("engines") or [] if e.get("dir") and e.get("status") == "ok"]
    dirs = [d for d in dirs if re.fullmatch(r"[A-Za-z0-9_.-]+", d) and d not in (".", "..")]
    return [f"/out/{d}" for d in dirs] or ["/out"]


def pr_steps(ctx, dirs: list[str]) -> list[tuple[str, list[str], bool]]:
    """After a pull-request scan: compare with the base, apply per engine, suggest (when the CLI has it)."""
    job = ctx.job
    src = f"/src/{job['repo']['name']}"
    base = base_branch(ctx)
    pr = job.get("pr") or {}
    compare = ["codecop", "ci", "compare", src, "--out", "/out", "--base-branch", base, "--fail-on", str(pr.get("fail_on") or "high"),
               "--markdown", "/out/comment.md", "--json", "/out/compare.json", "--quiet"]
    if job.get("project"):
        compare += ["--project", str(job["project"])]
    if ctx.base_out:
        compare += ["--base-out", "/base"]
    steps = [("compare", compare, True)]
    for d in dirs:
        steps.append((f"apply-{d.rsplit('/', 1)[-1]}", ["codecop", "apply", src, "--out", d], False))
    if pr.get("suggest", True) and ctx.cli_has("ci suggest"):
        steps.append(("suggest", ["codecop", "ci", "suggest", src, "--out", "/out", "--changed-since", f"origin/{base}",
                                  "--json", "/out/suggestions.json", "--markdown", "/out/comment.md"], False))
    return steps


def oom_resumable(ctx, step: str, reason: str) -> bool:
    """A scan the kernel stopped for memory, whose out dir is the repository's state volume: `codecop scan` on the same
    out dir resumes (a bench checkpoint, the finished stages) and asks the agent nothing it answered before, so a retry
    pays for no answer twice. A job-only out volume is removed with the job: nothing to resume from."""
    return (step == "scan" and reason == "scan_failed" and f"scan-{step}" in (getattr(ctx, "oom_roles", None) or [])
            and bool(getattr(ctx, "out_is_state", False)))


def wait_for_slot(ctx, slot) -> bool:
    """The runner's sandbox-load slot (max_sandbox_loads): one job's scan loads sandbox databases at a time, so the
    host's disk is not shared by several data loads. False when the job was cancelled while waiting."""
    if slot.acquire(blocking=False):
        return True
    ctx.sink.event("scan", "scan.waiting", status="progress", message="waiting for another job's sandbox load to finish")
    while not ctx.cancelled():
        if slot.acquire(timeout=2):
            return True
    return False


SEED = "mkdir -p /out/learnings && cat > /out/learnings/seed.json"


def seed_learnings(ctx, mounts) -> None:
    """The console's learnings of the project (job.learnings) into /out/learnings/seed.json: the CLI imports them once, with
    their basis. They travel in the job document: the job gateway lets only the run API through."""
    entries = ctx.job.get("learnings")
    if not isinstance(entries, list) or not entries:
        return
    out = [m for m in mounts if m[1] == "/out"]
    code = ctx.run_container("learnings-seed", ["sh", "-c", SEED], mounts=out, networks=[], user=ctx.SCAN_UID,
                             stdin=json.dumps({"schema_version": 1, "entries": entries}) + "\n")
    if code != 0:
        ctx.sink.event("scan", "learnings.seed_failed", status="progress", message=f"the learnings seed was not written (exit {code})")


class ScanPhase(Phase):
    name = "scan"

    def applies(self, ctx) -> bool:
        return bool(ctx.job.get("repo")) and ctx.job.get("kind") in ("scan", "pr_scan")

    def run(self, ctx) -> PhaseResult:
        mounts = [(ctx.volumes["src"], "/src", True), (ctx.volumes["out"], "/out", False)]
        if ctx.base_out:
            mounts.append((ctx.base_out, "/base", True))
        routes = ["docker"] + (["codecop"] if ctx.console else []) + (["anthropic"] if ctx.agent_mode == "agent" else [])
        for r in routes:
            ctx.gateway.open(r)
        exits: dict[str, int] = {}
        try:
            seed_learnings(ctx, mounts)
            steps = [("scan", scan_command(ctx), True)]
            i = 0
            while i < len(steps):
                step, argv, required = steps[i]
                i += 1
                if ctx.cancelled():
                    return PhaseResult(False, None, "cancelled", state_reason=ctx.cancel_reason or "cancelled")
                slot = getattr(ctx.opts, "sandbox_slots", None) if step == "scan" else None
                if slot is not None and not wait_for_slot(ctx, slot):
                    return PhaseResult(False, None, "cancelled while waiting", state_reason=ctx.cancel_reason or "cancelled")
                try:
                    env = scan_env(ctx)
                    td = getattr(ctx, "testdata", None) if step == "scan" else None
                    if td is not None:
                        # saved test data: a copy of the repository's saved databases for this job (testdata.py); the
                        # copy holds the load slot like a load does
                        try:
                            env.update(td.before_scan())
                        except Exception as e:      # noqa: BLE001 - never fails the scan: it loads from empty as before
                            ctx.sink.event("scan", "testdata.fallback", status="failed", message=f"saved test data not used: {e}"[:300])
                    code = ctx.run_container(f"scan-{step}", argv, env=env, mounts=mounts,
                                             networks=[ctx.networks["ctl"], ctx.networks["sbx"]], user=ctx.SCAN_UID,
                                             tail_events=(step == "scan"), audit=ctx.audit_exec)
                    if td is not None:
                        try:
                            td.after_scan(code == 0 and not ctx.cancelled())
                        except Exception as e:      # noqa: BLE001
                            ctx.sink.event("scan", "testdata.not_kept", status="failed", message=f"saved test data not kept: {e}"[:300])
                finally:
                    if slot is not None:
                        slot.release()
                exits[step] = code
                ctx.sink.event("scan", f"step.{'finished' if code in (0, 3) else 'failed'}",
                               status="finished" if code in (0, 3) else "failed",
                               message=f"{step} exit {code}", data={"step": step, "exit_code": code})
                if code == 3 and step == "compare":
                    continue        # threshold crossed: a result
                if code != 0 and required:
                    reason = "timeout" if ctx.timed_out else ("cancelled" if ctx.cancelled() else "scan_failed")
                    if oom_resumable(ctx, step, reason):
                        # what the scan paid for (agent answers, finished stages, a bench checkpoint) is on the state
                        # volume, and the scan resumes from it: the server may try the job again
                        return PhaseResult(False, code, f"{step} ran out of memory; a retry resumes from the out volume",
                                           state_reason=reason, retry=True)
                    from ..job import exit_meaning
                    meaning = exit_meaning(code, f"scan-{step}" in (getattr(ctx, "oom_roles", None) or []))
                    said = f"{step} exited {code}" + (f" ({meaning})" if meaning else "")
                    ctx.sink.line(ctx.phase, "runner", said + "\n")
                    return PhaseResult(False, code, said, state_reason=reason)
                if step == "scan" and ctx.job.get("kind") == "pr_scan":
                    dirs = engine_dirs(ctx.docker.read_file(ctx.reader(), "/out/engines.json"))
                    steps += pr_steps(ctx, dirs)
        finally:
            for r in routes:
                ctx.gateway.close(r)
        ctx.step_exits = exits
        return PhaseResult(True, exits.get("scan", 0), ", ".join(f"{k} {v}" for k, v in exits.items()))
