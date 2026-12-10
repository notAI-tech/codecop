"""The loop kind: body-sized decode, parse, serialise, hash and compression work done on an event loop other requests
share (docs/kinds.md "the loop kind"). Proof level a (replay): CodeCop's own child calls the same library on generated
payloads at the expected sizes, with a heartbeat on the loop; nothing of the repository runs.

  codecs.py     the callee table (light rows are replayed here; heavy ones wait for the exec image)
  extract.py    discovery (Python ast): the call in an `async def`, its argument from the request
  run_codec.py  the child harness (also the setup kind's)
  measure.py    measurements, cache and verdicts (loop and setup)

Sizes come from expected.py: a note, then the code (a length check, a named limit), then a default ("sized by
assumption", never high severity, an open question listed). The verdict is judged at the largest known size: one call
alone must stall the loop at least `stall_matters_ms`, and a fix (a thread, else a process pool; both measured) must cut
the longest stall handlers/2 times beyond the spread with the same results.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .. import Kind, finding, handoff_text, measure as kmeasure, outcome, proof, register, sameness
from ... import expected, precision
from ..calls import rules as crules
from ..calls.harness import Unavailable
from . import codecs, extract, heavy, measure as M, node_codecs, node_extract, wide

PROMPT_VERSION = "loop-1"
ANSWER_SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"},
    "answer": {"type": ["boolean", "null"], "description": "true if other work runs on the same event loop while the call runs "
               "(other requests of a server, other messages of a worker); false if the loop runs only this task; null if you cannot tell"},
    "evidence": {"type": ["string", "null"], "description": "path:line of the route, worker or entry point that shows it"},
    "why": {"type": ["string", "null"]}}, "required": ["id", "answer"]}}}, "required": ["answers"]}


def service_origins(s: dict) -> list[dict]:
    """The site's entry points that are the service's: an example, script or tool server's route says nothing about it."""
    return [o for o in s.get("origins") or [] if isinstance(o, dict) and not crules.one_off_path(o.get("file"), [o])]


def entry_here(s: dict, hops: int = 0) -> bool:
    """The site's function is itself an entry point (an HTTP route, websocket or tool handler): its parameters are what a
    client sends (the entry-point rules of discover/origins.py, hops 0 in this file). Node: one hop in the same file is the
    handler a wrapper exports (`export const POST = withAuth(handler)`); its value must still be read from the request
    object (`request.json()`, `req.body`: node_extract.py), never a bare parameter."""
    return any(isinstance(o, dict) and o.get("kind") == "http" and int(o.get("hops") or 0) <= hops and o.get("file") == s.get("file")
               for o in s.get("origins") or [])


def node_server(s: dict) -> bool:
    """A Node site in a tree that looks like a front end, reached from an HTTP entry point in a server file (a Next.js
    `app/api/**/route.ts`, `pages/api`, a `*.server.ts`): server code shared by the app's routes, not browser code."""
    from ..calls.extract import SERVER_FILE
    return any(o.get("kind") == "http" and SERVER_FILE.search(str(o.get("file") or "")) for o in service_origins(s))


def about_chain(c: dict) -> list[str]:
    """Where a size note may be about, most specific first: the HTTP entry point, the function, the file, the repository."""
    out = []
    for o in service_origins(c):
        if o.get("kind") == "http" and o.get("name"):
            out.append(f"entry:{' '.join(str(o['name']).split())}"[:200])
            break
    if c.get("file") and c.get("function"):
        out.append(f"symbol:{c['file']}#{c['function']}")
    if c.get("file"):
        out.append(f"file:{c['file']}")
    out.append("")
    return out


def _cost(c: dict, m: dict) -> str:
    """The cost factor a password hash or key derivation was measured at, and where it came from."""
    call = c.get("call") or ""
    what = "iterations" if "pbkdf2" in call else "N" if "scrypt" in call else "bcrypt cost"
    where = c.get("rounds_from") or ("the library's default" if c.get("runtime") == "node" else "")
    return f"{what} {m.get('rounds')}" + (f" ({where})" if where and c.get("runtime") == "node" else "")


def _size(n, key: str = "") -> str:
    """A size in the unit of its key: megapixels for an image (image_pixels), else bytes."""
    if key == "image_pixels":
        try:
            return f"{float(n) / 1e6:.3g} MP"
        except (TypeError, ValueError):
            return "?"
    return _bytes(n)


def _bytes(n) -> str:
    try:
        x = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if x >= size:
            return f"{x / size:.3g} {unit}"
    return f"{x:,.0f} B"


