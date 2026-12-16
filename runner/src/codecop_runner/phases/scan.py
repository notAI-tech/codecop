"""Phase 3, scan: the existing CodeCop CLI, unchanged, in the job image.

Nothing of the scan is re-implemented here: this module only builds the command lines and runs each one in a fresh
container (src read-only, out read-write, tmpfs /tmp, $HOME and /work) on the job's control and sandbox networks.

  scan     codecop scan /src/<name> --out /out --engine E --yes --budget B [--parts P] (--upload | --no-upload) [--no-agent]
  pr_scan  codecop scan … --changed-since origin/<base> --no-upload
           codecop ci questions /src/<name> --out /out --changed-since origin/<base>     (when the CLI has it)
           codecop ci proofs /src/<name> --out /out --base origin/<base>                 (when the CLI has it: what the change
                                                         must prove, the proof that came with it (job.proofs), CodeCop's own
                                                         run of the rest: /out/proofs.json. The agent's settings reach it
                                                         only to pick the questions (proof_picks), with its own cap)
           codecop ci compare /src/<name> --out /out --base-branch <base> --fail-on F --markdown /out/comment.md --json /out/compare.json
           codecop apply /src/<name> --out /out/<engine>          (per engine dir of /out/engines.json)
           codecop ci suggest … --json /out/suggestions.json --markdown /out/comment.md   (skipped while the CLI lacks it)
           codecop verify-one --base /out/.verify-base --out /out --finding F --file P --symbol S   (job.verify: a check of
                                                                                                     one finding's change)

`ci compare` exit 3 (threshold crossed) is a result, not a failure. A failing apply or suggest is reported and does
not fail the job: the comparison is the result.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re

from .. import agentenv
from . import Phase, PhaseResult

PARTS = ("database", "code", "frontend")    # `codecop scan --parts` (cli scanparts.PARTS); job.parts lists the job's
DEFAULT_PARTS = ("database", "code")        # a scan without --parts (cli scanparts.DEFAULT)



def scan_env(ctx) -> dict[str, str]:
    """Placeholders only: the gateway replaces them with the real credentials on the way out."""
    env = {
        "CODECOP_EVENTS_FILE": "/out/events.jsonl",
        # the out dir may be the repository's state volume, shared by its jobs: the CLI continues the server run it left
        # in run.json only for the same job, so a later job (a top-up, a scan after a cancelled one) gets its own run
        "CODECOP_JOB_ID": str(ctx.job.get("id") or ""),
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
        # discovery's per-file cache: seeded from the repository's last scan of the default branch (seed_file_cache), and
        # returned by such a scan as the artifact file_cache.json.gz; capped (an older CLI ignores both)
        "CODECOP_FILE_CACHE": "/out/" + FILE_CACHE_PATH,
        "CODECOP_FILE_CACHE_MB": str(FILE_CACHE_MB),
        # whose key the gateway puts on the agent calls (org, runner_key, or CodeCop's own): the comment says who paid
        "CODECOP_BILLING_SOURCE": str(ctx.job.get("billing_source") or ""),
        # the project the run uploads to; it may hold several repositories, whose tables the scan reads from the server
        "CODECOP_PROJECT": str(ctx.job.get("project") or ""),
        # the pull request's title: no question is asked about a function it names (ci compare)
        "CODECOP_PR_TITLE": str((ctx.job.get("pr") or {}).get("title") or "")[:500],
    }
    env.update(exec_env(ctx))
    fe = ctx.job.get("frontend") if isinstance(ctx.job.get("frontend"), dict) else {}
    if isinstance(fe.get("npmrc"), dict) and ctx.networks.get("npm"):
        # what the stored .npmrc covers (hosts, scopes, the default registry), never its content: the Docker filter adds
        # the file to the Node install container (dockerfilter.py)
        env["CODECOP_UI_NPMRC"] = json.dumps({k: fe["npmrc"].get(k) for k in ("registry", "scopes", "hosts", "auth_hosts", "env")})
    if getattr(ctx, "package_sources", None):
        env["CODECOP_UI_PACKAGE_SOURCES"] = json.dumps(ctx.package_sources)
    leads = ctx.job.get("prove_leads")
    if isinstance(leads, list) and leads:
        # the leads a person asked to prove on demand ([{id, title}]): the scan's prover proves them whatever their rating
        env["CODECOP_PROVE_LEADS"] = json.dumps([{"id": str(x.get("id") or "")[:12], "title": str(x.get("title") or "")[:300]}
                                                 for x in leads[:20] if isinstance(x, dict)])
    if ctx.console:
        env.update({"CODECOP_SERVER": "http://gateway:8080/codecop", "CODECOP_TOKEN": "job"})
    if ctx.agent_mode == "agent":
        env.update(agentenv.env(ctx.job, ctx.secrets.get("agent")))
        if ctx.job.get("llm_agent") is True:
            env["CODECOP_LLM_AGENT"] = "1"      # the model-call kind's agent questions (setting agent.llm_questions); an older CLI ignores it
        # what the run may spend past its budget to finish issues it found (the CLI's bump): the console's figure, never
        # the repository's own codecop.toml (null: bumps off). A local document without the key keeps the CLI's own.
        if "bump_usd" in ctx.job or ctx.console:
            bump = ctx.job.get("bump_usd")
            env["CODECOP_BUMP_USD"] = f"{float(bump):g}" if isinstance(bump, (int, float)) and not isinstance(bump, bool) and bump > 0 else "0"
        pb = pr_budget(ctx.job)
        if pb:      # the console's floor and cap (cli prbudget.py), never the repository's own codecop.toml
            env.update({"CODECOP_PR_BUDGET_USD": f"{pb['floor_usd']:g}", "CODECOP_PR_BUDGET_CAP_USD": f"{pb['cap_usd']:g}",
                        "CODECOP_PR_BUDGET_SCALE": "1"})
    return env


def exec_env(ctx) -> dict[str, str]:
    """The execution level and the exec container's settings (job.exec). A fork pull request is `replay` here too, whatever
    the document says; the install step's network and the cache volume are the job's own."""
    ex = ctx.job.get("exec") if isinstance(ctx.job.get("exec"), dict) else {}
    fork = bool(ex.get("fork")) or bool((ctx.job.get("pr") or {}).get("fork"))
    level = str(ex.get("level", "functions"))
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
    if pr_budget(job) and ctx.agent_mode == "agent":
        pass        # the budget grows with the change, from floor to cap (scan_env): no --budget, which would fix it
    elif budget is not None and ctx.agent_mode == "agent":
        argv += ["--budget", f"{float(budget):g}"]
    if ctx.agent_mode != "agent":
        argv.append("--no-agent")
    elif job.get("top_up"):
        argv.append("--top-up")         # an authorized top-up: only what the last scan left for money, nothing paid twice
        step = job.get("top_up_step")
        if isinstance(step, str) and re.fullmatch(r"wins|[1-9][0-9]{0,4}", step):
            argv += ["--area", step]    # a large repository: one step of the size plan (an area, or the wins' reviews)
    parts = [p for p in PARTS if p in (job.get("parts") or ())]
    if parts and parts != list(DEFAULT_PARTS):
        argv += ["--parts", ",".join(parts)]    # not the default parts; database and code: no flag, an older CLI keeps working
    if job.get("kind") == "pr_scan":
        return argv + ["--changed-since", f"origin/{base_branch(ctx)}", "--no-upload"]
    return argv + (["--upload"] if ctx.console else ["--no-upload"])


def pr_budget(job: dict) -> dict | None:
    """{floor_usd, cap_usd} of a pull-request scan whose budget grows with its change (job.pr_budget), else None."""
    pb = job.get("pr_budget")
    if job.get("kind") != "pr_scan" or not isinstance(pb, dict):
        return None
    try:
        floor, cap = float(pb["floor_usd"]), float(pb["cap_usd"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"floor_usd": max(floor, 0.0), "cap_usd": max(cap, floor, 0.0)}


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
    elif not ctx.console:
        # no console to ask and no earlier scan of the default branch on this runner: a base dir that holds no run, so
        # the change is judged on its changed lines (`codecop ci compare` without a base run) instead of asking for a token
        compare += ["--base-out", "/out/.no-base"]
    steps = []
    if ctx.cli_has("ci questions"):
        # functions that give a different result than before: asked on the pull request, never a failure of the job
        steps.append(("questions", ["codecop", "ci", "questions", src, "--out", "/out", "--changed-since", f"origin/{base}"], False))
    proof = pr.get("proof") if isinstance(pr.get("proof"), dict) else {}
    if ctx.cli_has("ci logic") and proof.get("mode", "report") != "off":
        # the change's logic per entry point, before and after (logic.json): before the proof list, which carries it. It
        # follows the proof setting (off: not computed) and never fails the job (report only, also when proof is required)
        steps.append(("logic", ["codecop", "ci", "logic", src, "--out", "/out", "--base", f"origin/{base}"], False))
    if ctx.cli_has("ci proofs") and proof.get("mode", "report") != "off":
        # the change's proof list before the comparison, which words it and applies the setting proof.pull_requests
        # (report: shown in the comment, never fails; required: the check fails for required rows with no proof)
        req = proof.get("required")
        steps.append(("proofs", ["codecop", "ci", "proofs", src, "--out", "/out", "--base", f"origin/{base}"]
                      + (["--only-codecop-proof"] if proof.get("only_codecop_proof") else [])
                      + (["--required", ",".join(str(x) for x in req) or "none"] if isinstance(req, list) else [])
                      + (["--query-ms", ",".join(str(int(x)) for x in proof["query_ms"])]
                         if isinstance(proof.get("query_ms"), list) and len(proof["query_ms"]) == 2 else [])
                      + (["--query-read-mb", ",".join(str(int(x)) for x in proof["query_read_mb"])]
                         if isinstance(proof.get("query_read_mb"), list) and len(proof["query_read_mb"]) == 2 else [])
                      + sizes_flags(proof), False))
        if proof.get("mode") == "required":
            compare.append("--require-proof")
    steps.append(("compare", compare, True))
    for d in dirs:
        steps.append((f"apply-{d.rsplit('/', 1)[-1]}", ["codecop", "apply", src, "--out", d], False))
    if pr.get("suggest", True) and ctx.cli_has("ci suggest"):
        steps.append(("suggest", ["codecop", "ci", "suggest", src, "--out", "/out", "--changed-since", f"origin/{base}",
                                  "--json", "/out/suggestions.json", "--markdown", "/out/comment.md"], False))
    v = job.get("verify")
    if isinstance(v, dict) and v.get("fingerprint") and ctx.cli_has("verify-one"):
        # the changed statement against the original on the base scan's data: /out/verify.json (never fails the job)
        steps.append(("verify", ["codecop", "verify-one", "--base", "/out/.verify-base", "--out", "/out",
                                 "--finding", str(v["fingerprint"]), "--file", str(v.get("file") or ""),
                                 "--symbol", str(v.get("symbol") or "")], False))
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


SIZES_SEED = "mkdir -p /out/learnings && cat > /out/learnings/table_sizes.json"


def seed_table_sizes(ctx, mounts) -> None:
    """The repository's stated table sizes (job.table_sizes) into /out/learnings/table_sizes.json, where the CLI judges a
    finding's worth with them (statedsizes.py)."""
    doc = ctx.job.get("table_sizes")
    if not isinstance(doc, dict) or not isinstance(doc.get("tables"), dict):
        return
    out = [m for m in mounts if m[1] == "/out"]
    code = ctx.run_container("table-sizes-seed", ["sh", "-c", SIZES_SEED], mounts=out, networks=[], user=ctx.SCAN_UID,
                             stdin=json.dumps(doc) + "\n")
    if code != 0:
        ctx.sink.event("scan", "table_sizes.seed_failed", status="progress", message=f"the table sizes were not written (exit {code})")


