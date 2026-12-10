"""A `map` job: the architecture map of a repository (`codecop arch`), built in the same isolated scan container.

    codecop arch build /src/<name> --out /out/map --estimate                         free (the refresh after a scan)
    codecop arch build /src/<name> --out /out/map --agent --stored-only --steps S
                                                                                     free, keeping what earlier paid steps stored
    codecop arch build /src/<name> --out /out/map --agent --steps S --budget B       paid: the steps someone started
      (paid and stored-only: then a free build beside it, /out/est, for estimate.json: what the next start would ask)
    codecop arch view /out/map --out /out/view
    codecop arch digest /out/map --out /out/map/digest.json

The answers an earlier map of the repository stored (agent_verdicts.json) arrive as the job's input bundle and are
unpacked into /out/map first, so unchanged code is never paid for twice. Nothing of the repository runs: the map is
parsed. The map, its page (index.html and data/*.js) and the digest go back as one artifact, `archmap.tar.gz`; the
spend per step is read from the CLI's ledger (job.map in the summary).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re

from .. import agentenv
from . import Phase, PhaseResult
from .prove import pack
from .scan import scan_env

STEPS = ("areas", "lines", "values", "pages")
# the ledger's step names of each map step (cli archmap/estimate.py LEDGER_STEPS; the runner does not import the CLI)
LEDGER_STEPS = {"areas": ("arch_areas",), "lines": ("arch_entry_line",), "values": ("arch_reduce", "arch_read", "arch_summary"),
                "pages": ("arch_page_line", "arch_block_trace", "arch_line_check")}
UNPACK = "set -eu; mkdir -p /out/map; base64 -d | tar -xzf - -C /out/map --no-same-owner --no-same-permissions; echo '@unpacked'"
KEEP = ("archmap.json", "agent_verdicts.json", "agent_ledger.json", "estimate.json", "digest.json")
ARTIFACT = "archmap.tar.gz"
ESTIMATE = ('set -eu; mkdir -p /out/est; if [ -f /out/map/agent_verdicts.json ]; then cp /out/map/agent_verdicts.json /out/est/; fi; '
            'codecop arch build "$1" --out /out/est --estimate; cp /out/est/estimate.json /out/map/estimate.json')


def steps_of(job: dict) -> list[str]:
    raw = (job.get("map") or {}).get("steps") or []
    return [s for s in STEPS if s in raw] if isinstance(raw, list) else []


def mode_of(ctx) -> str:
    """paid: the steps someone started (agent); stored: earlier paid steps from their stored answers; free."""
    steps = steps_of(ctx.job)
    if steps and ctx.agent_mode == "agent":
        return "paid"
    if steps and (ctx.job.get("map") or {}).get("mode") == "stored":
        return "stored"
    return "free"


def commands(ctx) -> list[tuple[str, list[str]]]:
    src = f"/src/{ctx.job['repo']['name']}"
    build = ["codecop", "arch", "build", src, "--out", "/out/map"]
    mode, steps = mode_of(ctx), steps_of(ctx.job)
    if mode == "paid":
        build += ["--agent", "--steps", ",".join(steps)]
        budget = ctx.job.get("budget_usd")
        if isinstance(budget, (int, float)) and not isinstance(budget, bool):
            build += ["--budget", f"{float(budget):g}"]
    elif mode == "stored":
        build += ["--agent", "--stored-only", "--steps", ",".join(steps)]
    else:
        build += ["--estimate"]
    # a build that used the agent's answers (paid, stored) ends with what the next start would cost: a free build beside
    # it with the answers now stored, whose estimate.json (what is still unanswered) the console's preview reads
    # (`arch build --estimate` takes no --agent)
    again = ([("estimate", ["sh", "-c", ESTIMATE, "estimate", src])] if mode != "free" else [])
    return [("build", build), *again, ("view", ["codecop", "arch", "view", "/out/map", "--out", "/out/view"]),
            ("digest", ["codecop", "arch", "digest", "/out/map", "--out", "/out/map/digest.json"])]


def spent_by_step(ledger: bytes | None) -> dict[str, float]:
    try:
        data = json.loads(ledger or b"{}")
    except ValueError:
        return {}
    of = {s: k for k, ss in LEDGER_STEPS.items() for s in ss}
    out: dict[str, float] = {}
    for r in data.get("runs") or [] if isinstance(data, dict) else []:
        for c in r.get("calls") or []:
            if isinstance(c, dict):
                k = of.get(str(c.get("step") or ""), "other")
                out[k] = round(out.get(k, 0.0) + float(c.get("cost_usd") or 0), 6)
    return out


def output_files(files: dict[str, bytes]) -> dict[str, bytes]:
    """What goes back: the map, its stored answers, ledger, estimate and digest, and the page."""
    out = {f"map/{k}": files[f"map/{k}"] for k in KEEP if f"map/{k}" in files}
    for rel, data in files.items():
        if rel.startswith("view/") and re.fullmatch(r"view/(?:index\.html|view\.(?:js|css)|data/[A-Za-z0-9_.-]+\.js)", rel):
            out[rel] = data
    return out


class MapPhase(Phase):
    name = "scan"       # the job page's phase rail: prepare, fetch, scan, publish, cleanup

    def applies(self, ctx) -> bool:
        return ctx.job.get("kind") == "map" and bool(ctx.job.get("repo"))

    def run(self, ctx) -> PhaseResult:
        mounts = [(ctx.volumes["src"], "/src", True), (ctx.volumes["out"], "/out", False)]
        spec = ctx.job.get("input") or {}
        carried = False
        if spec and callable(getattr(ctx, "input_bundle", None)):
            data = ctx.input_bundle()
            if data and (not spec.get("sha256") or hashlib.sha256(data).hexdigest() == spec["sha256"]):
                code = ctx.run_container("map-input", ["sh", "-c", UNPACK], mounts=mounts[1:], networks=[], user=ctx.SCAN_UID,
                                         stdin=base64.b64encode(data).decode() + "\n")
                carried = code == 0
            if not carried:
                ctx.sink.event("scan", "map.carry_failed", status="progress",
                               message="the stored answers of the last map were not used: every answer is asked again")
        mode = mode_of(ctx)
        env = {k: v for k, v in scan_env(ctx).items() if not k.startswith(("CODECOP_SERVER", "CODECOP_TOKEN"))}
        if mode != "paid":
            env = {k: v for k, v in env.items() if not k.startswith(agentenv.PREFIXES)}
        env["CODECOP_BUMP_USD"] = "0"       # a map's budget is hard: no bump
        route = agentenv.provider(ctx.job) if mode == "paid" else ""
        if route:
            ctx.gateway.open(route)
        exits: dict[str, int] = {}
        try:
            for step, argv in commands(ctx):
                if ctx.cancelled():
                    return PhaseResult(False, None, "cancelled", state_reason=ctx.cancel_reason or "cancelled")
                code = ctx.run_container(f"map-{step}", argv, env=env, mounts=mounts,
                                         networks=[ctx.networks["ctl"]] if route else [], user=ctx.SCAN_UID,
                                         tail_events=(step == "build"))
                exits[step] = code
                ctx.sink.event("scan", f"step.{'finished' if code == 0 else 'failed'}", status="finished" if code == 0 else "failed",
                               message=f"map {step} exit {code}", data={"step": step, "exit_code": code})
                if code != 0 and step == "estimate":
                    continue        # the paid map stands; only the next start's estimate is missing
                if code != 0:
                    reason = "timeout" if ctx.timed_out else ("cancelled" if ctx.cancelled() else "scan_failed")
                    return PhaseResult(False, code, f"map {step} exited {code}", state_reason=reason)
        finally:
            if route:
                ctx.gateway.close(route)
        ctx.step_exits = exits
        files = ctx.docker.copy_out(ctx.reader(), "/out")
        keep = output_files(files)
        limit = int((ctx.job.get("map") or {}).get("max_bytes") or 64 * 2**20)
        bundle = pack(keep, limit)
        ctx.map_report = {"mode": mode, "steps": steps_of(ctx.job), "carried": carried,
                          "spent_by_step": spent_by_step(files.get("map/agent_ledger.json")),
                          "files": len(keep), "bytes": len(bundle) if bundle else None}
        if bundle is None:
            return PhaseResult(False, 0, f"the map is larger than {limit:,} bytes (hosted.max_artifact_bytes)", state_reason="scan_failed")
        return PhaseResult(True, 0, f"map built ({mode}), {len(keep)} files, {len(bundle):,} bytes", artifacts={ARTIFACT: bundle})