@register
class Loop(Kind):
    name = "loop"
    label = "Event loop"
    one = "event-loop stall"
    prefix = "EL"
    items_per_call = 6
    cost_per_item_usd = (0.03, 0.08)
    reasons = {
        "loop.stall_below_threshold": ("nothing_to_gain", "one call stalls the loop less than the threshold at the largest size"),
        "loop.input_bounded": ("nothing_to_gain", "bounded: the input is cut before the call; the stall at the bound is small"),
        "loop.loop_not_shared": ("nothing_to_gain", "nothing else runs on its event loop (cited)"),
        "loop.session_not_shared_loop": ("nothing_to_gain", "no entry point runs it on a shared event loop, and the offload would "
                                                            "hand a sync database session to another thread"),
        "loop.offload_costs_more": ("blocked", "off the loop, the hand-off costs more than it saves (a trade-off)"),
        "loop.runtime_not_available": ("not_judged", "the library is not available to the harness"),
        "loop.heavy_library": ("not_judged", "a heavy library: measured in the exec image (a later level)"),
        "loop.blocking_flag_only": ("not_judged", "blocks the event loop while it runs: flagged with where it blocks, not measured"),
    }
    measures = {"loop_stall_ms": ("longest event-loop stall", "ms"), "stall_per_request_ms": ("stall per request (one call alone)", "ms"),
                "loop_p99_ms": ("p99 lateness of a task sharing the loop", "ms"),
                "handlers_wall_ms": ("time for the concurrent handlers", "ms")}

    def __init__(self):
        self._lock = threading.Lock()
        self._memo: dict = {}

    # --- discover and rules ----------------------------------------------------------------------------------------------
    def discover(self, ctx):
        st = M.settings_of(ctx.settings, M.LOOP_SETTINGS)
        out = extract.sites(ctx.root, ctx.by_lang, log=ctx.say)
        ts = list((ctx.by_lang or {}).get("typescript") or []) + list((ctx.by_lang or {}).get("javascript") or [])
        if ts:
            try:
                out += node_extract.ts_sites(Path(ctx.root), ts)
            except Exception as e:      # noqa: BLE001 -- one language must not lose the others
                ctx.say(f"loop: node extraction stopped ({type(e).__name__}: {e})")
        out += wide.sites(ctx, "loop", int(st["blocking_max_depth"]))
        return out[: int(st["max_sites"])]

    def rules(self, ctx, sites):
        st = M.settings_of(ctx.settings, M.LOOP_SETTINGS)
        cands, aside = [], {}
        for s in sites:
            if s.get("runtime") == "node" and s.get("browser") and node_server(s):
                s = {**s, "browser": False}
            why = crules.set_aside({**s, "scenario": "blocking_in_async"}, repo=ctx.root) or (s.get("aside") if s.get("runtime") == "node" else "")
            why = why or wide.aside(s, st)
            if not why and s.get("param") and not s.get("typed_request") and not entry_here(s, hops=1 if s.get("runtime") == "node" else 0):
                why = "not request data (a parameter of a function that is not the entry point)"
            if why:
                aside[why] = aside.get(why, 0) + 1
                continue
            g = crules.gate({**s, "scenario": "blocking_in_async", "origins": service_origins(s)}, int(st["max_loop_hops"]))
            why = wide.not_shared(ctx.root, s, g)
            if why:
                aside[why] = aside.get(why, 0) + 1
                continue
            cands.append({**{k: s.get(k) for k in ("id", "file", "line", "symbol", "function", "call", "lib", "light", "code", "arg",
                                                   "in_loop", "bound", "bound_line", "rounds", "code_limits", "origins", "role",
                                                   "helper", "param", "typed_request", "size_key", "family", "rounds_from", "request",
                                                   "in_async", "source", *wide.KEYS)},
                          "scenario": s.get("scenario") if s.get("scenario") == wide.SCENARIO else "loop_codec", "runtime": s.get("runtime") or "python", "gate": g, "ask": not g.get("known")})
            cands[-1] = wide.measured(cands[-1], ctx.root, heavy.py_files(ctx.root, (ctx.by_lang or {}).get("python")))
        codec_at = {(c.get("file"), c.get("line")) for c in cands if c.get("scenario") != wide.SCENARIO}
        if codec_at:        # a call the codec table measures (a password hash, a parse of request data) is not also a blocking site
            kept = [c for c in cands if c.get("scenario") != wide.SCENARIO or (c.get("file"), c.get("line")) not in codec_at]
            if len(kept) < len(cands):
                aside["measured as a codec call at the same line"] = len(cands) - len(kept)
            cands = kept
        self._save(ctx, "loop-rules.json", {"sites": len(sites), "candidates": len(cands), "set_aside": aside})
        return cands

    # --- sizes and measurement -------------------------------------------------------------------------------------------
    def _resolver(self, ctx) -> expected.Resolver:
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

    def _measurer(self, ctx) -> M.LoopMeasurer:
        k = ("m", str(ctx.out_dir))
        with self._lock:
            if k not in self._memo:
                self._memo[k] = M.LoopMeasurer(ctx.settings, Path(ctx.root), Path(ctx.out_dir))
            return self._memo[k]

    def sized(self, ctx, c) -> dict:
        r = self._resolver(ctx)
        chain = about_chain(c)
        key = c.get("size_key") if c.get("helper") or c.get("runtime") == "node" or c.get("source") else codecs.size_key(c["call"])
        # requests in flight and worker processes: a note when there is one, else the stated default (shown in the proof's
        # schedule; not an open question: the verdict's floor is one call alone, which neither changes)
        conc = r.resolve("concurrency", [a for a in chain if a.startswith("entry:")] + [""], ask=False)
        work = r.resolve("workers", [""], ask=False)
        if not key:
            return {"size": None, "conc": conc, "workers": work}
        return {"size": r.resolve(key, chain, c.get("code_limits") or []), "conc": conc, "workers": work}

    def judge(self, ctx, c) -> dict:
        mk = ("j", str(ctx.out_dir), c["id"])
        with self._lock:
            if mk in self._memo:
                return self._memo[mk]
        if c.get("scenario") == wide.SCENARIO:
            return {"error": "flag_only"}       # nothing to replay: its time is the file's, the database's or the lock holder's
        sz = self.sized(ctx, c)
        st = M.settings_of(ctx.settings, M.LOOP_SETTINGS)
        if c.get("source") and (sz.get("size") or {}).get("source") == "default":
            j = {"error": "size_unknown", "sz": sz}       # downloaded or read bytes with no cap in the code: not measured at a guess
        elif c.get("helper"):
            j = self._judge_helper(ctx, c, sz, st)
        elif c.get("runtime") == "node":
            j = self._judge_node(ctx, c, sz, st)
        elif c.get("scenario") == wide.HEAVY or (not c.get("light") and c.get("call") in heavy.RUNNABLE):
            j = self._judge_heavy(ctx, c, sz, st)
        elif not c.get("light"):
            j = {"error": "heavy", "sz": sz}
        else:
            size = sz["size"]
            pts = expected.sizes(size, int(st["sizes"])) if size else [1]
            judged = int(size["max"]) if size else 1
            try:
                m = self._measurer(ctx).codec(c["call"], c.get("lib") or "", pts, int(sz["conc"]["max"]), int(sz["workers"]["max"]),
                                              c.get("rounds") or (int(st["bcrypt_rounds"]) if c["call"].startswith(("bcrypt", "passlib")) else None))
                judged = min(judged, int(st["max_size_bytes"])) if size else 1
                j = {"m": m, "v": M.loop_verdict(m, judged, st), "sz": sz, "judged": judged}
            except Unavailable as e:
                j = {"error": "runtime", "why": str(e)[:200], "sz": sz}
            except Exception as e:      # noqa: BLE001 -- one call must not lose the others
                ctx.say(f"loop {c.get('file')}:{c.get('line')}: could not be measured ({type(e).__name__}: {str(e)[:120]})")
                j = {"error": "harness", "why": f"{type(e).__name__}: {str(e)[:160]}", "sz": sz}
        with self._lock:
            self._memo[mk] = j
        return j

    def _judge_node(self, ctx, c, sz, st) -> dict:
        """Node (replay): CodeCop's Node child does the call as written, in its asynchronous form or a worker pool."""
        from .node_measure import NodeLoopMeasurer
        size = sz["size"]
        pts = expected.sizes(size, int(st["sizes"])) if size else [1]
        rounds = c.get("rounds") or node_codecs.DEFAULT_COST.get(c.get("lib") or c["call"])
        k = ("nm", str(ctx.out_dir))
        with self._lock:
            if k not in self._memo:
                self._memo[k] = NodeLoopMeasurer(ctx.settings, Path(ctx.root), Path(ctx.out_dir))
            nm = self._memo[k]
        try:
            m = nm.codec(c["call"], pts, int(sz["conc"]["max"]), int(sz["workers"]["max"]), rounds if not size else None)
        except Unavailable as e:
            return {"error": "runtime", "why": str(e)[:200], "sz": sz}
        except Exception as e:      # noqa: BLE001 -- one call must not lose the others
            ctx.say(f"loop {c.get('file')}:{c.get('line')}: could not be measured ({type(e).__name__}: {str(e)[:120]})")
            return {"error": "harness", "why": f"{type(e).__name__}: {str(e)[:160]}", "sz": sz}
        m["rounds"] = rounds if not size else None
        judged = min(int(size["max"]), int(st["max_size_bytes"])) if size else 1
        return {"m": m, "v": M.loop_verdict(m, judged, st), "sz": sz, "judged": judged}

    def _judge_heavy(self, ctx, c, sz, st) -> dict:
        """A heavy library's entry call (heavy.py): CodeCop's own replay of it in the exec container, with the library at
        the repository's pin, on a generated input at the size the code allows; what it replays follows what the code does
        with the result (only the header, the decode, the code's draft)."""
        from ... import exec as X
        sk = c.get("sink") or {"file": c.get("file"), "line": c.get("line")}
        use = heavy.use_of(Path(ctx.root), str(sk.get("file") or ""), int(sk.get("line") or 0))
        code, imports, func = heavy.snippet(c["call"], use)
        size = sz["size"]
        cap = int(st["max_image_pixels"])
        pts = expected.sizes(size, int(st["sizes"])) if size else [expected.DEFAULTS["image_pixels"]]
        pts = sorted({max(1, min(int(x), cap)) for x in pts})
        ex = X.Exec.of(Path(ctx.root), Path(ctx.out_dir))
        got = M.exec_codec(ex, st, call=c["call"], code=code, imports=imports, func=func, sizes=pts, handlers=int(sz["conc"]["max"]),
                           workers=int(sz["workers"]["max"]), unit_bytes=3, ref=f"{c.get('file')}:{c.get('line')}", finding=c["id"])
        if got.get("error"):
            return {"error": "exec", "r": got["r"], "sz": sz}
        m = got["m"]
        judged = min(int(size["max"]), cap) if size else pts[-1]
        twice = heavy.decoded_twice(Path(ctx.root), heavy.py_files(ctx.root, (ctx.by_lang or {}).get("python")), c) if use.get("decode") else ""
        return {"m": m, "v": M.loop_verdict(m, judged, st), "sz": sz, "judged": judged, "ran": got["ran"], "same": got["same"],
                "use": use, "twice": twice}

    def _judge_helper(self, ctx, c, sz, st) -> dict:
        """Level b: the repository's own sync helper, lifted (lift.py) and run in the exec container (exec.py) by the
        loop_helper template: on the loop, in a thread, in a process pool, with the heartbeat. A Node helper
        (lift_node.py) runs the same way in the Node image: on the event loop and in a worker_threads pool."""
        from ... import exec as X
        h = c["helper"]
        node = c.get("runtime") == "node"
        if node:
            from ...lift_node import lift
        else:
            from ...lift import lift
        ex = X.Exec.of(Path(ctx.root), Path(ctx.out_dir))
        if not X.allows(ex.level, "snippet"):
            return {"error": "exec", "r": {"reason": "exec_level", "code": "level"}, "sz": sz}
        lf = lift(Path(ctx.root), h["file"], [h["name"]], helper=h["name"], max_lines=int(ex.st["lift_max_lines"]),
                  max_depth=int(ex.st["lift_max_depth"]))
        if lf.get("cannot"):
            return {"error": "exec", "r": {"reason": "exec_could_not_run", "code": "cannot_lift", "why": lf["cannot"]}, "sz": sz}
        size = sz["size"]
        pts = expected.sizes(size, int(st["sizes"])) if size else [16]
        pts = sorted({max(1, min(int(x), int(st["max_size_bytes"]))) for x in pts})
        handlers, workers = int(sz["conc"]["max"]), int(sz["workers"]["max"])
        modes = ["before", "worker"] if node else ["before", "thread"] + (["process"] if st["process_pool"] else [])
        by_size = {str(x): max(2, min(handlers, int(st["max_inflight_bytes"]) // max(x, 1))) for x in pts}
        r = ex.run(op="loop_helper", lang="node" if node else "python",
                   plan={"typescript": bool(lf.get("typescript")), "func": h["name"], "family": h.get("family") or "bytes", "sizes": pts, "handlers": handlers,
                                          "handlers_by_size": by_size, "heartbeat_ms": float(st["heartbeat_ms"]), "runs": int(st["runs"]),
                                          "modes": modes, "workers": workers, "seed": 1},
                   snippet=lf["code"], imports=lf["imports"], purpose="exec-loop", ref=f"{c.get('file')}:{c.get('line')}", finding=c["id"])
        if not r["ok"]:
            return {"error": "exec", "r": r, "sz": sz, "spans": lf["spans"]}
        res = r["result"]
        data = res.get("data") or {}
        same = res.get("same") or {}
        rows = M.curve(data.get("sizes") or [], handlers)
        if same.get("held"):
            for row in rows:        # the parent compared every handler's output (exact, or within the tolerance, said so)
                for mode in row["modes"].values():
                    mode["hashes"] = (row["modes"].get("before") or {}).get("hashes") or mode["hashes"]
        m = {"call": c["call"], "runtime": "Node (exec container)" if node else "CPython (exec container)",
             **({"fixes": ["worker"]} if node else {}), "handlers": handlers, "workers": workers, "rounds": None,
             "heartbeat_ms": float(st["heartbeat_ms"]), "runs": int(st["runs"]), "cpus": data.get("cpus"), "sizes": rows}
        judged = int(size["max"]) if size else pts[-1]
        judged = min(judged, int(st["max_size_bytes"]))
        return {"m": m, "v": M.loop_verdict(m, judged, st), "sz": sz, "judged": judged, "ran": r, "spans": lf["spans"], "same": same}

    # --- the agent (the shared-loop gate only) -----------------------------------------------------------------------------
    def _key(self, ctx, c):
        return ctx.answer_key(f"loop|{c.get('file')}|{c.get('symbol')}|{c.get('code')}", runtime=c.get("runtime") or "python",
                              prompt_version=PROMPT_VERSION)

    def _wants_agent(self, ctx, c) -> bool:
        if not c.get("ask") or ctx.answer(self._key(ctx, c)) is not None:
            return False
        return (self.judge(ctx, c).get("v") or {}).get("verdict") == "gain"

    def questions(self, ctx, cands):
        return [ctx.item(c["id"], label=f"{c['call']} in {c.get('function') or '?'}", file=c.get("file", ""), line=c.get("line") or 0,
                         score=2.0, why="measured stall; " + (c.get("gate") or {}).get("basis", ""))
                for c in cands if self._wants_agent(ctx, c)]

    def ask(self, ctx, cands, runner):
        todo = [c for c in cands if self._wants_agent(ctx, c)]
        per = max(1, int(self.items_per_call))
        for i in range(0, len(todo), per):
            part = todo[i:i + per]
            result = runner.run(prompt_for(part), ANSWER_SCHEMA, ctx.root)
            by = {str(a.get("id")): a for a in (getattr(result, "output", None) or {}).get("answers") or [] if isinstance(a, dict)}
            for c in part:
                a = by.get(c["id"])
                if a is not None:
                    ctx.remember(self._key(ctx, c), {"answer": a.get("answer"), "evidence": a.get("evidence"), "why": (a.get("why") or "")[:300]})

    # --- verify ------------------------------------------------------------------------------------------------------------
    def verify(self, ctx, cands):
        out = []
        try:
            for c in cands:
                out.append(self._finding(ctx, c))
            st = M.settings_of(ctx.settings, M.LOOP_SETTINGS)
            if st["flag_per_file"]:
                out = wide.by_file(out, int(st["flag_sites_max"]))
            else:
                out = [{**f, "loop": {**f["loop"], "by_file": False}} if wide.is_site_finding(f) else f for f in out]
        finally:
            self._resolver(ctx).save(self.name)
            with self._lock:
                for k in [k for k in self._memo if k[1] == str(ctx.out_dir)]:
                    self._memo.pop(k, None)
        return out

    def _finding(self, ctx, c) -> dict:
        if c.get("scenario") == wide.SCENARIO:
            return wide.flagged(self.name, c)
        j = self.judge(ctx, c)
        st = M.settings_of(ctx.settings, M.LOOP_SETTINGS)
        sz = j.get("sz") or {}
        size = sz.get("size")
        site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
        info = {"call": c["call"], "function": c.get("function"), "arg": c.get("arg"), "in_loop": c.get("in_loop"),
                "gate": c.get("gate") or {}, "bound": c.get("bound"), "bound_line": c.get("bound_line")}
        title = f"{c['call']} {'per item ' if c.get('in_loop') else ''}on the event loop in async {c.get('function') or 'a function'}"
        node = c.get("runtime") == "node"
        if node:
            title = f"{c['call']} on the event loop in {c.get('function') or 'a handler'}"
            info.update(runtime="node", family=c.get("family"), rounds_from=c.get("rounds_from") or "", request=c.get("request") or "")
        resolver = self._resolver(ctx)
        for r in (size, sz.get("conc"), sz.get("workers")):
            if r:
                resolver.depends(r, c["id"])
        if c.get("source"):
            info["source"] = c["source"]
            title += " (downloaded data)" if c["source"] == "download" else " (a file's contents)"
        if c.get("helper"):
            info.update(helper=c["helper"])
            title = f"{c['helper']['name']}() ({c['helper'].get('work')}) on the event loop in {'' if node else 'async '}{c.get('function') or 'a function'}"
        if c.get("scenario") == wide.HEAVY:
            t = c.get("through") or {}
            sk = c.get("sink") or {}
            info.update(through=t or None, opens_at=f"{sk.get('file')}:{sk.get('line')}", code=str(c.get("code") or "")[:160])
            via = f" via {t['name']}()" if t.get("name") else ""
            title = f"{c['call']}{via} on the event loop in async {c.get('function') or 'a function'}"
        if j.get("use"):
            info.update(replayed=heavy.replay_words(j["use"]), **({"decoded_twice": j["twice"]} if j.get("twice") else {}))
        if j.get("error") == "exec":
            from ..execproof import failed
            o = failed(self.name, j["r"])
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low", extra={"loop": info})
        if j.get("error") == "size_unknown":
            what = "what a download hands back" if c["source"] == "download" else "a file's contents"
            o = outcome(self.name, "not_judged", "needs_production_fact", source="claimed",
                        evidence={"size": "unknown", "input": (c.get("arg") or "")[:120], "question": (size or {}).get("question") or ""},
                        next_step="say how large they get (codecop learn expect --file-bytes), or state a limit in the code")
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low",
                           summary=(f"{c['call']} runs on the event loop on {what} ({c.get('arg')}). Size unknown: the code states no limit "
                                    "on it, so nothing was measured at a guess.")[:300], extra={"loop": info})
        if j.get("error") == "heavy":
            o = outcome(self.name, "not_judged", "loop.heavy_library", source="claimed", evidence={"library": c.get("lib")},
                        next_step="measure in the exec image")
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low", extra={"loop": info})
        if j.get("error") == "runtime":
            o = outcome(self.name, "not_judged", "loop.runtime_not_available", source="claimed", evidence={"library": c.get("lib")})
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low",
                           summary=f"could not be judged: {j.get('why')}"[:300], extra={"loop": info})
        if j.get("error"):
            o = outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": (j.get("why") or "")[:80]})
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low",
                           summary=(j.get("why") or "")[:300], extra={"loop": info})
        m, v = j["m"], j["v"]
        row = v.get("at") or {}
        modes = row.get("modes") or {}
        b = modes.get("before") or {}
        fixm = modes.get(v.get("fix")) if v.get("fix") else next((modes[k] for k in reversed(m.get("fixes") or ("thread", "process"))
                                                                   if modes.get(k)), {})
        fixm = fixm or {}
        info.update(fix=v.get("fix") or "", thread_cut=v.get("thread_cut"), judged_at=j.get("judged"), handlers=m.get("handlers"),
                    workers=m.get("workers"), call_ms=row.get("call_ms"), matters_from=v.get("matters_from"),
                    curve=[{"size": r["size"], "call_ms": r["call_ms"], **{f"{k}_stall_ms": (r["modes"].get(k) or {}).get("stall_ms") for k in r["modes"]}}
                           for r in m.get("sizes") or []],
                    timeline={"before": {"stalls": b.get("stalls") or []}, "after": {"stalls": fixm.get("stalls") or []}},
                    thread={"stall_ms": (modes.get("thread") or {}).get("stall_ms"), "p99_ms": (modes.get("thread") or {}).get("p99_ms")},
                    process={"stall_ms": (modes.get("process") or {}).get("stall_ms"), "p99_ms": (modes.get("process") or {}).get("p99_ms")})
        pr = self._proof(c, m, v, j, size, b, fixm)
        o = self._outcome(ctx, c, m, v, info, size)
        if j.get("use"):
            ev = o.setdefault("evidence", {})
            ev["replayed"] = heavy.replay_words(j["use"])[:160]
            if j.get("twice"):
                ev["decoded_twice"] = j["twice"][:300]
            if isinstance(ev.get("possible"), dict) and size:
                o["next_step"] = "say how many pixels the images have (codecop learn expect --image-pixels), or state a cap in the code"
                mf = v.get("matters_from") or {}
                ev["possible"] = {"words": f"stalls the loop about {float(row.get('call_ms') or 0):.0f} ms at {_size(row.get('size'), size['key'])}"
                                  + (f" from about {_size(mf['size'], size['key'])}" if mf.get("size") else "") + "; the real size is not known"}
        state = o["state"]
        assumed = bool(size) and size.get("source") == "default"
        sev = "low"
        if state == "fixed":
            sev = "medium" if assumed or (row.get("call_ms") or 0) < 100 else "high"
        fix = None
        if state == "fixed":
            name = c["helper"]["name"] if c.get("helper") else c["call"]
            if node:
                fix = {"change": "async_form" if v["fix"] == "async" else "worker_pool", "before": c.get("code") or c["call"],
                       "after": node_codecs.FIX_WORDS["worker_after_async" if v["fix"] == "worker" and "async" in (m.get("fixes") or [])
                                                      else v["fix"]].format(call=name, async_form=node_codecs.async_form(c["call"]))}
            else:
                fix = {"change": "to_thread" if v["fix"] == "thread" else "process_pool", "before": c.get("code") or c["call"],
                       "after": codecs.FIX_WORDS[v["fix"]].format(call=name)}
                if c.get("scenario") == wide.HEAVY and v["fix"] == "thread":      # the helper as the code calls it, in its idiom
                    from . import blocking
                    fix["after"] = blocking.fix_words(c)
        return finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, severity=sev,
                       confidence="high" if state in ("fixed", "nothing_to_gain") and not assumed else "medium",
                       summary=self._summary(c, m, v, j, size, b, fixm), fix=fix, extra={"loop": info})

    def _proof(self, c, m, v, j, size, b, fixm) -> dict:
        row = v.get("at") or {}
        ms = [kmeasure("loop_stall_ms", "ms", b.get("stall_ms"), fixm.get("stall_ms"), spread_before=b.get("stall_spread"),
                       spread_after=fixm.get("stall_spread"), runs=m.get("runs")),
              kmeasure("stall_per_request_ms", "ms", row.get("call_ms"), None, verdict=False),
              kmeasure("loop_p99_ms", "ms", b.get("p99_ms"), fixm.get("p99_ms"), spread_before=b.get("p99_spread"),
                       spread_after=fixm.get("p99_spread"), runs=m.get("runs"), verdict=False),
              kmeasure("handlers_wall_ms", "ms", b.get("wall_ms"), fixm.get("wall_ms"), spread_before=b.get("wall_spread"),
                       spread_after=fixm.get("wall_spread"), runs=m.get("runs"), verdict=False)]
        same = b.get("hashes") == fixm.get("hashes") if fixm else None
        level, ran, mode, extra_same = "replay", None, "exact", {}
        if c.get("helper"):
            from ..execproof import ran_of
            level, ran = "snippet", ran_of(j.get("ran") or {}, j.get("spans"))
            sm = j.get("same") or {}
            mode = sm.get("mode") or "exact"
            if mode == "tolerance":
                extra_same = {"rtol": None, "max_diff": sm.get("max_diff")}
        if j.get("use"):        # a heavy library's entry call, CodeCop's own replay in the exec container (heavy.py)
            from ..execproof import ran_of
            ran = ran_of(j.get("ran") or {}, None)
            mode = (j.get("same") or {}).get("mode") or "exact"
        unit = "chars" if (size or {}).get("key") == "text_chars" else "pixels" if (size or {}).get("key") == "image_pixels" else "bytes"
        pts = [r["size"] for r in m.get("sizes") or []]
        series = [{"name": f"longest stall, {mode}", "x_unit": unit, "y_unit": "ms",
                   "points": [[r["size"], (r["modes"].get(mode) or {}).get("stall_ms")] for r in m.get("sizes") or []]}
                  for mode in ("before", "thread", "process", "async", "worker") if any(mode in r["modes"] for r in m.get("sizes") or [])]
        series.append({"name": "one call alone", "x_unit": unit, "y_unit": "ms", "points": [[r["size"], r["call_ms"]] for r in m.get("sizes") or []]})
        sb = None
        if size:
            sb = {"key": size["key"], "typical": size["typical"], "max": size["max"], "judged_at": j.get("judged"), "source": size["source"],
                  "ref": size.get("ref") or "", "question": size.get("question") or "", "about": size.get("about") or ""}
        family = (codecs.CODECS.get(c["call"]) or {}).get("input") or (c.get("helper") or {}).get("family") or \
            ({"fixed": "password", "body": "body", "file": "file"}.get(c.get("family") or "") if c.get("runtime") == "node" else None)
        inputs = {"family": f"generated {family} payloads" + (" (a stand-in pydantic model of the body's records; yours is not run)"
                                                               if c["call"].startswith("pydantic") else "")
                  + ("; the operating system's randomness seeded per call in every mode" if c.get("helper") else ""),
                  "typical": _bytes(size["typical"]) if size else (_cost(c, m) if m.get("rounds") else "")}
        if j.get("use"):
            inputs = {"family": f"a generated photo-like JPEG per size, {m.get('runtime')}; {heavy.replay_words(j['use'])}",
                      "typical": _size(size["typical"], size["key"]) if size else ""}
        return proof(source="sandbox", measures=ms,
                     same=sameness("same_output", same, compared=m.get("handlers"), mode=mode, **extra_same,
                                   basis=f"{m.get('handlers')} handlers' results hashed at {len(pts)} sizes, on the loop and off it"),
                     runtime={"engine": m.get("runtime") or "CPython", "version": "",
                              "settings": {"handlers": m.get("handlers"), "heartbeat": f"{m.get('heartbeat_ms'):g} ms",
                                           ("worker pool" if c.get("runtime") == "node" else "process pool"): f"{m.get('workers')} workers",
                                           "CPUs": m.get("cpus")}},
                     scale={"name": "payload size", "unit": unit, "points": pts, "at": j.get("judged") or (pts[-1] if pts else 0)} if size else None,
                     schedule={"handlers": m.get("handlers"), "heartbeat_ms": m.get("heartbeat_ms"), "workers": m.get("workers")},
                     series=series[:8], inputs=inputs, level=level, sized_by=sb, ran=ran)

    def _outcome(self, ctx, c, m, v, info, size) -> dict:
        verdict = v.get("verdict")
        row = v.get("at") or {}
        if verdict == "below":
            if c.get("bound") and size and size.get("source") == "code" and size.get("ref") == c.get("bound_line"):
                return outcome(self.name, "nothing_to_gain", "loop.input_bounded",
                               evidence={"bound": c["bound"], "line": c.get("bound_line"), "stall_ms": row.get("call_ms")})
            mf = v.get("matters_from") or {}
            return outcome(self.name, "nothing_to_gain", "loop.stall_below_threshold",
                           evidence={"stall_ms": row.get("call_ms"), "threshold_ms": float(M.settings_of(ctx.settings, M.LOOP_SETTINGS)["stall_matters_ms"]),
                                     "matters_from_size": mf.get("size"), "matters_from_measured": bool(mf.get("measured"))})
        if verdict == "differs":
            return outcome(self.name, "blocked", "fix_results_differ")
        if verdict == "costs_more":
            return outcome(self.name, "blocked", "loop.offload_costs_more", evidence={"fix": v.get("fix")})
        if verdict != "gain":
            return outcome(self.name, "blocked", "no_gain_measured", evidence={"thread_cut": bool(v.get("thread_cut"))},
                           next_step="measure another fix (an async library, streaming)")
        g = c.get("gate") or {}
        if size and size.get("source") == "default":
            # a payload size nobody stated is never a win by itself: the size is the question, with where it starts to matter
            mf = v.get("matters_from") or {}
            return outcome(self.name, "not_judged", "needs_production_fact",
                           evidence={"verified": True, "assumed": True, "sized_by": "default", "question": size.get("question") or "",
                                     "about": size.get("about") or "", "stall_ms": row.get("call_ms"), "fix": v.get("fix"),
                                     "matters_from_size": mf.get("size"), "matters_from_measured": bool(mf.get("measured")),
                                     "possible": precision.loop_possible(row.get("call_ms"), row.get("size"), mf)},
                           next_step="say how large they get (codecop learn expect --body-bytes), or state a limit in the code")
        if g.get("known"):
            info["gate"] = {**g, "by": "code"}
            return outcome(self.name, "fixed", "verified", evidence={"gate": g.get("basis", "")[:120], "fix": v.get("fix")})
        ans = ctx.answer(self._key(ctx, c))
        if ans is None:
            return outcome(self.name, "not_judged", "not_asked", evidence={"measured": "gain"}, next_step="ask_agent_about_loop")
        from ..calls import Calls
        cited = Calls._cited(self, ctx, ans.get("evidence"))       # the path:line must exist (the calls kind's check)
        if ans.get("answer") is None or not cited:
            return outcome(self.name, "not_judged", "agent_no_answer", source="claimed", evidence={"measured": "gain", "cited": bool(cited)})
        info["gate"] = {"known": True, "by": "agent", "evidence": cited, "basis": f"agent, citing {cited}"}
        if ans["answer"]:
            return outcome(self.name, "fixed", "verified", evidence={"gate": f"agent: {cited}", "fix": v.get("fix")})
        return outcome(self.name, "nothing_to_gain", "loop.loop_not_shared", source="claimed", evidence={"cited": cited})

    @staticmethod
    def _summary(c, m, v, j, size, b, fixm) -> str:
        row = v.get("at") or {}
        at = _size(j.get("judged"), size["key"]) if size else (_cost(c, m) if m.get("rounds") else
                                                    "a generated password (the helper's own cost factor)" if c.get("helper") else "the library's default")
        how = {"note": "your note", "code": f"the code ({(size or {}).get('ref')})", "default": "an assumption"}.get((size or {}).get("source"), "")
        if c.get("source") and (size or {}).get("source") == "code":
            how = f"the cap the code states at {size.get('ref')}; {'downloaded data' if c['source'] == 'download' else 'a file read'}"
        s = f"At {at}{f' ({how})' if how else ''}: one call stalls the loop {row.get('call_ms', 0):.1f} ms; {row.get('handlers') or m.get('handlers')} in flight stall it " \
            f"{(b.get('stall_ms') or 0):.0f} ms"
        if v.get("verdict") == "gain":
            s += f", {(fixm.get('stall_ms') or 0):.1f} ms " + {"thread": "in a thread", "process": "in a process pool", "async": "with the async form",
                                                              "worker": "in a worker thread"}.get(v["fix"], v["fix"])
            if v["fix"] == "process" and v.get("thread_cut") is False:
                s += " (a thread did not cut it)"
        mf = v.get("matters_from") or {}
        if mf.get("size") and size:
            s += f". Matters from {_size(mf['size'], size['key'])}{'' if mf.get('measured') else ' (estimated)'}"
        if j.get("use"):        # heavy.py: the entry call alone, a lower bound of the code's work
            import re
            s += (". Only the header read is replayed" if not j["use"].get("decode") else
                  ". Decode only replayed: a lower bound") + ("; " + re.sub(r" \w+\(\w+\)", "", j["twice"].split(";")[0]) if j.get("twice") else "")
        return (s + ".")[:300]

    # --- report and hand-off -------------------------------------------------------------------------------------------------
    def handoff(self, f):
        text = handoff_text(f)
        lp = f.get("loop") or {}
        if lp.get("blocks_at"):         # a blocking call that is not a codec: where it blocks and the fix, nothing measured
            at = lp["blocks_at"]
            lines = text.split("\n")
            if lp.get("sites"):         # one flag per file: its sites, sorted by line
                return "\n".join(lines[:3] + [f"Sites ({int(lp.get('sites_total') or len(lp['sites']))}):"] + wide.site_lines(f, indent="")
                                 + ["Fix: move each call off the event loop (await asyncio.to_thread(...), or the library's async form)"] + lines[3:])
            return "\n".join(lines[:3] + [f"Blocks at {at.get('file')}:{at.get('line')}: `{at.get('code') or lp.get('call')}`",
                                          f"Fix: {lp.get('fix_words')}"] + lines[3:])
        add = [f"Call `{lp.get('call')}` on {lp.get('arg') or 'the request'}" + (" (per item)" if lp.get("in_loop") else "")]
        if (lp.get("gate") or {}).get("basis"):
            add.append(f"Why it matters here: {lp['gate']['basis']}")
        if lp.get("runtime") == "node" and lp.get("fix") in ("async", "worker"):
            add.append("Fix: " + str((f.get("fix") or {}).get("after") or node_codecs.FIX_WORDS[lp["fix"]].format(
                call=lp.get("call"), async_form=node_codecs.async_form(lp.get("call") or ""))))
        elif lp.get("fix") == "process":
            add.append("Fix: run it in a process pool made once at start-up (loop.run_in_executor(pool, fn, data)); a thread "
                       "measured no shorter stall: the call holds the GIL.")
        elif lp.get("fix") == "thread":
            add.append("Fix: await asyncio.to_thread(fn, data) (the library releases the GIL, a thread is enough).")
        lines = text.split("\n")
        return "\n".join(lines[:3] + add + lines[3:])

    def _save(self, ctx, name, doc):
        try:
            p = Path(ctx.out_dir) / "kinds" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(doc, indent=1))
        except OSError:
            pass


def prompt_for(cands: list[dict]) -> str:
    parts = ["You check facts the code shows about work CodeCop measured stalling an event loop (read the files; do not run "
             "anything). Answer `answer` true, false or null, and `evidence` as `path:line` of the line that shows it. An answer "
             "without a `path:line` that exists is ignored. Never open `.env` files or anything under an `envs/` directory.", ""]
    for c in cands:
        parts.append(f"- id {c['id']}: {c.get('file')}:{c.get('line')} in async `{c.get('function') or '?'}` calls `{c['call']}` on the "
                     f"event loop. While it runs, can other work run on the same loop (other requests of a server, other messages "
                     f"of a worker, other tasks gathered together)? false if the loop runs only this task (a script's asyncio.run(main())).")
    return "\n".join(parts)


__all__ = ["Loop", "about_chain"]
