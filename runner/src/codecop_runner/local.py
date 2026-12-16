"""`codecop-runner local`: one job with no console. The same phases, containers, gateway and cleanup as a claimed job;
the job document is built here, events and the log go to a directory, and the out dir is copied there at the end.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets as pysecrets
import sys
import urllib.parse
from pathlib import Path

from . import docker as dk
from .config import Config
from .events import LocalSink
from .job import Job, JobOptions, Limits
from .redact import GLOBAL, Redactor, secret_values
from .worker import Admission, slot_cpuset, resolve_io

GIB = 2**30


def repo_name(repo: str) -> str:
    if re.match(r"^[a-z]+://", repo):
        path = urllib.parse.urlsplit(repo).path
    else:
        path = str(Path(repo).resolve())
    name = path.rstrip("/").rsplit("/", 1)[-1]
    return name[:-4] if name.endswith(".git") else name


def build_prove_doc(bundle: bytes, command: list[str], engine: str, limits: Limits) -> dict:
    """A `prove` job's document, as the console would send it (no repository, no git credential, no agent key)."""
    import hashlib
    job = {"id": "job_local_" + pysecrets.token_hex(6), "kind": "prove", "trigger": "cli", "attempt": 1, "lease_seconds": 0,
           "heartbeat_seconds": 20, "org": {"id": 0, "slug": "local"}, "repo": None, "project": None, "ref": "", "head_sha": "",
           "base_ref": "", "base_sha": "", "pr_number": None, "agent_mode": "free", "billing_source": "none", "budget_usd": None,
           "engine": engine, "limits": limits.to_dict(), "pr": None, "db": {"connections": []},
           "console": {"url": "", "job_url": ""},
           "input": {"name": "input.tar.gz", "bytes": len(bundle), "sha256": hashlib.sha256(bundle).hexdigest(),
                     "command": command, "max_output_bytes": 256 * 2**20}}
    return {"schema_version": 1, "job": job, "secrets": {"git": None, "agent": None, "console": {"token": ""}, "db": []},
            "images": {"job": "", "sandbox_allow": ["clickhouse/clickhouse-server", "postgres"]}}


def build_doc(repo: str, *, pr: int | None, ref: str | None, free: bool, budget: float | None, engine: str,
              git_token: str = "", agent_key: str = "", limits: Limits | None = None, paths: list[str] | None = None,
              map_steps: str | None = None, change: str | None = None, proofs: list[dict] | None = None,
              proof: dict | None = None) -> tuple[dict, str]:
    """(job document, local source path or ""). `change`: the change check of a branch that has no pull request (the same
    job as a pull request's, against the default branch). `proofs`: the proof records that came with the change;
    `proof`: {mode: off | report | required, only_codecop_proof, required}, the proof step and its gate."""
    local_source = ""
    upstream = ""
    if re.match(r"^https?://", repo):
        upstream = repo if repo.endswith(".git") else repo.rstrip("/") + ".git"
        full_name = urllib.parse.urlsplit(repo).path.strip("/").removesuffix(".git")
    else:
        local_source = str(Path(repo).resolve())
        if not Path(local_source, ".git").exists():
            raise SystemExit(f"{repo} is not a git repository")
        full_name = "local/" + repo_name(repo)
    name = repo_name(repo)
    kind = "map" if map_steps is not None else "pr_scan" if pr or change else "scan"
    if change and not pr:
        ref = change if change.startswith("refs/") else f"refs/heads/{change}"
    job_id = "job_local_" + pysecrets.token_hex(6)
    # the same shape as a claimed job (schemas/runner_job.schema.json); base_ref "@default": fetch resolves the
    # remote's default branch
    job = {
        "id": job_id, "kind": kind, "trigger": "manual", "attempt": 1, "lease_seconds": 0, "heartbeat_seconds": 20,
        "org": {"id": 0, "slug": "local"},
        "repo": {"id": 0, "full_name": full_name, "name": name, "default_branch": "", "private": bool(git_token)},
        "project": name, "ref": f"refs/pull/{pr}/head" if pr else (ref or "HEAD"), "head_sha": "",
        "base_ref": "@default" if kind == "pr_scan" else "", "base_sha": "", "pr_number": pr,
        "agent_mode": "free" if free else "agent", "billing_source": "none" if free else "runner_key",
        "budget_usd": None if free else budget, "engine": engine, "limits": (limits or Limits()).to_dict(),
        "pr": {"fail_on": "never", "suggest": True, "suggest_max": 20, "fork": False, **({"proof": proof} if proof else {})}
        if kind == "pr_scan" else None,
        "proofs": {"records": proofs} if proofs and kind == "pr_scan" else None,
        "db": {"connections": []}, "console": {"url": "", "job_url": ""}, "input": None,
        # the execution level (docs/kinds.md section 11): the console's default unless CODECOP_EXEC_LEVEL says otherwise
        "exec": {"level": os.environ.get("CODECOP_EXEC_LEVEL") if os.environ.get("CODECOP_EXEC_LEVEL") in ("replay", "snippets", "functions")
                 else "functions", "fork": False},
        "scope": {"parts": [], "paths": list(paths or [])} if paths else None,
        "map": {"steps": [x for x in (map_steps or "").split(",") if x], "mode": "free"} if map_steps is not None else None,
    }
    sec: dict = {"git": None, "agent": None, "console": {"token": ""}, "db": []}
    if upstream:
        sec["git"] = {"upstream": upstream, "header": None, "expires_at": None}
        if git_token:
            basic = base64.b64encode(f"x-access-token:{git_token}".encode()).decode()
            sec["git"]["header"] = f"Authorization: Basic {basic}"
    if agent_key and not free:
        sec["agent"] = {"source": "runner", "upstream": "https://api.anthropic.com", "key": agent_key}
    images = {"job": "", "sandbox_allow": ["clickhouse/clickhouse-server", "postgres"]}
    return {"schema_version": 1, "job": job, "secrets": sec, "images": images}, local_source