PULLS_SEED = "mkdir -p /out/learnings && cat > /out/learnings/history_pulls.json"


def seed_history_pulls(ctx, mounts) -> None:
    """The repository's merged pull requests (job.history_pulls: number, title, description) into
    /out/learnings/history_pulls.json, where the CLI's build of learnings from the fix history reads them beside the
    commits (history.py). They travel in the job document: the scan itself reaches no code host."""
    pulls = ctx.job.get("history_pulls")
    if not isinstance(pulls, list) or not pulls:
        return
    out = [m for m in mounts if m[1] == "/out"]
    code = ctx.run_container("history-pulls-seed", ["sh", "-c", PULLS_SEED], mounts=out, networks=[], user=ctx.SCAN_UID,
                             stdin=json.dumps({"schema_version": 1, "pulls": [p for p in pulls if isinstance(p, dict)]}) + "\n")
    if code != 0:
        ctx.sink.event("scan", "history_pulls.seed_failed", status="progress", message=f"the pull request texts were not written (exit {code})")


FILE_CACHE_PATH = "filecache/filecache.json.gz"     # in the out dir, where CODECOP_FILE_CACHE points the CLI
FILE_CACHE_MB = 256             # the CLI's cap on its store, before compression (about 8 to 10 times smaller on disk)
FILE_CACHE_BYTES = 64 * 1024 * 1024     # larger than this either way: not carried (the console's cap)
FILE_CACHE_SEED = ("set -eu; mkdir -p /out/filecache; base64 -d > /out/filecache/.seed.tmp; "
                   "mv /out/filecache/.seed.tmp /out/" + FILE_CACHE_PATH)


