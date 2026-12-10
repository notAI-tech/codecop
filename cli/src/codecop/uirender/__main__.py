"""`python -m codecop.uirender`: the render sandbox's steps on their own (stage, render, profile), for a person or a test.

    python -m codecop.uirender render  ROOT OUT --profile P.json [--widths 1054,1440] [--themes light,dark] [--elements E.json] [--probes P.json]
    python -m codecop.uirender profile ROOT OUT [--budget 2] [--agent claude] [--widths ...]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m codecop.uirender")
    ap.add_argument("step", choices=("render", "profile"))
    ap.add_argument("root", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--profile", type=Path, help="a render profile (render); default: OUT/frontend/render_profile.json")
    ap.add_argument("--widths", default="")
    ap.add_argument("--themes", default="")
    ap.add_argument("--elements", type=Path)
    ap.add_argument("--probes", type=Path)
    ap.add_argument("--budget", type=float, default=None, help="profile: the step's budget in USD (profile_budget_usd)")
    ap.add_argument("--agent", default="claude")
    ap.add_argument("--set", action="append", default=[], help="a render setting, key=value (JSON value)")
    a = ap.parse_args(argv)
    widths = [int(w) for w in a.widths.split(",") if w.strip()] or None
    themes = [t for t in a.themes.split(",") if t.strip()] or None
    st = {}
    for kv in a.set:
        k, _, v = kv.partition("=")
        try:
            st[k] = json.loads(v)
        except ValueError:
            st[k] = v
    if a.budget is not None:
        st["profile_budget_usd"] = a.budget
    if a.step == "render":
        from . import profile as P
        from .run import render
        prof = json.loads(a.profile.read_text()) if a.profile else P.load(a.out)
        if not prof:
            print("no render profile", file=sys.stderr)
            return 2
        res = render(a.root, a.out, prof, widths=widths, themes=themes, settings=st,
                     elements=json.loads(a.elements.read_text()) if a.elements else None,
                     probes=json.loads(a.probes.read_text()) if a.probes else None)
        print(json.dumps({k: res[k] for k in ("ok", "reason", "seconds", "setup")} | {"targets": [
            {k: t.get(k) for k in ("target", "state", "reason", "counts", "problems_by_check", "seconds")} for t in res["targets"]]}, indent=1))
        return 0
    from .. import cli
    from . import profile as P
    with cli._paid_step(a.root, a.out, None, st.get("profile_budget_usd")):
        runner = cli._runner(a.agent, P.STEP)
        res = P.build(a.root, a.out, runner, widths=widths, themes=themes, settings=st)
    print(json.dumps({k: res[k] for k in ("tries", "spent_usd", "rendered", "failed")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
