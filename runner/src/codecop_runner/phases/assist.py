"""An `assist` job (a hosted query check): the last scan's tables kept warm on the runner that holds them, answering
check and plan asks with the existing `codecop assist serve`, unchanged, in the scan container shape.

No checkout, no git credential, no agent. The job's out volume is a copy of the repository's state volume (the last
default-branch scan's out dir; none on this runner: the job fails with `no_scan_here`), the saved test data is attached
as for a scan but never sealed, and the console's `[assist]` settings (job.assist.settings) are written as the file
CODECOP_CONFIG names. Then three things run at once:

  the CLI     codecop assist serve --out /out [--engine E]: it prints `serving <dir>` (/out or /out/<engine>)
  asks in     POST /jobs/{id}/asks/next (a long poll): each ask becomes <dir>/assist/inbox/<id>.json, written through the
              archive API into a container that is never started; a stop reason becomes <dir>/assist/stop
  records out every POLL_SECONDS <dir>/assist/asks/*.json and sandbox.json are read the same way (docker cp from the
              out volume's reader) and what changed is sent: PUT /jobs/{id}/asks/{ask_id} with sandbox.json, or
              PUT /jobs/{id}/sandbox alone. An ask the console cancelled gets a cancel file in the inbox.

The runner's sandbox-load slot is held from the start until sandbox.json says warm (or the CLI ends): the warm-up is a
load like a scan's; a warm sandbox that only answers asks does not keep other jobs' loads waiting.

A sizes job (job.assist.mode "sizes": no repository, no scan) runs `codecop assist serve --sizes --out /out` on an
empty out volume: no seed, no saved test data. Its asks (kind sizes) carry a request that is data only (a statement,
its tables' definitions and generation profile, the sizes); the CLI checks and caps it and measures each in a fresh
sandbox container on the job's internal sandbox network, then ends once idle.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import threading
import time

from .. import agentenv
from . import Phase, PhaseResult
from .fetch import SEED_SCRIPT
from .scan import scan_env, wait_for_slot

POLL_SECONDS = 0.5
SANDBOX_PUT_SECONDS = 2.0           # sandbox.json alone (warm-up progress) is sent at most this often, unless its state moved
STOP_GRACE_SECONDS = 120            # after the stop file: how long the CLI has to remove its sandbox before it is stopped
CONFIG = "/out/.assist-config.toml"
UID = 10001
ID = re.compile(r"^ask_[0-9a-f]{12}$")
DIR = re.compile(r"^/out(/[A-Za-z0-9_.-]+)?$")
SERVING = re.compile(r"serving (/out(?:/[A-Za-z0-9_.-]+)?) \(inbox")
KEY = re.compile(r"^[a-z_][a-z0-9_]{0,60}$")
SETTLED = ("warm", "stopped", "failed")
KINDS = ("check", "plan", "sizes")


def config_toml(settings: dict) -> str:
    """job.assist.settings as the CLI's [assist] table: plain keys with numbers, booleans or short strings only."""
    lines = ["[assist]"]
    for k, v in sorted((settings or {}).items()):
        if not KEY.match(str(k)):
            continue
        if isinstance(v, bool):
            lines.append(f"{k} = {'true' if v else 'false'}")
        elif isinstance(v, (int, float)):
            lines.append(f"{k} = {v!r}")
        elif isinstance(v, str) and len(v) <= 200:
            lines.append(f"{k} = {json.dumps(v)}")
    return "\n".join(lines) + "\n"


def tar_of(files: dict[str, bytes]) -> bytes:
    """A tar of files (relative paths), their folders first, owned by the scan user: what `docker cp -a -` unpacks."""
    buf = io.BytesIO()
    now = int(time.time())
    with tarfile.open(fileobj=buf, mode="w") as tar:
        dirs = sorted({"/".join(p.split("/")[:i]) for p in files for i in range(1, p.count("/") + 1)})
        for d in dirs:
            info = tarfile.TarInfo(d)
            info.type, info.mode, info.uid, info.gid, info.mtime = tarfile.DIRTYPE, 0o755, UID, UID, now
            tar.addfile(info)
        for p, data in files.items():
            info = tarfile.TarInfo(p)
            info.size, info.mode, info.uid, info.gid, info.mtime = len(data), 0o644, UID, UID, now
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Slot:
    """The sandbox-load slot, released once."""

    def __init__(self, sem):
        self.sem, self.held, self.lock = sem, sem is not None, threading.Lock()

    def release(self) -> None:
        with self.lock:
            if self.held:
                self.held = False
                self.sem.release()