def file_cache(data) -> bytes | None:
    """A store fit to carry: gzip bytes, at most FILE_CACHE_BYTES (the CLI checks the inside and ignores a bad one)."""
    if not isinstance(data, (bytes, bytearray)) or not bytes(data[:2]) == b"\x1f\x8b" or len(data) > FILE_CACHE_BYTES:
        return None
    return bytes(data)


def seed_file_cache(ctx, mounts) -> None:
    """The repository's per-file discovery cache the console kept from its last scan of the default branch (job.file_cache:
    {name, bytes, sha256}; the worker downloads it) into /out/filecache/filecache.json.gz, where the CLI reads it: the scan
    reads again only the files that changed. None (the first scan, or nothing kept): a store the out dir may already hold
    stays, or every file is read. A download that fails, or bytes that do not match, are a slower scan, never a failed one."""
    spec = ctx.job.get("file_cache") if ctx.job.get("kind") in ("scan", "pr_scan") else None
    get = getattr(ctx, "file_cache", None)
    if not isinstance(spec, dict) or not callable(get):
        return
    try:
        data = get()
    except Exception as e:      # noqa: BLE001 -- the scan goes on without it
        ctx.sink.event("scan", "file_cache.seed_failed", status="progress", message=f"the file cache was not downloaded ({type(e).__name__})")
        return
    if file_cache(data) is None or (spec.get("sha256") and hashlib.sha256(data).hexdigest() != spec["sha256"]):
        ctx.sink.event("scan", "file_cache.seed_failed", status="progress", message="the file cache was not usable: every file is read")
        return
    out = [m for m in mounts if m[1] == "/out"]
    code = ctx.run_container("file-cache-seed", ["sh", "-c", FILE_CACHE_SEED], mounts=out, networks=[], user=ctx.SCAN_UID,
                             stdin=base64.b64encode(data).decode() + "\n")
    if code != 0:
        ctx.sink.event("scan", "file_cache.seed_failed", status="progress", message=f"the file cache was not written (exit {code})")


