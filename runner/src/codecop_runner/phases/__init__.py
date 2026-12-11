"""The phases of a job. Each phase is a class with a name, `applies(ctx)` and `run(ctx) -> PhaseResult`.

The worker runs them in PHASE_ORDER: prepare and cleanup are the job's own (job.py); fetch, pull and scan run a
container each; publish collects artifacts. `phases/pull.py` (stored database connections) plugs in
here: when the module exists and defines `PullPhase`, it runs between fetch and scan. What it can use is JobContext
(job.py): `ctx.run_container(...)`, `ctx.networks["db"]`, `ctx.gateway.forward(...)`, `ctx.volumes["out"]`,
`ctx.sink`, `ctx.job`, `ctx.secrets`.

Not every job has a repository or an agent. A `prove` job (`codecop bench --sandbox hosted`) has neither: its input is
a bundle of stage files the CLI uploaded. `phases/prove.py` runs for such jobs (fetch and scan do not apply: they need
`job.repo` and kind scan/pr_scan): the bundle is unpacked into the out volume, the existing `codecop bench` runs in the
same isolated container shape with the sibling sandbox (gateway route: the Docker filter only), and the out dir goes
back as `output.tar.gz`. The CLI side uploads and downloads through the console.

An `assist` job (a query check, `phases/assist.py`) has a repository but no checkout: its out volume is a copy of the
repository's state volume, and `codecop assist serve` answers the asks the console hands out until it is told to stop.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass, field

log = logging.getLogger("codecop_runner.phases")


@dataclass
class PhaseResult:
    ok: bool
    exit_code: int | None = None
    message: str = ""
    state_reason: str = ""          # when not ok: clone_failed, scan_failed, db_refused, …
    retry: bool = False             # an infrastructure failure (network, a 5xx upstream): the server may retry it
    artifacts: dict[str, bytes] = field(default_factory=dict)


class Phase:
    name = ""

    def applies(self, ctx) -> bool:
        return True

    def run(self, ctx) -> PhaseResult:
        raise NotImplementedError


def load_phases() -> list[Phase]:
    from .fetch import FetchPhase
    from .scan import ScanPhase
    phases: list[Phase] = [FetchPhase()]
    phases += _optional("pull", "PullPhase")        # stored database connections
    phases.append(ScanPhase())
    phases += _optional("prove", "ProvePhase")      # proof jobs
    phases += _optional("build", "BuildPhase")      # builder jobs (support for an unread library)
    phases += _optional("archmap", "MapPhase")      # map jobs (the architecture map, `codecop arch`)
    phases += _optional("assist", "AssistPhase")    # query checks (a warm sandbox answering asks, `codecop assist serve`)
    return phases


def _optional(module: str, cls: str) -> list[Phase]:
    try:
        mod = importlib.import_module(f"{__name__}.{module}")
    except ModuleNotFoundError as e:
        if e.name != f"{__name__}.{module}":
            raise
        return []
    return [getattr(mod, cls)()] if hasattr(mod, cls) else []
