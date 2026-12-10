"""The setup kind: something built, or a config file parsed, on every call where one build per process would serve
(docs/kinds.md "the setup kind"). Slice 1: schemas, templates and validators (S1) and config files (S2) at proof level a
(replay): CodeCop's child builds a stand-in of the same shape (a template of the same length and tag counts, a schema of
the same property count and depth, a type made of builtins, a generated file of the same size and format) `calls` times
building each time against once (a file: parsed once, one `os.stat` per call to see a change). Nothing of the repository
runs, and nothing it holds is an input.

Verdicts: fixed when the time per call drops beyond the spread by `min_gain` and by `min_saved_ms`, same outputs;
`setup.already_shared` when building each time is as cheap as once (the library caches: measured);
`already_cheap_measured` under `min_saved_ms`; `setup.varies_per_call` when the build's argument is a parameter (a keyed
cache is another fix); `exec_level` when its argument is the repository's own class or value (a lifted snippet, later).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .. import Kind, finding, handoff_text, measure as kmeasure, outcome, proof, register, sameness
from ... import expected
from ..calls import rules as crules
from ..calls.harness import Unavailable
from ..execproof import ran_of
from ..loop import about_chain, measure as M, service_origins
from . import extract

PROMPT_VERSION = "setup-1"
ANSWER_SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"},
    "answer": {"type": ["boolean", "null"], "description": "true if the function runs many times while the process lives (per "
               "request, per message, per item); false if it runs once (start-up, a one-off command); null if you cannot tell"},
    "evidence": {"type": ["string", "null"]}, "why": {"type": ["string", "null"]}}, "required": ["id", "answer"]}}},
    "required": ["answers"]}
WORDS = {"pydantic.TypeAdapter": "a pydantic TypeAdapter", "jinja2.Template": "a Jinja2 template", "jinja2.Environment.from_string":
         "a Jinja2 template", "jinja2.Environment": "a Jinja2 environment (its template cache)", "jsonschema.validator": "a JSON-schema validator",
         "jsonschema.validate": "a JSON-schema validator (jsonschema.validate checks the schema too)", "string.Template": "a string.Template",
         "settings": "a settings object (reads the environment)"}


def _words(what: str) -> str:
    from ..standin_builds import MODEL_LOADERS
    if what in MODEL_LOADERS:
        return MODEL_LOADERS[what]
    if what.startswith("file."):
        return f"a {what.split('.', 1)[1].upper()} config file parsed"
    from .node_measure import words as node_words
    return WORDS.get(what) or node_words(what) or what


@register
class Setup(Kind):
    name = "setup"
    label = "Repeated set-up"
    one = "repeated set-up"
    prefix = "SU"
    items_per_call = 6
    cost_per_item_usd = (0.03, 0.08)
    reasons = {
        "setup.already_shared": ("nothing_to_gain", "building it each time is as cheap as once (the library caches: measured)"),
        "setup.runs_once": ("nothing_to_gain", "runs once per process (cited)"),
        "setup.varies_per_call": ("not_judged", "its argument changes per call: a keyed cache is another fix (not measured)"),
        "setup.runtime_not_available": ("not_judged", "the library is not available to the harness"),
        "setup.model_not_replayed_flag_only": ("not_judged", "a model loaded per call: no stand-in CodeCop runs for this loader "
                                                             "(a torch-sized library or a downloaded model); flagged, not measured"),
    }
    measures = {"time_per_call": ("time per call", "ms"), "allocated_bytes_per_call": ("peak allocation of one call", "bytes")}

    def __init__(self):
        self._lock = threading.Lock()
        self._memo: dict = {}

    def discover(self, ctx):
        st = M.settings_of(ctx.settings, M.SETUP_SETTINGS)
        out = extract.sites(ctx.root, ctx.by_lang, log=ctx.say)
        ts = list((ctx.by_lang or {}).get("typescript") or []) + list((ctx.by_lang or {}).get("javascript") or [])
        if ts:
            try:
                from . import node_extract
                out += node_extract.ts_sites(Path(ctx.root), ts)
            except Exception as e:      # noqa: BLE001 -- one language must not lose the others
                ctx.say(f"setup: node extraction stopped ({type(e).__name__}: {e})")
        return out[: int(st["max_sites"])]

    def rules(self, ctx, sites):
        st = M.settings_of(ctx.settings, M.SETUP_SETTINGS)
        cands, aside = [], {}
        for s in sites:
            from ..standin_builds import MODEL_LOADERS
            factory_ok = str(s.get("aside") or "").startswith("a factory") and s.get("what") not in MODEL_LOADERS
            s2 = {**s, "scenario": "client_per_call", "aside": "" if factory_ok else s.get("aside")}
            why = crules.set_aside(s2)
            if why:
                aside[why] = aside.get(why, 0) + 1
                continue
            g = crules.gate({**s2, "origins": service_origins(s)}, int(st["max_loop_hops"]))
            cands.append({**{k: s.get(k) for k in ("id", "file", "line", "symbol", "function", "call", "what", "lib", "shape", "state", "code",
                                                   "loop", "origins", "role", "expr", "source_expr")},
                          "scenario": "setup_per_call", "runtime": s.get("runtime") or "python", "gate": g, "ask": not g.get("known")})
        try:
            p = Path(ctx.out_dir) / "kinds" / "setup-rules.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"sites": len(sites), "candidates": len(cands), "set_aside": aside}, indent=1))
        except OSError:
            pass
        return cands

    def _measurer(self, ctx):
        k = ("m", str(ctx.out_dir))
        with self._lock:
            if k not in self._memo:
                self._memo[k] = M.SetupMeasurer(ctx.settings, Path(ctx.root), Path(ctx.out_dir))
            return self._memo[k]

    def _node_measurer(self, ctx):
        k = ("nm", str(ctx.out_dir))
        with self._lock:
            if k not in self._memo:
                from .node_measure import NodeSetupMeasurer
                self._memo[k] = NodeSetupMeasurer(ctx.settings, Path(ctx.root), Path(ctx.out_dir))
            return self._memo[k]

    def _resolver(self, ctx):
        k = ("r", str(ctx.out_dir))
        with self._lock:
            if k not in self._memo:
                try:
                    from ...heat import config_of
                    cfg = config_of(ctx.root)
                except Exception:       # noqa: BLE001
                    cfg = {}
                self._memo[k] = expected.Resolver(ctx.root, ctx.out_dir, cfg)
            return self._memo[k]

    def judge(self, ctx, c) -> dict:
        mk = ("j", str(ctx.out_dir), c["id"])
        with self._lock:
            if mk in self._memo:
                return self._memo[mk]
        st = M.settings_of(ctx.settings, M.SETUP_SETTINGS)
        shape, size = dict(c.get("shape") or {}), None
        if c.get("state") == "snippet" and c.get("runtime") != "node":     # Node has no lifting: its snippet state is not judged
            j = self._judge_snippet(ctx, c, st)
        elif c.get("state") == "standin":
            j = self._judge_standin(ctx, c, st)
        elif c.get("state") != "replay":
            j = {"error": c.get("state")}
        else:
            if c["what"].startswith("file."):
                if shape.get("found"):
                    size = {"key": "file_bytes", "typical": shape["bytes"], "max": shape["bytes"], "source": "code",
                            "ref": shape.get("repo_path") or shape.get("path"), "about": f"file:{shape.get('repo_path')}"}
                else:
                    size = self._resolver(ctx).resolve("file_bytes", [f"file:{shape['path']}"] if _safe_path(shape.get("path")) else [""], [])
                shape = {"bytes": int(size["typical"])}
            try:
                ms = self._node_measurer(ctx) if c.get("runtime") == "node" else self._measurer(ctx)
                m = ms.build(c["what"], shape, c.get("lib") or "")
                j = {"m": m, "v": M.setup_verdict(m, st), "size": size}
            except Unavailable as e:
                j = {"error": "runtime", "why": str(e)[:200]}
            except Exception as e:      # noqa: BLE001
                ctx.say(f"setup {c.get('file')}:{c.get('line')}: could not be measured ({type(e).__name__}: {str(e)[:120]})")
                j = {"error": "harness", "why": f"{type(e).__name__}: {str(e)[:160]}"}
        with self._lock:
            self._memo[mk] = j
        return j

    def _judge_snippet(self, ctx, c, st) -> dict:
        """Level b: the constructor as written, around the repository's own class or constant (lift.py), built on every call
        against once in the exec container (exec.py, the setup_build template), each followed by one use on a generated input."""
        from ... import exec as X
        from ...lift import lift
        ex = X.Exec.of(Path(ctx.root), Path(ctx.out_dir))
        if not X.allows(ex.level, "snippet"):
            return {"error": "exec", "r": {"reason": "exec_level", "code": "level"}}
        if not c.get("expr") or c["what"] == "jinja2.Environment":
            # an environment with a loader: its cost is the templates it reads per call (files), not liftable here
            return {"error": "exec", "r": {"reason": "exec_could_not_run", "code": "cannot_lift", "why": "loader"}}
        extra = f"def _codecop_source():\n    return {c['source_expr']}\n" if c.get("source_expr") else ""
        lf = lift(Path(ctx.root), c["file"], [], expr=c["expr"], extra="", max_lines=int(ex.st["lift_max_lines"]),
                  max_depth=int(ex.st["lift_max_depth"]))
        if extra and not lf.get("cannot"):
            lf2 = lift(Path(ctx.root), c["file"], [], expr=c["source_expr"], max_lines=int(ex.st["lift_max_lines"]),
                       max_depth=int(ex.st["lift_max_depth"]))
            lf = lf if lf2.get("cannot") else {**lf, "code": lf["code"] + "\n\n" + extra}
        if lf.get("cannot"):
            return {"error": "exec", "r": {"reason": "exec_could_not_run", "code": "cannot_lift", "why": lf["cannot"]}}
        r = ex.run(op="setup_build", plan={"what": c["what"], "calls": int(st["calls"]), "runs": int(st["runs"]), "seed": 1},
                   snippet=lf["code"], imports=lf["imports"], purpose="exec-setup", ref=f"{c.get('file')}:{c.get('line')}", finding=c["id"])
        if not r["ok"]:
            return {"error": "exec", "r": r}
        from ..calls.measure import med, spread
        data = (r["result"].get("data") or {})
        sides = data.get("sides") or {}
        same = r["result"].get("same") or {}
        m = {"what": c["what"], "runtime": "CPython (exec container)", "calls": data.get("calls"), "runs": data.get("runs"),
             "same": bool(same.get("held")), "same_mode": same.get("mode") or "exact", "max_diff": same.get("max_diff"),
             "compared": same.get("compared")}
        for side in ("per_call", "once"):
            v = sides.get(side) or {}
            m[side] = {"ms": med(v.get("ms") or []), "spread": spread(v.get("ms") or []), "peak_bytes": v.get("peak_bytes")}
        return {"m": m, "v": M.setup_verdict(m, st), "size": None, "ran": r, "spans": lf["spans"]}

    def _judge_standin(self, ctx, c, st) -> dict:
        """A model, tokenizer or encoding loader: CodeCop's tiny stand-in of the same class (kinds/standin_builds.py) built on every
        call against once in the exec container, with the real library at the repository's pin; a lower bound of the real load."""
        from ... import exec as X
        from ..calls.measure import med, spread
        from ..standin_builds import snippet
        got = snippet(c["what"], c.get("shape") or {})
        if got is None:
            return {"error": "model_flag"}
        code, imports = got
        ex = X.Exec.of(Path(ctx.root), Path(ctx.out_dir))
        calls = max(1, min(int(st["calls"]), int(st["model_calls"])))
        r = ex.run(op="setup_build", plan={"what": "standin", "calls": calls, "runs": int(st["runs"]), "seed": 1}, snippet=code,
                   imports=imports, proof_level="replay", purpose="exec-standin", ref=f"{c.get('file')}:{c.get('line')}", finding=c["id"])
        if not r["ok"]:
            return {"error": "exec", "r": r}
        data = r["result"].get("data") or {}
        sides = data.get("sides") or {}
        same = r["result"].get("same") or {}
        libs = (r.get("ran") or {}).get("libs") or {}
        m = {"what": c["what"], "runtime": "exec container: " + ", ".join(f"{k} {v}" for k, v in sorted(libs.items())), "calls": data.get("calls"),
             "runs": data.get("runs"), "same": bool(same.get("held")), "same_mode": same.get("mode") or "exact", "max_diff": same.get("max_diff"),
             "compared": same.get("compared"), "stand_in": True}
        for side in ("per_call", "once"):
            v = sides.get(side) or {}
            m[side] = {"ms": med(v.get("ms") or []), "spread": spread(v.get("ms") or []), "peak_bytes": v.get("peak_bytes")}
        return {"m": m, "v": M.setup_verdict(m, st), "size": None, "ran": r}

    def _key(self, ctx, c):
        return ctx.answer_key(f"setup|{c.get('file')}|{c.get('symbol')}|{c.get('code')}", runtime=c.get("runtime") or "python", prompt_version=PROMPT_VERSION)

    def _wants_agent(self, ctx, c) -> bool:
        if not c.get("ask") or ctx.answer(self._key(ctx, c)) is not None:
            return False
        return (self.judge(ctx, c).get("v")) == "gain"

    def questions(self, ctx, cands):
        return [ctx.item(c["id"], label=f"{c['what']} in {c.get('function') or '?'}", file=c.get("file", ""), line=c.get("line") or 0,
                         score=1.0, why="measured saving; " + (c.get("gate") or {}).get("basis", "")) for c in cands if self._wants_agent(ctx, c)]

    def ask(self, ctx, cands, runner):
        todo = [c for c in cands if self._wants_agent(ctx, c)]
        for i in range(0, len(todo), max(1, int(self.items_per_call))):
            part = todo[i:i + max(1, int(self.items_per_call))]
            text = ["You check facts the code shows (read the files; do not run anything). Answer `answer` true, false or null and "
                    "`evidence` as `path:line`. Never open `.env` files.", ""]
            text += [f"- id {c['id']}: {c.get('file')}:{c.get('line')} in `{c.get('function')}` builds {_words(c['what'])} on every call. "
                     f"Does this function run many times while the process lives (per request, per message, per item)?" for c in part]
            result = runner.run("\n".join(text), ANSWER_SCHEMA, ctx.root)
            by = {str(a.get("id")): a for a in (getattr(result, "output", None) or {}).get("answers") or [] if isinstance(a, dict)}
            for c in part:
                a = by.get(c["id"])
                if a is not None:
                    ctx.remember(self._key(ctx, c), {"answer": a.get("answer"), "evidence": a.get("evidence"), "why": (a.get("why") or "")[:300]})

    def verify(self, ctx, cands):
        try:
            return [self._finding(ctx, c) for c in cands]
        finally:
            self._resolver(ctx).save(self.name)
            with self._lock:
                for k in [k for k in self._memo if k[1] == str(ctx.out_dir)]:
                    self._memo.pop(k, None)

    def _finding(self, ctx, c) -> dict:
        j = self.judge(ctx, c)
        st = M.settings_of(ctx.settings, M.SETUP_SETTINGS)
        site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
        info = {"call": c["what"], "what": c["what"], "function": c.get("function"), "gate": c.get("gate") or {}, "shape": c.get("shape") or {},
                "in_loop": c.get("loop") == "each"}
        title = f"{_words(c['what'])} built on every call of {c.get('function') or 'a function'}"
        if c["what"].startswith("file."):
            title = f"{_words(c['what'])} on every call of {c.get('function') or 'a function'}"
        err = j.get("error")
        if err == "exec":
            from ..execproof import failed
            return finding(self.name, id=c["id"], title=title, site=site, outcome=failed(self.name, j["r"]), severity="low", confidence="low",
                           extra={"setup": info})
        if err == "model_flag":
            o = outcome(self.name, "not_judged", "setup.model_not_replayed_flag_only", source="claimed", evidence={"loader": c["what"]},
                        next_step="move the load to start-up, or measure it by hand (codecop learn expect --load-ms)")
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low",
                           summary=f"{_words(c['what'])} loaded inside {c.get('function')}: "
                                   f"{(info.get('gate') or {}).get('basis', '')}; not replayed here."[:300], extra={"setup": info})
        if err == "snippet":
            o = outcome(self.name, "not_judged", "exec_level", source="claimed", evidence={"code": "cannot_replay_argument"},
                        next_step="a lifted snippet (its argument is the repository's own class or value)")
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low", extra={"setup": info})
        if err == "varies":
            o = outcome(self.name, "not_judged", "setup.varies_per_call", source="claimed", next_step="a cache keyed by the argument")
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low", extra={"setup": info})
        if err == "runtime":
            o = outcome(self.name, "not_judged", "setup.runtime_not_available", source="claimed", evidence={"library": c.get("lib")})
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low",
                           summary=f"could not be judged: {j.get('why')}"[:300], extra={"setup": info})
        if err:
            o = outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": (j.get("why") or "")[:80]})
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low", extra={"setup": info})
        m, v, size = j["m"], j["v"], j.get("size")
        if size:
            self._resolver(ctx).depends(size, c["id"])
        b, a = m.get("per_call") or {}, m.get("once") or {}
        saved = round((b.get("ms") or 0) - (a.get("ms") or 0), 4)
        info.update(calls=m.get("calls"), per_call={"before": b.get("ms"), "after": a.get("ms"), "saved_ms": saved})
        sb = None
        if size:
            sb = {"key": "file_bytes", "typical": size["typical"], "max": size["max"], "judged_at": size["typical"], "source": size["source"],
                  "ref": size.get("ref") or "", "question": size.get("question") or "", "about": size.get("about") or ""}
        pr = proof(source="sandbox",
                   measures=[kmeasure("time_per_call", "ms", b.get("ms"), a.get("ms"), spread_before=b.get("spread"), spread_after=a.get("spread"),
                                      runs=m.get("runs")),
                             kmeasure("allocated_bytes_per_call", "bytes", b.get("peak_bytes"), a.get("peak_bytes"), verdict=False)],
                   same=sameness("same_output", bool(m.get("same")), compared=m.get("compared") or m.get("calls"), mode=m.get("same_mode") or "exact",
                                 max_diff=m.get("max_diff") if m.get("same_mode") == "tolerance" else None,
                                 basis=f"{m.get('compared') or m.get('calls')} calls' outputs compared, built each call and built once"),
                   runtime={"engine": m.get("runtime") or "CPython", "version": ""},
                   scale={"name": "calls", "unit": "calls", "points": [m.get("calls")], "at": m.get("calls")},
                   inputs={"family": _stand_in(c), "typical": (f"{size['typical']:,} bytes" if size else "")},
                   level="snippet" if j.get("ran") and not m.get("stand_in") else "replay", sized_by=sb,
                   ran=ran_of(j["ran"], j.get("spans")) if j.get("ran") else None)
        o = self._outcome(ctx, c, v, saved, st, info)
        state = o["state"]
        assumed = bool(size) and size.get("source") == "default"
        sev = ("medium" if assumed or saved < 5 else "high") if state == "fixed" else "low"
        fix = None
        if state == "fixed":
            fix = {"change": "build_once", "before": c.get("code") or c["what"], "after": _fix_text(c)}
        summary = (f"{m.get('calls')} calls: {(b.get('ms') or 0):.3f} ms per call built each time, {(a.get('ms') or 0):.3f} ms built once "
                   f"({saved:.3f} ms saved per call). {(info.get('gate') or {}).get('basis', '')}")[:300]
        return finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, severity=sev,
                       confidence="high" if state in ("fixed", "nothing_to_gain") and not assumed else "medium",
                       summary=summary, fix=fix, extra={"setup": info})

    def _outcome(self, ctx, c, v, saved, st, info) -> dict:
        if v == "differs":
            return outcome(self.name, "blocked", "fix_results_differ")
        if v == "shared":
            return outcome(self.name, "nothing_to_gain", "setup.already_shared", evidence={"saved_ms": saved})
        if v == "cheap":
            return outcome(self.name, "nothing_to_gain", "already_cheap_measured", evidence={"saved_ms": saved, "min_saved_ms": float(st["min_saved_ms"])})
        if v != "gain":     # no saving beyond the spread: no problem was measured
            return outcome(self.name, "nothing_to_gain", "already_cheap_measured", evidence={"saved_ms": saved, "no_gain_beyond_spread": True})
        from .. import negligible_ms
        floor = negligible_ms(ctx.root)
        if saved < floor and not info.get("in_loop"):       # once per call, under the one floor of a Low value fix: never Fixed
            return outcome(self.name, "nothing_to_gain", "negligible_gain", evidence={"verified": True, "worth": {
                "saved_ms": saved, "thresholds": {"negligible_saved_ms": floor}, "words": f"saves {saved:.2f} ms per call"}})
        g = c.get("gate") or {}
        if g.get("known"):
            info["gate"] = {**g, "by": "code"}
            return outcome(self.name, "fixed", "verified", evidence={"gate": g.get("basis", "")[:120]})
        ans = ctx.answer(self._key(ctx, c))
        if ans is None:
            return outcome(self.name, "not_judged", "not_asked", evidence={"measured": "gain"}, next_step="ask_agent_about_setup")
        from ..calls import Calls
        cited = Calls._cited(self, ctx, ans.get("evidence"))
        if ans.get("answer") is None or not cited:
            return outcome(self.name, "not_judged", "agent_no_answer", source="claimed", evidence={"cited": bool(cited)})
        if ans["answer"]:
            info["gate"] = {"known": True, "by": "agent", "evidence": cited, "basis": f"agent, citing {cited}"}
            return outcome(self.name, "fixed", "verified", evidence={"gate": f"agent: {cited}"})
        return outcome(self.name, "nothing_to_gain", "setup.runs_once", source="claimed", evidence={"cited": cited})

    def handoff(self, f):
        text = handoff_text(f)
        s = f.get("setup") or {}
        add = [f"Built every call: {_words(s.get('what') or '')} in `{s.get('function')}`"]
        if (s.get("gate") or {}).get("basis"):
            add.append(f"Why it matters here: {s['gate']['basis']}")
        lines = text.split("\n")
        return "\n".join(lines[:3] + add + lines[3:])