HISTORY_STATE_SEED = "mkdir -p /out/learnings && cat > /out/learnings/history_state.json"
HISTORY_STATE_PATH = "learnings/history_state.json"     # in the out dir: read back and returned as history_state.json
HISTORY_STATE_BYTES = 512 * 1024    # larger than this either way: not carried (the CLI keeps its copy under 400 KB)


def history_state(doc) -> dict | None:
    """A mining state fit to carry (a JSON object with a version, small), else None."""
    if isinstance(doc, (bytes, str)):
        if len(doc) > HISTORY_STATE_BYTES:
            return None
        try:
            doc = json.loads(doc)
        except ValueError:
            return None
    if not isinstance(doc, dict) or not isinstance(doc.get("version"), int) or isinstance(doc.get("version"), bool):
        return None
    return doc if len(json.dumps(doc, separators=(",", ":"))) <= HISTORY_STATE_BYTES else None


def seed_history_state(ctx, mounts) -> None:
    """The repository's fix-history mining state the console kept from its last full scan (job.history_state: the last
    commit read, the fixes read, the counts, the build marks) into /out/learnings/history_state.json, where the CLI's
    history.py reads it: the scan then reads only the commits since, and builds again only when new fixes arrived. None
    (the first scan, or nothing kept): the file the out dir may already hold stays, or the history is read from the
    start. The CLI ignores a state of another version, and one whose last commit is no longer in the history."""
    doc = history_state(ctx.job.get("history_state")) if ctx.job.get("kind") == "scan" else None
    if doc is None:
        return
    out = [m for m in mounts if m[1] == "/out"]
    code = ctx.run_container("history-state-seed", ["sh", "-c", HISTORY_STATE_SEED], mounts=out, networks=[], user=ctx.SCAN_UID,
                             stdin=json.dumps(doc, separators=(",", ":")) + "\n")
    if code != 0:
        ctx.sink.event("scan", "history_state.seed_failed", status="progress", message=f"the fix history state was not written (exit {code})")


