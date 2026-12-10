"""codecop-runner commands: register, register-and-run, run, doctor, local, gateway, gc."""

from __future__ import annotations

import argparse
import logging
import socket
import sys
from pathlib import Path

from . import __version__, config as config_mod
from . import docker as dk
from .redact import install


def _cfg(args) -> config_mod.Config:
    return config_mod.load(Path(args.config).expanduser() if args.config else None)


def cmd_register(args) -> int:
    from .client import RunnerClient
    cfg = _cfg(args)
    cfg.server = args.server or cfg.server
    if not cfg.server:
        print("--server is required", file=sys.stderr)
        return 2
    token = args.token or sys.stdin.readline().strip()
    caps = ["docker", "engine:clickhouse", "engine:postgres"] + (["gvisor"] if cfg.sandbox_runtime == "runsc" else [])
    ans = RunnerClient(cfg.server).register(token, name=args.name or cfg.name or socket.gethostname(),
                                            max_jobs=cfg.max_jobs, capabilities=caps)
    cfg.credential, cfg.runner_id = ans["credential"], str(ans["runner_id"])
    cfg.name = args.name or cfg.name or socket.gethostname()
    cfg.install_id = ""
    cfg.ensure_install_id(Path(args.config).expanduser() if args.config else None)     # a new registration: a new install
    path = config_mod.save(cfg, Path(args.config).expanduser() if args.config else None)
    print(f"registered runner {cfg.runner_id} ({cfg.name}); configuration in {path} (mode 0600)")
    return 0


def cmd_run(args) -> int:
    from .worker import Worker
    cfg = _cfg(args)
    if not cfg.credential or not cfg.server:
        print("not registered: run `codecop-runner register --server URL --token codecop_rr_…` first", file=sys.stderr)
        return 2
    cfg.ensure_install_id(Path(args.config).expanduser() if args.config else None)
    return Worker(cfg, audit_exec=args.audit_exec).run(once=args.once)


def cmd_register_and_run(args) -> int:
    cfg = _cfg(args)
    if not cfg.credential:
        rc = cmd_register(args)
        if rc:
            return rc
    args.once = False
    args.audit_exec = False
    return cmd_run(args)


def cmd_doctor(args) -> int:
    from .doctor import run_doctor
    return run_doctor(_cfg(args))


def cmd_local(args) -> int:
    from .local import run_local
    if not args.repo and not args.prove:
        print("--repo or --prove is required", file=sys.stderr)
        return 2
    import shlex
    return run_local(_cfg(args), args.repo or "", pr=args.pr, ref=args.ref, free=args.free, budget=args.budget,
                     engine=args.engine, out=args.out, audit_exec=args.audit_exec,
                     git_credential_stdin=args.git_credential_stdin, prove_bundle=args.prove,
                     prove_command=shlex.split(args.command) if args.command else None, paths=args.path or [],
                     map_steps=args.map)


def cmd_gateway(args) -> int:
    from .gateway import main
    return main()


def cmd_gc(args) -> int:
    cfg = _cfg(args)
    cfg.ensure_install_id(Path(args.config).expanduser() if args.config else None)
    d = dk.Docker(cfg.docker_bin)
    runner = cfg.runner_key
    live = set()        # this command runs beside no worker of its own: a live worker's jobs are in its process
    removed = d.remove_labelled({dk.RUNNER_LABEL: runner}, keep_roles=("state", "testdata")) if args.yes else None
    if removed is None:
        for kind in ("container", "network", "volume"):
            for name in d.labelled(kind, {dk.LABEL: "1", dk.RUNNER_LABEL: runner}):
                role = d.labels_of(kind, name).get(dk.ROLE_LABEL, "")
                if role not in ("state", "testdata") and name not in live:
                    print(f"would remove {kind} {name} ({role})")
        print("(run with --yes to remove; stop the worker first)")
    else:
        print({k: len(v) for k, v in removed.items()})
    for name in d.labelled("volume", {dk.LABEL: "1", dk.ROLE_LABEL: "state"}):
        print(f"state volume {name}: repository {d.labels_of('volume', name).get(dk.REPO_LABEL, '?')}")
    from . import testdata as td
    store = td.Store(cfg.work_path, runner)
    if args.yes:
        for g in td.sweep(d, store, runner_budget_bytes=int(cfg.testdata_budget_gb * 2**30)):
            print(f"saved test data removed: {g.get('id') or '-'} ({g['why']})")
    for _, engine, rec in store.all():
        print(f"saved test data {rec.get('id')}: repository {rec.get('repo_id')}, {engine}, {rec.get('state')}, "
              f"{int(rec.get('size_bytes') or 0) / 1e6:,.0f} MB, last used {rec.get('last_used_at')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="codecop-runner", description="CodeCop's runner: claims scan jobs and runs them isolated.")
    p.add_argument("--version", action="version", version=f"codecop-runner {__version__}")
    p.add_argument("--config", default=None, help="runner.toml (default ~/.config/codecop-runner/runner.toml or CODECOP_RUNNER_CONFIG)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("register", help="exchange a registration token for a runner credential (written to runner.toml, 0600)")
    r.add_argument("--server")
    r.add_argument("--token", help="codecop_rr_…; read from stdin when omitted")
    r.add_argument("--name")
    r.set_defaults(fn=cmd_register)

    r = sub.add_parser("register-and-run", help="container entrypoint: register on first start, then run")
    r.add_argument("--server")
    r.add_argument("--token")
    r.add_argument("--name")
    r.set_defaults(fn=cmd_register_and_run)

    r = sub.add_parser("run", help="the worker")
    r.add_argument("--once", action="store_true", help="take one job and exit")
    r.add_argument("--audit-exec", action="store_true", help="trace every execve in the scan containers (the trap check)")
    r.set_defaults(fn=cmd_run)

    sub.add_parser("doctor", help="check this host").set_defaults(fn=cmd_doctor)

    r = sub.add_parser("local", help="run one job with no console")
    r.add_argument("--repo", help="an https clone URL or a local git directory")
    r.add_argument("--prove", metavar="BUNDLE", help="a prove job: this input.tar.gz of stage files instead of a repository")
    r.add_argument("--command", help="with --prove: the CodeCop command (default `codecop bench /work --out /out`)")
    r.add_argument("--path", action="append", help="scope: only this folder of the repository (repeatable)")
    r.add_argument("--map", default=None, help="a map job (`codecop arch`): '' free, or the paid steps (areas,lines,values)")
    r.add_argument("--pr", type=int, help="scan this pull request (GitHub URL) against the default branch")
    r.add_argument("--ref", help="branch or ref to scan (default: the remote's HEAD)")
    r.add_argument("--free", action="store_true", help="no agent: rules, the advisor and sandbox proof only")
    r.add_argument("--budget", type=float, default=None, help="agent budget in US dollars (estimate)")
    r.add_argument("--engine", default="auto")
    r.add_argument("--out", help="directory for the job log, events, artifacts and a copy of the out dir")
    r.add_argument("--audit-exec", action="store_true")
    r.add_argument("--git-credential-stdin", action="store_true",
                   help="read a clone token from stdin (held in memory, given only to the gateway)")
    r.set_defaults(fn=cmd_local)

    sub.add_parser("gateway", help="internal: the job gateway's entrypoint").set_defaults(fn=cmd_gateway)

    r = sub.add_parser("gc", help="remove what this runner left behind (never state volumes); list state volumes")
    r.add_argument("--yes", action="store_true")
    r.set_defaults(fn=cmd_gc)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(name)s %(message)s")
    install()
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
