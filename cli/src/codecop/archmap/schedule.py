"""Share a single architecture run's allowance across repositories and downstream work."""

from __future__ import annotations

from ..budget import Run


class Schedule:
    """Protect later work from a large first repository. Unused funds flow forward.

    Weights only apply to requested work. At each boundary redistribute what remains
    among the phases still to run. The existing budget gate enforces the holds,
    including for concurrent calls. No new ledger or independent spending cap.
    """

    def __init__(self, run: Run | None, steps, repos=0, *, checks=True, links=False, trace=False):
        self.run = run
        self.pending = {}
        if repos and ("values" in steps or "areas" in steps):
            self.pending["repo"] = 3 if "values" in steps else 1
        self.repos = repos
        if "areas" in steps:
            self.pending["areas"] = 1
        if "lines" in steps:
            self.pending["lines"] = 1
        if "values" in steps:
            self.pending["values"] = 1
        if "pages" in steps:
            if trace:
                self.pending["trace"] = 1
            self.pending["pages"] = 4
        if links:
            self.pending["links"] = 1
        self.checks = checks
        self.read = "values" in steps

    def skip_pages(self):
        """Backend-only maps can use the page share for their remaining steps."""
        self.pending.pop("pages", None)
        self.pending.pop("trace", None)

    def start(self, stage: str):
        run = self.run
        if run is None or run.budget is None:
            return
        # No other phase is in flight at a boundary.
        run.keep("arch_read", 0)
        run.keep("arch_line_check", 0)
        run.keep("arch_later", 0)
        if stage not in self.pending:
            return
        remaining = run.remaining()
        weight = self.pending[stage]
        share = remaining * weight / sum(self.pending.values())
        if stage == "repo":
            share /= self.repos
            self.pending[stage] -= weight / self.repos
            self.repos -= 1
        if stage != "repo" or not self.repos:
            del self.pending[stage]
        run.keep("arch_later", remaining - share)
        # Reserve a second read where there is enough for both calls. A small
        # allowance must still let one request start. Checks can use any surplus.
        floor = float(run.settings.get("min_call_usd") or 0)
        hold = min(share * 0.4, max(0, share - floor))
        if stage == "repo" and self.read:
            run.keep("arch_read", hold)
        if stage == "pages" and self.checks:
            run.keep("arch_line_check", hold)