def sizes_flags(proof: dict) -> list[str]:
    """`ci proofs` flags for CodeCop's own three sizes of a new query (the settings proof.query_memory_mb,
    proof.ci_sizes_max, proof.sizes_max_rows), each only when the job document has it (no memory budget: the CLI takes
    the engine's own, 2000 MB on ClickHouse and 50 MB on other engines)."""
    out = []
    for key, flag, least in (("query_memory_mb", "--query-memory-mb", 1), ("sizes_max", "--sizes-max", 0), ("sizes_max_rows", "--sizes-max-rows", 1)):
        v = proof.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= least:
            out += [flag, str(v)]
    return out


PROOFS_SEED = "mkdir -p /out/proofs && cat > /out/proofs/{name}"
PROOF_PICK_USD = 1.00       # what the model's pick of a change's questions may spend (job.pr.proof.pick_usd overrides)


def proof_picks(ctx) -> bool:
    """Whether the proof step may ask the job's model which questions the change gets: only a job that has a model set
    up (agent mode, the organisation's key or CodeCop's, through the gateway like the scan's calls), and not when the
    job says no (job.pr.proof.pick false). Otherwise the step runs without the agent's settings and cannot spend."""
    proof = (ctx.job.get("pr") or {}).get("proof") if isinstance((ctx.job.get("pr") or {}).get("proof"), dict) else {}
    # a pick budget of 0 (proof.pick_usd): CodeCop's own order, the step cannot spend
    return ctx.agent_mode == "agent" and proof.get("pick") is not False and proof.get("pick_usd") != 0


