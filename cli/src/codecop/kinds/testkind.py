"""The test kind: proves the kinds plumbing end to end, used only by tests. Hidden: it runs only when named
(`codecop scan --only testkind`), never by default, and the console has no words for it (a kind it does not know is shown
by its name, which is what a new kind looks like before it has custom panels).

It finds comment lines `codecop-test-kind: <name> before=<n> after=<n> [ask] [differs] [race]` in source files. `before` and
`after` stand for a measured time; `ask`: rules cannot judge it, the agent is asked (one call, through the run budget, its
answer kept per item); `differs`: the fix changes the output; `race`: the harm is a wrong result (a count of lost updates).
"""

from __future__ import annotations

import re

from . import Kind, finding, measure, outcome, proof, register, sameness

MARK = re.compile(r"codecop-test-kind:\s*([A-Za-z0-9_]+)\s+before=(\d+)\s+after=(\d+)((?:\s+[a-z]+)*)")
PROMPT_VERSION = "testkind-1"
SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "after": {"type": "number"}}, "required": ["id", "after"]}}}, "required": ["answers"]}


@register
class TestKind(Kind):
    name = "testkind"
    label = "Test kind"
    one = "test item"
    prefix = "TK"
    hidden = True
    default_on = False
    reasons = {"testkind.too_small": ("nothing_to_gain", "too small to matter (test)")}
    measures = {"time_ms": ("time", "ms"), "lost_updates": ("updates lost", "count")}
    items_per_call = 5

    def discover(self, ctx):
        out = []
        for lang, files in (ctx.by_lang or {}).items():
            for rel in files:
                try:
                    text = (ctx.root / rel).read_text(errors="replace")
                except OSError:
                    continue
                if "codecop-test-kind:" not in text:
                    continue
                for n, line in enumerate(text.splitlines(), 1):
                    m = MARK.search(line)
                    if m:
                        flags = set(m.group(4).split())
                        out.append({"file": rel, "line": n, "language": lang, "symbol": m.group(1), "text": m.group(0),
                                    "before": int(m.group(2)), "after": int(m.group(3)), "flags": sorted(flags)})
        return out

    def rules(self, ctx, sites):
        return [{"id": s["id"], "name": s["symbol"], "before": s["before"], "after": s["after"], "flags": s.get("flags") or [],
                 "ask": "ask" in (s.get("flags") or []), "text": s.get("text") or ""} for s in sites if not s.get("is_test")]

    def _key(self, ctx, c):
        return ctx.answer_key(c["text"], runtime="test", prompt_version=PROMPT_VERSION)

    def questions(self, ctx, cands):
        return [ctx.item(c["id"], label=c["name"], file=c.get("file", ""), line=c.get("line", 0), why="rules cannot judge it")
                for c in cands if c["ask"] and ctx.answer(self._key(ctx, c)) is None]

    def ask(self, ctx, cands, runner):
        todo = [c for c in cands if c["ask"] and ctx.answer(self._key(ctx, c)) is None]
        if not todo:
            return
        prompt = "For each id, give the time after the fix.\n" + "\n".join(f"{c['id']}: {c['name']} before={c['before']}" for c in todo)
        result = runner.run(prompt, SCHEMA, ctx.root)
        answers = (getattr(result, "output", None) or {}).get("answers") or []
        by = {a.get("id"): a for a in answers if isinstance(a, dict)}
        for c in todo:
            if c["id"] in by:
                ctx.remember(self._key(ctx, c), {"after": float(by[c["id"]]["after"])})

    def verify(self, ctx, cands):
        out = []
        for c in cands:
            site = {"file": c.get("file"), "line": c.get("line"), "symbol": c["name"]}
            after = c["after"]
            if c["ask"]:
                got = ctx.answer(self._key(ctx, c))
                if got is None:
                    out.append(finding(self.name, id=c["id"], title=f"{c['name']}: waits on the agent", site=site,
                                       outcome=outcome(self.name, "not_judged", "not_asked", source="claimed")))
                    continue
                after = got["after"]
            race = "race" in c["flags"]
            ms = [measure("time_ms", "ms", c["before"], after, spread_before=(c["before"] * 0.97, c["before"] * 1.03),
                          spread_after=(after * 0.97, after * 1.03), runs=3)]
            if race:
                ms.append(measure("lost_updates", "count", 40, 0, of=1600))
            same = sameness("same_output", "differs" not in c["flags"], compared=100, differed=7 if "differs" in c["flags"] else 0,
                            basis="100 generated inputs")
            p = proof(source="sandbox", measures=ms, same=same, runtime={"engine": "python", "version": "3"},
                      scale={"name": "input size", "unit": "KB", "points": [1, 2, 4], "at": 4},
                      schedule={"sessions": 2, "operations": 800} if race else None)
            if c["before"] < 5:
                o = outcome(self.name, "nothing_to_gain", "testkind.too_small", evidence={"before": c["before"]})
            elif "differs" in c["flags"]:
                o = outcome(self.name, "blocked", "fix_results_differ")
            elif after <= c["before"] * 0.8:
                o = outcome(self.name, "fixed", "verified")
            else:
                o = outcome(self.name, "blocked", "no_gain_measured")
            out.append(finding(self.name, id=c["id"], title=f"{c['name']}: slow marker", site=site, outcome=o, proof=p,
                               harm="both" if race else "speed", fix={"before": f"slow {c['name']}()", "after": f"fast {c['name']}()"}))
        return out
