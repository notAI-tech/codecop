"""A `prove` job (the hosted sandbox for the CLI): the existing `codecop bench`, unchanged, on stage files a CLI uploaded.

No repository, no git credential, no agent key: the input bundle (`input.tar.gz`: rank.json, profile.json, … never
repository code) is unpacked into the job's out volume, the job document's `input.command` runs in the same isolated
scan container shape with the sibling sandbox (gateway route: the Docker filter only), and the out directory comes back
as `output.tar.gz`. The CLI side uploads and downloads through the console.
"""

from __future__ import annotations

import base64
import hashlib
import io
import tarfile

from .. import agentenv, formerly
from . import Phase, PhaseResult
from .scan import scan_env, wait_for_slot

UNPACK = "set -eu; base64 -d | tar -xzf - -C /out --no-same-owner --no-same-permissions; echo '@unpacked'"
ALLOWED = (("codecop", "bench"),)


def pack(files: dict[str, bytes], limit: int) -> bytes | None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            if buf.tell() > limit:
                return None
    out = buf.getvalue()
    return out if len(out) <= limit else None


class ProvePhase(Phase):
    name = "scan"       # the job page's phases: prepare, fetch, pull, scan, publish, cleanup

    def applies(self, ctx) -> bool:
        return ctx.job.get("kind") == "prove" and bool(ctx.job.get("input"))

    def run(self, ctx) -> PhaseResult:
        spec = ctx.job["input"]
        argv = formerly.command([str(a) for a in spec.get("command") or []])
        if tuple(argv[:2]) not in ALLOWED:
            return PhaseResult(False, None, "the input command is not one a prove job runs", state_reason="scan_failed")
        data = ctx.input_bundle() if callable(getattr(ctx, "input_bundle", None)) else None
        if not data:
            return PhaseResult(False, None, "no input bundle", state_reason="image_failed", retry=True)
        if spec.get("sha256") and hashlib.sha256(data).hexdigest() != spec["sha256"]:
            return PhaseResult(False, None, "input bundle checksum mismatch", state_reason="image_failed")
        out = [(ctx.volumes["out"], "/out", False)]
        code = ctx.run_container("prove-input", ["sh", "-c", UNPACK], mounts=out, networks=[], user=ctx.SCAN_UID,
                                 stdin=base64.b64encode(data).decode() + "\n")
        if code != 0:
            return PhaseResult(False, code, "the input bundle could not be unpacked", state_reason="scan_failed")
        env = {k: v for k, v in scan_env(ctx).items()
               if not k.startswith((*agentenv.PREFIXES, "CODECOP_SERVER", "CODECOP_TOKEN"))}
        ctx.gateway.open("docker")
        slot = getattr(ctx.opts, "sandbox_slots", None)
        try:
            if slot is not None and not wait_for_slot(ctx, slot):
                return PhaseResult(False, None, "cancelled while waiting", state_reason=ctx.cancel_reason or "cancelled")
            try:
                code = ctx.run_container("prove", argv, env=env, mounts=out, networks=[ctx.networks["ctl"], ctx.networks["sbx"]],
                                         user=ctx.SCAN_UID, tail_events=True, audit=ctx.audit_exec)
            finally:
                if slot is not None:
                    slot.release()
        finally:
            ctx.gateway.close("docker")
        ctx.step_exits = {"prove": code}
        files = ctx.docker.copy_out(ctx.reader(), "/out")
        bundle = pack(files, int(spec.get("max_output_bytes") or 64 * 2**20))
        artifacts = {}
        if bundle is None:
            msg = "the output is larger than max_output_bytes"
        else:
            artifacts["output.tar.gz"] = bundle
            msg = f"bench exit {code}, {len(files)} files out ({len(bundle)} bytes)"
        if code != 0:
            return PhaseResult(False, code, msg, state_reason="scan_failed", artifacts=artifacts)
        return PhaseResult(bundle is not None, code, msg, state_reason="" if bundle else "scan_failed", artifacts=artifacts)