def proofs_env(ctx, env: dict) -> dict:
    """The proof step's environment from the scan's: with a model set up, the agent's settings stay and the step is told
    it may pick the questions with it, capped; without one they are removed."""
    if proof_picks(ctx):
        proof = (ctx.job.get("pr") or {}).get("proof") if isinstance((ctx.job.get("pr") or {}).get("proof"), dict) else {}
        cap = proof.get("pick_usd")
        cap = float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap >= 0 else PROOF_PICK_USD
        return {**env, "CODECOP_PROOF_PICK": "model", "CODECOP_PROOF_PICK_USD": f"{cap:g}"}
    if ctx.agent_mode == "agent":
        for k in agentenv.env(ctx.job, ctx.secrets.get("agent")):
            env.pop(k, None)
    return env


LOGIC_USD = 0.50            # what the logic change of one pull request may spend (job.pr.logic_usd overrides)
LOGIC_SEED = "mkdir -p /out/logic && cat > /out/logic/pr.json"


def logic_env(ctx, env: dict) -> dict:
    """The logic step's environment from the scan's: with a model set up for the job (agent mode), the agent's settings
    stay and the spend is capped (CODECOP_LOGIC_USD); without one they are removed and the step reads no model."""
    pr = ctx.job.get("pr") if isinstance(ctx.job.get("pr"), dict) else {}
    cap = pr.get("logic_usd")
    cap = float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap >= 0 else LOGIC_USD
    if ctx.agent_mode == "agent" and cap > 0:
        return {**env, "CODECOP_LOGIC_USD": f"{cap:g}"}
    if ctx.agent_mode == "agent":
        for k in agentenv.env(ctx.job, ctx.secrets.get("agent")):
            env.pop(k, None)
    return {**env, "CODECOP_LOGIC": "off"}


def seed_logic(ctx, mounts) -> None:
    """The pull request's title and description (job.pr.title, job.pr.body) into /out/logic/pr.json, where `codecop ci
    logic` compares them with the change it computes. Text someone wrote: data for the comparison, nothing more."""
    pr = ctx.job.get("pr") if isinstance(ctx.job.get("pr"), dict) else None
    if ctx.job.get("kind") != "pr_scan" or pr is None:
        return
    doc = {"title": str(pr.get("title") or "")[:500], "body": str(pr.get("body") or "")[:20000]}
    out = [m for m in mounts if m[1] == "/out"]
    code = ctx.run_container("logic-seed", ["sh", "-c", LOGIC_SEED], mounts=out, networks=[], user=ctx.SCAN_UID,
                             stdin=json.dumps(doc) + "\n")
    if code != 0:
        ctx.sink.event("scan", "logic.seed_failed", status="progress", message=f"the pull request's description was not written (exit {code})")


def seed_proofs(ctx, mounts) -> None:
    """The proof records that came with this change (job.proofs: {records: [record], own: [record]}, the lines of
    schemas/proof.schema.json the server holds for it) where `codecop ci proofs` takes them: `records` (what an agent or
    a person recorded) into /out/proofs/came.jsonl, `own` (what CodeCop's own earlier jobs recorded) into
    /out/proofs/own.jsonl. A line saying `by: codecop` counts only from the second file. No key: none came. `pick`
    (the questions your agent picked for this base and head, sent with the change) goes into /out/proofs/pick.json: the
    proof step uses it instead of asking a model."""
    doc = ctx.job.get("proofs")
    if ctx.job.get("kind") != "pr_scan" or not isinstance(doc, dict):
        return
    out = [m for m in mounts if m[1] == "/out"]
    for key, name in (("records", "came"), ("own", "own")):
        records = [r for r in doc.get(key) or [] if isinstance(r, dict)] if isinstance(doc.get(key), list) else []
        if not records:
            continue
        code = ctx.run_container(f"proofs-seed-{name}", ["sh", "-c", PROOFS_SEED.format(name=name + ".jsonl")], mounts=out, networks=[], user=ctx.SCAN_UID,
                                 stdin="".join(json.dumps(r) + "\n" for r in records))
        if code != 0:
            ctx.sink.event("scan", "proofs.seed_failed", status="progress", message=f"the proof that came with the change was not written (exit {code})")
    # a pick of another base or head is not used (the proof step compares both), so an older file left on a repository's
    # state volume does no harm
    pick = doc.get("pick") if isinstance(doc.get("pick"), dict) else None
    if pick:
        code = ctx.run_container("proofs-seed-pick", ["sh", "-c", PROOFS_SEED.format(name="pick.json")], mounts=out, networks=[], user=ctx.SCAN_UID,
                                 stdin=json.dumps(pick) + "\n")
        if code != 0:
            ctx.sink.event("scan", "proofs.seed_failed", status="progress", message=f"the pick that came with the change was not written (exit {code})")