def learnings_of(path: str | None) -> list[dict] | None:
    """The learnings a local job is seeded with, as the console would seed it: a JSON list in the CLI's form, or
    {"entries": [...]}; None when no file is given or it holds no list."""
    if not path or not Path(path).is_file():
        return None
    try:
        got = json.loads(Path(path).read_text(errors="replace"))
    except ValueError:
        return None
    got = got.get("entries") if isinstance(got, dict) else got
    return [e for e in got if isinstance(e, dict)] if isinstance(got, list) else None


def run_local(cfg: Config, repo: str, *, pr: int | None = None, ref: str | None = None, free: bool = False,
              budget: float | None = None, engine: str = "auto", out: str | None = None, audit_exec: bool = False,
              git_credential_stdin: bool = False, agent_key_env: str = "ANTHROPIC_API_KEY",
              prove_bundle: str | None = None, prove_command: list[str] | None = None, paths: list[str] | None = None,
              map_steps: str | None = None, change: str | None = None, proofs_file: str | None = None,
              proof: dict | None = None, pick_file: str | None = None, history_state_file: str | None = None,
              learnings_file: str | None = None, file_cache_file: str | None = None) -> int:
    git_token = sys.stdin.readline().strip() if git_credential_stdin else ""
    agent_key = "" if free else os.environ.get(cfg.agent_key_env or agent_key_env, "")
    if not free and not agent_key:
        print(f"No agent key in ${cfg.agent_key_env or agent_key_env}: running in free mode.", file=sys.stderr)
        free = True
    adm = Admission(cfg)
    limits = adm.fit(Limits(timeout_seconds=cfg.timeout_seconds))
    limits.sandbox_cpuset = slot_cpuset(cfg, int(os.environ.get("CODECOP_RUNNER_SLOT", "0") or 0))
    bundle = Path(prove_bundle).read_bytes() if prove_bundle else b""
    came = None
    if proofs_file and Path(proofs_file).is_file():     # one record a line (records.jsonl); no file: none came
        came = []
        for line in Path(proofs_file).read_text(errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                came.append(rec)
    if prove_bundle:
        doc, local_source = build_prove_doc(bundle, prove_command or ["codecop", "bench", "/work", "--out", "/out"], engine, limits), ""
    else:
        doc, local_source = build_doc(repo, pr=pr, ref=ref, free=free, budget=budget, engine=engine,
                                      git_token=git_token, agent_key=agent_key, limits=limits, paths=paths, map_steps=map_steps,
                                      change=change, proofs=came, proof=proof)
        got = learnings_of(learnings_file)
        if got is not None:     # what the console seeds a job with (job.learnings)
            doc["job"]["learnings"] = got
        if pick_file and Path(pick_file).is_file() and doc["job"].get("kind") == "pr_scan":
            try:        # the questions an agent picked for this change (job.proofs.pick)
                pick = json.loads(Path(pick_file).read_text(errors="replace"))
            except ValueError:
                pick = None
            if isinstance(pick, dict):
                doc["job"]["proofs"] = {**(doc["job"].get("proofs") or {}), "pick": pick}
        if history_state_file and Path(history_state_file).is_file() and doc["job"].get("kind") == "scan":
            from .phases.scan import history_state     # the fix-history state an earlier job returned (job.history_state)
            doc["job"]["history_state"] = history_state(Path(history_state_file).read_bytes())
    seeded = b""
    if file_cache_file and Path(file_cache_file).is_file() and doc["job"].get("kind") in ("scan", "pr_scan"):
        from .phases.scan import file_cache     # the per-file discovery cache an earlier job returned (job.file_cache)
        seeded = file_cache(Path(file_cache_file).read_bytes()) or b""
        if seeded:
            import hashlib
            doc["job"]["file_cache"] = {"name": "file_cache.json.gz", "bytes": len(seeded), "sha256": hashlib.sha256(seeded).hexdigest()}
    del git_token, agent_key
    jid = doc["job"]["id"]
    out_dir = Path(out or (cfg.work_path / "local" / jid)).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    redactor = Redactor(secret_values(doc["secrets"]))
    GLOBAL.add(*redactor.values)
    sink = LocalSink(redactor, out_dir).start()
    opts = JobOptions(job_image=cfg.job_image, runner_image=cfg.runner_image, runner_id=cfg.runner_id or "local",
                      console_url="", docker_socket=cfg.docker_socket, sandbox_runtime=cfg.sandbox_runtime,
                      sandbox_allow=cfg.sandbox_allow, sandbox_max_containers=cfg.sandbox_max_containers,
                      pids_limit=cfg.pids_limit, stop_grace_seconds=cfg.stop_grace_seconds, audit_exec=audit_exec,
                      local_source=local_source, artifacts_dir=out_dir, gateway_networks=cfg.gateway_networks,
                      gateway_security_opts=cfg.gateway_security_opts,
                      # saved test data as the worker keeps it (runner.toml testdata), so a second local job reuses it
                      testdata_dir=str(cfg.work_path) if cfg.testdata else "",
                      testdata_budget_bytes=int(cfg.testdata_budget_gb * 2**30),
                      **resolve_io(cfg, dk.Docker(cfg.docker_bin)))
    job = Job(doc, limits, opts, dk.Docker(cfg.docker_bin), sink, redactor)
    if bundle:
        job.ctx.input_bundle = lambda: bundle
    if seeded:
        job.ctx.file_cache = lambda: seeded
    import signal

    def stop(signum, frame):
        job.ctx.cancel("cancelled")
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    print(f"job {jid}: {doc['job']['kind']} of {(doc['job']['repo'] or {}).get('full_name', 'an input bundle')} ({doc['job']['agent_mode']}), "
          f"limits job {limits.job_cpus:g} CPU / {limits.job_memory_bytes / GIB:.1f} GB, sandbox {limits.sandbox_cpus:g} CPU / "
          f"{limits.sandbox_memory_bytes / GIB:.1f} GB; output in {out_dir}", flush=True)
    try:
        summary = job.run()
    finally:
        sink.close()
    for name, data in job.artifacts.items():
        (out_dir / name).write_bytes(data)
    print(json.dumps({k: summary.get(k) for k in ("state", "state_reason", "spent_usd", "spent_on", "exit_code", "steps", "map")}, indent=1))
    if (summary.get("fetched") or {}).get("scope"):
        print(json.dumps({"scope": summary["fetched"]["scope"]}, indent=1))
    return 0 if summary["state"] == "succeeded" else 1