def _safe_path(p) -> bool:
    import re
    return bool(p) and not str(p).startswith("/") and ".." not in str(p) and bool(re.fullmatch(r"[\w./-]{1,200}", str(p)))


def _stand_in(c) -> str:
    w, sh = c["what"], c.get("shape") or {}
    if c.get("runtime") == "node":
        from .node_measure import stand_in
        return stand_in(c)
    if c.get("state") == "snippet":
        return "your constructor and its class or constant, lifted; generated inputs (from its own schema or variables)"
    if c.get("state") == "standin":
        return {"tiktoken": "a generated encoding of 100,000 ranks under its own name, loaded as the code loads one",
                "onnx": "a generated 4-layer model of about 4 MB (a lower bound of your model's load)",
                "tokenizer": "a generated 30,000-word tokenizer saved and loaded from disk (a lower bound)"}.get(
                    __import__("codecop.kinds.standin_builds", fromlist=["STAND_IN"]).STAND_IN.get(w, ""), "a stand-in of the same class")
    if w.startswith("jinja2") or w == "string.Template":
        return f"a generated template of the same length ({sh.get('chars')} characters) and tag counts; yours is not run"
    if w.startswith("jsonschema"):
        return f"a generated schema with {sh.get('props')} properties, depth {sh.get('depth')}; generated instances"
    if w == "pydantic.TypeAdapter":
        return "the same type (builtins only); generated values"
    if w.startswith("file."):
        return "a generated file of the same size and format (its content is never read)"
    return "generated"


def _fix_text(c) -> str:
    w = c["what"]
    if c.get("runtime") == "node":
        from .node_measure import fix_text
        return fix_text(c)
    if w.startswith("file."):
        return ("# once: parse at start-up (or cache keyed by the file's mtime when it may change while running)\n"
                "@functools.lru_cache(maxsize=1)\ndef load_config(): ...")
    return (f"# once, at module level (or a cached function): build {_words(w)} and reuse it\n"
            f"_BUILT = ...  # the same constructor and arguments\n# in {c.get('function') or 'the function'}: use _BUILT")


__all__ = ["Setup", "about_chain"]