UI_SEED = "mkdir -p /out/ui && cat > /out/ui/{name}.json"


def seed_ui_profiles(ctx, mounts) -> None:
    """The repository's stored product and render profiles (job.frontend) into /out/ui/profile.json and
    /out/ui/render_profile.json: the CLI keeps the fields a person answered and repairs the render profile."""
    fe = ctx.job.get("frontend")
    if not isinstance(fe, dict):
        return
    out = [m for m in mounts if m[1] == "/out"]
    for key, name in (("product_profile", "profile"), ("render_profile", "render_profile")):
        if isinstance(fe.get(key), dict):
            code = ctx.run_container(f"ui-seed-{name.replace('_', '-')}", ["sh", "-c", UI_SEED.format(name=name)], mounts=out,
                                     networks=[], user=ctx.SCAN_UID, stdin=json.dumps(fe[key]) + "\n")
            if code != 0:
                ctx.sink.event("scan", "ui.seed_failed", status="progress", message=f"the stored {name} was not written (exit {code})")


class ScanPhase(Phase):
    name = "scan"

    def applies(self, ctx) -> bool:
        return bool(ctx.job.get("repo")) and ctx.job.get("kind") in ("scan", "pr_scan")

    def run(self, ctx) -> PhaseResult:
        mounts = [(ctx.volumes["src"], "/src", True), (ctx.volumes["out"], "/out", False)]
        if ctx.base_out:
            mounts.append((ctx.base_out, "/base", True))
        routes = ["docker"] + (["codecop"] if ctx.console else []) + ([agentenv.provider(ctx.job)] if ctx.agent_mode == "agent" else [])
        for r in routes:
            ctx.gateway.open(r)
        exits: dict[str, int] = {}
        try:
            seed_learnings(ctx, mounts)
            seed_table_sizes(ctx, mounts)
            seed_history_pulls(ctx, mounts)
            seed_history_state(ctx, mounts)
            seed_file_cache(ctx, mounts)
            seed_ui_profiles(ctx, mounts)
            seed_proofs(ctx, mounts)
            seed_logic(ctx, mounts)
            steps = [("scan", scan_command(ctx), True)]
            i = 0
            while i < len(steps):
                step, argv, required = steps[i]
                i += 1
                if ctx.cancelled():
                    return PhaseResult(False, None, "cancelled", state_reason=ctx.cancel_reason or "cancelled")
                slot = getattr(ctx.opts, "sandbox_slots", None) if step in ("scan", "verify", "proofs") else None
                if slot is not None and not wait_for_slot(ctx, slot):
                    return PhaseResult(False, None, "cancelled while waiting", state_reason=ctx.cancel_reason or "cancelled")
                try:
                    env = scan_env(ctx)
                    if step == "proofs":
                        # the proof step asks a model for one thing only, the pick of the questions, and only when the
                        # job has a model set up; otherwise it runs without the agent's settings and cannot spend
                        env = proofs_env(ctx, env)
                    elif step == "logic":
                        env = logic_env(ctx, env)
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