class Serve:
    """One assist job's traffic between the console and the CLI's out dir."""

    def __init__(self, ctx, slot: Slot):
        self.ctx, self.slot = ctx, slot
        self.client = ctx.assist_client
        self.jid = ctx.job["id"]
        self.dir = ""                       # /out or /out/<engine>, once the CLI said it
        self.known = threading.Event()
        self.done = threading.Event()
        self.stop = ""                      # the console's stop reason
        self.stop_at = 0.0
        self.sent: dict[str, str] = {}      # ask id -> sha256 of the record last sent
        self.cancelled: set[str] = set()
        self.taken: list[str] = []
        self.sandbox: dict = {}
        self.sandbox_sent = ("", "", 0.0)   # (sha256, state, when)
        self.started = time.monotonic()
        self.warm_s: float | None = None
        self._in = ""
        self.forced = False

    # ---- the out volume ---------------------------------------------------------------------------------------
    def inbox_container(self) -> str:
        """A container mounting the out volume read-write, never started: files go in through the archive API."""
        if not self._in:
            ctx = self.ctx
            name = ctx.cname("assist-in")
            ctx.docker.run("rm", "-f", name, check=False)
            args = ["create", "--name", name, "--network", "none"]
            for k, v in {**ctx.labels, "codecop.role": "reader"}.items():
                args += ["--label", f"{k}={v}"]
            ctx.docker.run(*args, "-v", f"{ctx.volumes['out']}:/out", ctx.image, "true")
            ctx.containers.append(name)
            self._in = name
        return self._in

    def put_files(self, base: str, files: dict[str, bytes]) -> bool:
        proc = self.ctx.docker.run("cp", "-a", "-", f"{self.inbox_container()}:{base}", input=tar_of(files), text=False,
                                   check=False, timeout=120)
        return proc.returncode == 0

    def on_line(self, line: str) -> None:
        m = SERVING.search(line)
        if m and not self.known.is_set() and DIR.match(m.group(1)) and ".." not in m.group(1):
            self.dir = m.group(1)
            self.known.set()

    # ---- asks in ----------------------------------------------------------------------------------------------
    def write_stop(self, reason: str) -> None:
        if self.stop_at:
            return
        self.stop, self.stop_at = self.stop or reason, time.monotonic()
        self.ctx.sink.event("scan", "assist.stop", status="progress", message=f"stopping: {self.stop}")
        if self.dir:
            self.put_files(self.dir, {"assist/stop": (reason + "\n").encode()})

    def asks_loop(self) -> None:
        ctx = self.ctx
        while not self.known.is_set() and not self.done.is_set():
            self.known.wait(0.5)
        backoff = 1.0
        while not self.done.is_set() and not self.stop_at:
            if ctx.cancelled():
                self.write_stop(ctx.cancel_reason or "cancelled")
                return
            try:
                ans = self.client.asks_next(self.jid)
                backoff = 1.0
            except Exception as e:      # noqa: BLE001 - the console may be away for a while; the lease decides
                ctx.sink.line("scan", "runner", f"asks/next: {e}\n")
                self.done.wait(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            files = {}
            for a in ans.get("asks") or []:
                aid = str(a.get("id") or "")
                if not ID.match(aid) or a.get("kind") not in KINDS:
                    continue
                files[f"assist/inbox/{aid}.json"] = json.dumps({"id": aid, "kind": a["kind"],
                                                                "inputs": a.get("inputs") or {}}).encode()
                self.taken.append(aid)
            if files and not self.put_files(self.dir, files):
                ctx.sink.line("scan", "runner", f"could not write {len(files)} ask(s) into the inbox\n")
            if ans.get("stop"):
                self.write_stop(str(ans["stop"])[:40])
                return

    # ---- records out ------------------------------------------------------------------------------------------
    def sync(self) -> None:
        ctx = self.ctx
        if not self.dir:
            return
        reader = ctx.reader()
        raw = ctx.docker.read_file(reader, f"{self.dir}/assist/sandbox.json")
        try:
            sb = json.loads(raw) if raw else None
        except ValueError:
            sb = None
        if isinstance(sb, dict):
            self.sandbox = sb
            state = str(sb.get("state") or "")
            if state in SETTLED and self.slot.held:
                self.slot.release()
            if state == "warm" and self.warm_s is None:
                self.warm_s = round(time.monotonic() - self.started, 1)
                tables = sb.get("tables") or []
                saved = sb.get("saved_copy") or {}
                ctx.sink.event("scan", "assist.warm", status="progress",
                               message=f"warm in {self.warm_s:.0f}s: {len(tables)} of {sb.get('tables_total', len(tables))} tables, "
                                       f"{saved.get('tables_reused', 0)} from the saved copy",
                               data={"s": self.warm_s, "tables": len(tables), "tables_total": sb.get("tables_total"),
                                     "reused": saved.get("tables_reused", 0)})
        sent_sandbox = False
        for path, data in sorted(ctx.docker.copy_out(reader, f"{self.dir}/assist/asks").items()):
            aid = path.rsplit("/", 1)[-1][:-5] if path.endswith(".json") else ""
            if not ID.match(aid) or aid not in self.taken:
                continue
            h = hashlib.sha256(data).hexdigest()
            if self.sent.get(aid) == h:
                continue
            try:
                rec = json.loads(data)
            except ValueError:
                continue        # being written: next time
            try:
                got = self.client.put_ask(self.jid, aid, rec, self.sandbox or None)
            except Exception as e:      # noqa: BLE001 - sent again next time
                ctx.sink.line("scan", "runner", f"PUT ask {aid}: {e}\n")
                continue
            self.sent[aid] = h
            sent_sandbox = bool(self.sandbox)
            if got.get("state") == "cancelled" and rec.get("status") not in ("cancelled", "done", "failed") \
                    and aid not in self.cancelled:
                self.cancelled.add(aid)       # the console cancelled it: the CLI stops measuring it
                self.put_files(self.dir, {f"assist/inbox/{aid}.cancel.json": json.dumps({"id": aid, "cancel": True}).encode()})
        if self.sandbox:
            h = hashlib.sha256(json.dumps(self.sandbox, sort_keys=True).encode()).hexdigest()
            state = str(self.sandbox.get("state") or "")
            last_h, last_state, when = self.sandbox_sent
            if sent_sandbox:
                self.sandbox_sent = (h, state, time.monotonic())
            elif h != last_h and (state != last_state or time.monotonic() - when >= SANDBOX_PUT_SECONDS):
                try:
                    self.client.put_sandbox(self.jid, self.sandbox)
                    self.sandbox_sent = (h, state, time.monotonic())
                except Exception as e:      # noqa: BLE001
                    ctx.sink.line("scan", "runner", f"PUT sandbox: {e}\n")

    def sync_loop(self) -> None:
        while not self.done.is_set():
            try:
                self.sync()
            except Exception as e:      # noqa: BLE001 - the next pass tries again
                self.ctx.sink.line("scan", "runner", f"assist sync: {type(e).__name__}: {e}\n")
            if self.stop_at and not self.forced and time.monotonic() - self.stop_at > STOP_GRACE_SECONDS:
                self.forced = True      # the CLI did not stop by itself: SIGTERM (its keeper removes the sandbox), then kill
                self.ctx.sink.line("scan", "runner", f"the CLI did not stop within {STOP_GRACE_SECONDS}s of the stop file\n")
                self.ctx.docker.run("stop", "-t", "30", self.ctx.cname("assist"), check=False, timeout=120)
            self.done.wait(POLL_SECONDS)


class AssistPhase(Phase):
    name = "scan"       # the job page's phases: prepare, scan, publish, cleanup

    def applies(self, ctx) -> bool:
        return ctx.job.get("kind") == "assist" and (bool(ctx.job.get("repo")) or (ctx.job.get("assist") or {}).get("mode") == "sizes")

    def run(self, ctx) -> PhaseResult:
        spec = ctx.job.get("assist") or {}
        sizes = spec.get("mode") == "sizes"
        if not ctx.seed_from and not sizes:
            return PhaseResult(False, None, "this runner no longer holds the last scan's out dir", state_reason="no_scan_here")
        if getattr(ctx, "assist_client", None) is None:
            return PhaseResult(False, None, "a query check needs a console to take asks from", state_reason="scan_failed")
        engine = str(spec.get("engine") or "")
        if engine and not re.match(r"^[a-z0-9_]{1,30}$", engine):
            return PhaseResult(False, None, "the job's engine has unexpected characters", state_reason="scan_failed")
        out = [(ctx.volumes["out"], "/out", False)]
        if not sizes:
            code = ctx.run_container("seed", ["sh", "-c", SEED_SCRIPT], mounts=[(ctx.seed_from, "/state", True), *out],
                                     networks=[], user=ctx.SCAN_UID)
            if code != 0:
                return PhaseResult(False, code, "the last scan's out dir could not be copied", state_reason="scan_failed")
        env = {k: v for k, v in scan_env(ctx).items()
               if not k.startswith((*agentenv.PREFIXES, "CODECOP_SERVER", "CODECOP_TOKEN"))}
        env.update({"CODECOP_CONFIG": CONFIG, "CODECOP_ASSIST_LOCATION": "hosted"})
        slot_sem = getattr(ctx.opts, "sandbox_slots", None)
        slot = Slot(None)
        serve = Serve(ctx, slot)
        ctx.gateway.open("docker")
        try:
            if slot_sem is not None:
                if not wait_for_slot(ctx, slot_sem):
                    return PhaseResult(False, None, "cancelled while waiting", state_reason=ctx.cancel_reason or "cancelled")
                slot.sem, slot.held = slot_sem, True
            if not serve.put_files("/out", {CONFIG[len("/out/"):]: config_toml(spec.get("settings") or {}).encode()}):
                return PhaseResult(False, None, "the assist settings could not be written", state_reason="scan_failed")
            td = getattr(ctx, "testdata", None) if not sizes else None
            if td is not None:
                try:
                    env.update(td.before_scan())
                except Exception as e:      # noqa: BLE001 - the sandbox loads from empty as before
                    ctx.sink.event("scan", "testdata.fallback", status="failed", message=f"saved test data not used: {e}"[:300])
            threads = [threading.Thread(target=serve.asks_loop, name="assist-asks", daemon=True),
                       threading.Thread(target=serve.sync_loop, name="assist-sync", daemon=True)]
            for t in threads:
                t.start()
            argv = ["codecop", "assist", "serve", "--out", "/out"] + (["--sizes"] if sizes else ["--engine", engine] if engine else [])
            try:
                code = ctx.run_container("assist", argv, env=env, mounts=out, networks=[ctx.networks["ctl"], ctx.networks["sbx"]],
                                         user=ctx.SCAN_UID, tail_events=True, audit=ctx.audit_exec, on_line=serve.on_line)
                ctx.sink.line("scan", "runner", f"{time.strftime('%H:%M:%S')} codecop assist serve exited {code}\n")
            finally:
                serve.done.set()
                for t in threads:
                    t.join(5)       # a long poll still waiting is left: asks it takes now fail with the job's end, said
                try:
                    serve.sync()        # the last records the CLI wrote
                except Exception as e:      # noqa: BLE001
                    ctx.sink.line("scan", "runner", f"assist sync: {e}\n")
            # no td.after_scan: the CLI writes no test data record here (it never seals), so there is nothing to keep
        finally:
            slot.release()
            ctx.gateway.close("docker")
        ctx.step_exits = {"assist": code}
        sb = serve.sandbox
        said = (f"exit {code}, stop {serve.stop or sb.get('stopped_reason') or '-'}, {len(serve.taken)} ask(s) taken, "
                f"{len(sb.get('tables') or [])} of {sb.get('tables_total', '?')} tables warm"
                + (f" in {serve.warm_s:.0f}s" if serve.warm_s is not None else ""))
        if code == 2 and not sizes:
            return PhaseResult(False, code, "no scan in the copied out dir: " + said, state_reason="no_scan_here")
        if code != 0:
            if serve.forced:
                return PhaseResult(True, code, said + " (stopped after the grace period)")
            from ..job import exit_meaning
            meaning = exit_meaning(code, "assist" in (getattr(ctx, "oom_roles", None) or []))
            return PhaseResult(False, code, said + (f" ({meaning})" if meaning else "")
                               + (f": {sb.get('error')}"[:200] if sb.get("error") else ""), state_reason="scan_failed")
        return PhaseResult(True, code, said)
