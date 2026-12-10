"""The calls kind: outbound calls that waste time or can hang, proven by replaying the call shape in CodeCop's own harness
against a stand-in server CodeCop starts on loopback. docs/kinds.md is the contract; this package:

  extract.py   discovery per language (Python ast, TypeScript/JavaScript and Go tree-sitter): the call shape and facts
  rules.py     what is set aside and why; for each candidate the gate its verdict needs (repeats / shares its loop)
  standin.py   the stand-in upstream: HTTP(S) with a simulated round trip, a listener that never answers, RESP
  harness.py   the runtimes (CPython with the repository's HTTP library, Node, Go) and the call into each runner
  measure.py   the measurements (counts the stand-in keeps, event-loop stalls, the deadline) and the verdicts
  runners/     run_python.py, run_node.js, run_go.go: CodeCop's own small programs, one JSON request each

Three scenarios: `client_per_call` (speed), `blocking_in_async` (speed), `no_timeout` (harm: correctness: a call that can
wait forever holds its worker). Nothing of the repository is executed: only the call's library, verb and literal
arguments are replayed, never its URLs, credentials or commands.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from ... import precision
from .. import Kind, finding, handoff_text, measure as kmeasure, negligible_ms, outcome, proof, register, sameness
from . import extract, measure as M, perrequest, rules, syncinasync, transport
from .harness import Unavailable

PROMPT_VERSION = "calls-1"
SCENARIOS = ("client_per_call", "blocking_in_async", "no_timeout", "calls_in_loop")
ANSWER_SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"},
    "answer": {"type": ["boolean", "null"], "description": "client_per_call: true if the function runs many times while the process "
               "lives; blocking_in_async: true if other work runs on the same event loop while the call waits; null if you cannot tell"},
    "evidence": {"type": ["string", "null"], "description": "path:line of the caller, loop, route, scheduler or entry point that shows it"},
    "why": {"type": ["string", "null"]}}, "required": ["id", "answer"]}}}, "required": ["answers"]}
RUNTIME_WORDS = {"python": "CPython", "node": "Node", "go": "Go", "rust": "Rust (cargo)", "java": "a JDK"}


@register
class Calls(Kind):
    name = "calls"
    label = "Outbound calls"
    one = "outbound call"
    prefix = "C"
    items_per_call = 6
    cost_per_item_usd = (0.03, 0.08)
    harm_is_bug = False
    harm_words = {"correctness": "can hang: no timeout"}
    doctor_word = "runtime"
    doctor_missing = "its call sites are reported as could not be judged: runtime not available"
    reasons = {
        "calls.fix_raises_concurrency": ("blocked", "faster, can choke the service it calls: suggested with its bound, not proven"),
        "calls.already_shared": ("nothing_to_gain", "already shares its connections (measured)"),
        "calls.runs_once": ("nothing_to_gain", "runs once per process (cited)"),
        "calls.loop_not_shared": ("nothing_to_gain", "nothing else runs on its event loop (cited)"),
        "calls.has_default_timeout": ("nothing_to_gain", "returns by itself before the deadline (a library default)"),
        "calls.runtime_not_available": ("not_judged", "runtime not available"),
        "calls.no_stand_in": ("not_judged", "no stand-in for this library or protocol yet"),
        "calls.timeout_not_visible": ("not_judged", "timeout not visible in this repository: the client's transport is built outside the code read"),
        "calls.per_call_on_purpose": ("nothing_to_gain", "built per call on purpose (the code or a note says why)"),
        "calls.no_timeout_flag_only": ("not_judged", "no timeout: could wait up to the runtime's limit (a guard, flagged, not a proven fix)"),
        "calls.independence_not_shown_flag_only": ("not_judged", "calls one after another, not shown independent: flagged, not measured"),
        "calls.own_limit_flag_only": ("not_judged", "no timeout of its own; the runtime gives up by itself (documented): flagged, a guard not a proven fix"),
    }
    measures = {"connections_opened": ("connections opened", "count"), "tls_handshakes": ("TLS handshakes", "count"),
                "time_per_call": ("time per call at the stated round trip", "ms"), "time_per_call_loopback": ("time per call on loopback", "ms"),
                "loop_stall_ms": ("longest event-loop stall", "ms"), "handlers_wall_ms": ("time for the concurrent handlers", "ms"),
                "returned_by_deadline": ("returned by the deadline", "runs"), "seconds_until_return": ("seconds until the call returned", "s"),
                "loop_wall_ms": ("time for the loop's calls", "ms"), "requests_sent": ("requests sent", "count"),
                "peak_in_flight": ("most calls in flight at once", "count")}

    def __init__(self):
        self._lock = threading.Lock()
        self._memo: dict = {}

    # --- discover --------------------------------------------------------------------------------------------------------
    def discover(self, ctx):
        st = M.settings_of(ctx.settings)
        out = extract.sites(ctx.root, ctx.by_lang, log=ctx.say)
        out += syncinasync.hop_sites(ctx.root, ctx.by_lang, log=ctx.say)
        if len(out) > int(st["max_sites"]):
            ctx.say(f"calls: kept the first {st['max_sites']} of {len(out)} sites (setting max_sites)")
            out = out[: int(st["max_sites"])]
        return out

    # --- rules -----------------------------------------------------------------------------------------------------------
    def rules(self, ctx, sites):
        cands, counts = rules.classify(sites, int(M.settings_of(ctx.settings)["max_loop_hops"]), ctx.root)
        notes = _purpose_notes(ctx)
        for c in cands:
            c["shape"] = rules.REPLAY_CLIENT.get((c["runtime"], c["call"]), c["call"])
            if c["call"] == "boto3.client" and c.get("service") != "s3":
                c["shape"] = "boto3.build"
            if c["scenario"] == "client_per_call" and not c.get("on_purpose"):
                hit = notes.get(f"{c.get('file')}#{c.get('function')}") or notes.get(c.get("file") or "")
                if hit:
                    c["on_purpose"], c["purpose_note"] = hit
            if c["scenario"] == "no_timeout" and c.get("call") == "http.Client{}":
                # a transport from a dependency, the caller or a field: its timeouts are not in the code read (transport.py)
                where, words = transport.go_client_transport(ctx.root, c.get("file") or "", c.get("line") or 0)
                if where:
                    c["transport"] = {"from": where, "words": words}
        claimed = _llm_claims(ctx, cands)
        if claimed:
            # the same raw request to a model API, with no timeout: the model-calls kind reports it (with who waits)
            cands = [c for c in cands if c.get("id") not in claimed]
            counts["no_timeout_reported_by_llm"] = len(claimed)
        claimed = _llm_loop_claims(ctx, cands)
        if claimed:
            # model calls in a loop, embeddings one text at a time, a blocking model client in async code: the model-calls
            # kind reports the same lines (one finding per loop or send, every language it reads)
            cands = [c for c in cands if c.get("id") not in claimed]
            counts["loop_or_async_reported_by_llm"] = len(claimed)
        self._save(ctx, "calls-rules.json", counts)
        return cands

    # --- measurement -----------------------------------------------------------------------------------------------------
    def _measurer(self, ctx) -> M.Measurer:
        with self._lock:
            k = ("m", str(ctx.out_dir))
            if k not in self._memo:
                self._memo[k] = M.Measurer(ctx.settings, Path(ctx.root), Path(ctx.out_dir))
            return self._memo[k]

    def judge(self, ctx, c) -> dict:
        """The measurement and the measured verdict of one candidate (memoised): {verdict, m} or {error, why}."""
        mk = ("j", str(ctx.out_dir), c["id"])
        with self._lock:
            if mk in self._memo:
                return self._memo[mk]
        if not c.get("replay") and not c.get("on_purpose") and not (c["scenario"] == "calls_in_loop" and not c.get("independent")):
            j = {"error": "no_stand_in"}
        else:
            ms = self._measurer(ctx)
            try:
                got = perrequest.judge(self, ctx, c, ms)
                if got is not None:
                    j = got
                elif c["scenario"] == "client_per_call":
                    m = ms.client(c)
                    j = {"m": m, "verdict": M.client_verdict(m, float(ms.st["min_gain"]))}
                elif c["scenario"] == "blocking_in_async":
                    m = ms.block(c)
                    j = {"m": m, "verdict": M.block_verdict(m)}
                else:
                    m = ms.hang(c)
                    j = {"m": m, "verdict": M.hang_verdict(m)}
            except Unavailable as e:
                j = {"error": "runtime", "why": str(e)[:200]}
            except Exception as e:      # noqa: BLE001 -- one shape must not lose the others
                ctx.say(f"calls {c.get('file')}:{c.get('line')}: could not be measured ({type(e).__name__}: {str(e)[:120]})")
                j = {"error": "harness", "why": f"{type(e).__name__}: {str(e)[:160]}"}
        with self._lock:
            self._memo[mk] = j
        return j

    # --- the agent -------------------------------------------------------------------------------------------------------
    def _key(self, ctx, c):
        return ctx.answer_key(f"{c['scenario']}|{c.get('file')}|{c.get('symbol')}|{c.get('code')}", runtime=c.get("runtime") or "",
                              prompt_version=PROMPT_VERSION)

    def _wants_agent(self, ctx, c) -> bool:
        if not c.get("ask") or ctx.answer(self._key(ctx, c)) is not None:
            return False
        j = self.judge(ctx, c)
        if j.get("verdict") != "gain":
            return False
        # too small to matter whatever the answer: not worth a question
        return not (c["scenario"] == "client_per_call" and not j.get("how") and self._small(ctx, c, self._client_proof(ctx, c, j["m"])[2]))

    def questions(self, ctx, cands):
        out = []
        for c in cands:
            if not self._wants_agent(ctx, c):
                continue
            out.append(ctx.item(c["id"], label=f"{c['call']} in {c.get('function') or c.get('symbol') or '?'}", file=c.get("file", ""),
                                line=c.get("line") or 0, score=2.0 if c["scenario"] == "blocking_in_async" else 1.0,
                                why="measured gain; " + (c.get("gate") or {}).get("basis", "")))
        return out

    def ask(self, ctx, cands, runner):
        todo = [c for c in cands if self._wants_agent(ctx, c)]
        per = max(1, int(self.items_per_call))
        for i in range(0, len(todo), per):
            part = todo[i:i + per]
            result = runner.run(prompt_for(part), ANSWER_SCHEMA, ctx.root)
            answers = (getattr(result, "output", None) or {}).get("answers") or []
            by = {str(a.get("id")): a for a in answers if isinstance(a, dict)}
            for c in part:
                a = by.get(c["id"])
                if a is not None:
                    ctx.remember(self._key(ctx, c), {"answer": a.get("answer"), "evidence": a.get("evidence"), "why": (a.get("why") or "")[:300]})

    def _cited(self, ctx, ev) -> str:
        """The agent's `path:line` when that line exists in the repository, else ''."""
        m = re.match(r"^\s*([^\s:]+):(\d+)", str(ev or ""))
        if not m:
            return ""
        try:
            p = (Path(ctx.root) / m.group(1)).resolve()
            if Path(ctx.root).resolve() not in p.parents:
                return ""
            n = len(p.read_text(errors="replace").splitlines())
        except (OSError, ValueError):
            return ""
        return f"{m.group(1)}:{m.group(2)}" if 1 <= int(m.group(2)) <= n else ""

    # --- verify ----------------------------------------------------------------------------------------------------------
    def verify(self, ctx, cands):
        out = []
        try:
            for c in cands:
                out.append(self._finding(ctx, c))
            out = group_guards(group_per_function(out))
        finally:
            with self._lock:
                m = self._memo.pop(("m", str(ctx.out_dir)), None)
            if m is not None:
                m.close()
        return out

    def _finding(self, ctx, c) -> dict:
        sc = c["scenario"]
        site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
        harm = "correctness" if sc == "no_timeout" else "speed"
        info = {"scenario": sc, "call": c["call"], "runtime": c.get("runtime"), "code": c.get("code"), "function": c.get("function"),
                "gate": c.get("gate") or {}}
        title = self._title(c)
        tr = c.get("transport") or {}
        if tr.get("from"):
            # a flag, never a verified hang: the transport may carry its own timeouts
            info["transport"] = tr
            o = outcome(self.name, "not_judged", "calls.timeout_not_visible", source="claimed", evidence={"transport": tr["words"][:120]},
                        next_step="check_the_transport_timeouts")
            return finding(self.name, id=c["id"], title=f"{c['call']} without a Timeout in {c.get('function') or 'a function'}: timeout not "
                           "visible in this repository", site=site, outcome=o, harm=harm, severity="low", confidence="low",
                           summary=f"The client sets no Timeout; its transport is {tr['words']}, so whether a call can hang depends on "
                                   "timeouts CodeCop did not read. Check that transport, or set Timeout on the client.",
                           fix={"change": "add_timeout", "before": c.get("code") or c["call"], "after": timeout_text(c, {})}, extra={"calls": info})
        j = self.judge(ctx, c)
        if sc == "calls_in_loop":
            title = perrequest.title(c)
            info.update({k: c.get(k) for k in ("lib", "sdk", "mode", "batch", "independent", "items_code") if c.get(k) is not None})
        got = perrequest.special(self, ctx, c, j, info, site, title)
        if got is not None:
            return got
        if c.get("helper"):
            info["helper"] = c["helper"]
        if c.get("reached"):
            info["reached"] = c["reached"]
        if j.get("error") == "no_stand_in":
            # per item of a loop and nothing to measure it with: on the Flagged list (noticed), with the loop as its evidence
            per_item = sc == "calls_in_loop" or (c.get("gate") or {}).get("per_item")
            # a client the list does not know, built on every call of a function the code shows repeating: noticed too
            unl = c.get("unlisted") if (c.get("gate") or {}).get("known") or (c.get("gate") or {}).get("long_running") else None
            o = outcome(self.name, "not_judged", "calls.no_stand_in", source="claimed",
                        evidence={"library": c.get("lib") or c["call"], **({"flag": "noticed"} if per_item or unl else {}),
                                  **({"gate": (c.get("gate") or {}).get("basis", "")[:120]} if unl else {})},
                        next_step="time the loop by hand: one connection, or a bounded number of calls in flight" if per_item else
                        "build it once (at start-up, or kept after the first call) and reuse it" if unl else
                        "replay this library's protocol on a stand-in")
            if c.get("unlisted"):
                info["unlisted"] = c["unlisted"]
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, harm=harm, severity="low", confidence="low",
                           summary=(perrequest.helper_summary(c) or (c.get("unlisted") or {}).get("words") or
                                    f"{c['call']}: CodeCop has no stand-in for this library yet; nothing measured")[:300],
                           extra={"calls": info})
        if j.get("error") == "runtime":
            o = outcome(self.name, "not_judged", "calls.runtime_not_available", source="claimed",
                        evidence={"runtime": c.get("runtime")}, next_step=f"install {RUNTIME_WORDS.get(c.get('runtime'), c.get('runtime'))}")
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, harm=harm, severity="low", confidence="low",
                           summary=f"could not be judged: runtime not available ({j.get('why')})"[:300], extra={"calls": info})
        if j.get("error"):
            o = outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": (j.get("why") or "")[:80]})
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, harm=harm, severity="low", confidence="low",
                           summary=(j.get("why") or "")[:300], extra={"calls": info})
        m, verdict = j["m"], j["verdict"]
        if j.get("how"):
            pr, fix, panel = perrequest.measured(self, ctx, c, j, info)
        else:
            pr, fix, panel = {"client_per_call": self._client_proof, "blocking_in_async": self._block_proof,
                              "no_timeout": self._hang_proof}[sc](ctx, c, m)
        if sc == "client_per_call" and c["call"] in rules.SDK_AS_HTTPX:
            pr["runtime"]["settings"]["replayed as"] = f"the {c['shape']} the SDK builds inside (its own set-up not counted: a lower bound)"
        if sc == "client_per_call" and c["call"] in rules.MAIL:
            imap = c["shape"] == "mail.imap"
            pr["runtime"]["settings"]["replayed as"] = (
                ("the standard library's imaplib: log in, select, fetch one message per item" if imap else
                 "the standard library's smtplib: EHLO, one message per item") + "; no TLS handshake, so a lower bound")
        info.update(panel)
        if sc == "calls_in_loop":
            o = perrequest.loop_outcome(self, ctx, c, m, verdict, info, pr)
        else:
            o = self._outcome(ctx, c, m, verdict, info)
        state = o["state"]
        sev = perrequest.severity(c, info, state)
        return finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, harm=harm, severity=sev,
                       confidence="high" if state in ("fixed", "nothing_to_gain") else "medium",
                       summary=self._summary(c, m, o, info), fix=fix if verdict == "gain" else None, extra={"calls": info})

    @staticmethod
    def _title(c) -> str:
        fn = c.get("function") or c.get("symbol") or "a function"
        if c["scenario"] == "client_per_call":
            if c.get("helper"):
                return f"{c['call']} connection opened per item of a loop in {fn}, through helper {c['helper'].get('name')}"
            if c.get("implicit"):
                return f"{c['call']} in a loop: a new session and connection per item ({fn})"
            return f"{c['call']} built on every call of {fn}"
        if c["scenario"] == "blocking_in_async":
            more = len(c.get("also") or [])
            return f"{c['call']} blocks the event loop inside async {fn}" + (f", through {c['helper']['name']}()" if c.get("helper") else "") + \
                (f" (and {more} more call{'s' if more != 1 else ''} in this file)" if more else "")
        return f"{c['call']} without a timeout in {fn}"

    @staticmethod
    def _small(ctx, c, info) -> dict | None:
        from ...winrules import small_setup
        return small_setup({"per_call": info.get("per_call"), "gate": c.get("gate")}, float(M.settings_of(ctx.settings)["client_matters_ms"]))

    def _outcome(self, ctx, c, m, verdict, info) -> dict:
        sc = c["scenario"]
        if verdict == "differs":
            return outcome(self.name, "blocked", "fix_results_differ")
        if verdict == "shared":
            r = m.get("rtt") or {}
            return outcome(self.name, "nothing_to_gain", "calls.already_shared",
                           evidence={"connections_before": (r.get("before") or {}).get("connections"),
                                     "connections_after": (r.get("after") or {}).get("connections")})
        if verdict == "has_default":
            return outcome(self.name, "nothing_to_gain", "calls.has_default_timeout", evidence={"seconds": (m.get("before") or {}).get("seconds")})
        if verdict != "gain":     # no saving beyond the spread: no problem was measured
            return outcome(self.name, "nothing_to_gain", "already_cheap_measured", evidence={"no_gain_beyond_spread": True})
        g = c.get("gate") or {}
        if sc == "client_per_call":
            saved = (info.get("per_call") or {}).get("saved_ms")
            limit = negligible_ms(ctx.root)
            if isinstance(saved, (int, float)) and saved < limit:
                # verified, and it saves under the one threshold of a Low value fix per call: never Fixed
                return outcome(self.name, "nothing_to_gain", "negligible_gain",
                               evidence={"verified": True, "worth": {"saved_ms": saved, "thresholds": {"negligible_saved_ms": limit},
                                                                     "words": f"saves {saved:.2f} ms per call"}})
            small = self._small(ctx, c, info)
            if small:
                info["per_call"]["floor_ms"] = small["thresholds"]["client_matters_ms"]
                return outcome(self.name, "nothing_to_gain", "negligible_gain", evidence={"verified": True, "worth": small})
        if sc == "no_timeout":
            # a guard: the harness watched it wait, nothing was lost in the measurement. A flag, never a proven fix
            info["gate"] = {**g, "by": "code"}
            own = rules.own_limit(c)
            return precision.timeout_guard(
                outcome(self.name, "not_judged", "calls.own_limit_flag_only" if own else "calls.no_timeout_flag_only",
                        evidence={"gate": g.get("basis", "")[:120], **({"own_limit_s": own[0]} if own else {})}),
                {**info, "stream": c.get("stream")})
        ev = syncinasync.good_practice(c, info) if sc == "blocking_in_async" else None

        def won(gate_words: str) -> dict:
            if ev:      # the gate holds, the duration is a stated one: good practice, never a proven or a possible fix
                return outcome(self.name, "not_judged", "good_practice", evidence={**ev, "gate": gate_words},
                               next_step="move the call off the event loop")
            return outcome(self.name, "fixed", "verified", evidence={"gate": gate_words})
        if g.get("known"):
            info["gate"] = {**g, "by": "code"}
            return won(g.get("basis", "")[:120])
        ans = ctx.answer(self._key(ctx, c))
        if ans is None:
            return outcome(self.name, "not_judged", "not_asked", evidence={"measured": "gain"}, next_step="ask_agent_about_calls")
        cited = self._cited(ctx, ans.get("evidence"))
        if ans.get("answer") is None or not cited:
            info["gate"] = {**g, "by": "agent", "answer": None, "why": (ans.get("why") or "")[:200]}
            return outcome(self.name, "not_judged", "agent_no_answer", source="claimed",
                           evidence={"measured": "gain", "cited": bool(cited)}, next_step="ask_agent_about_calls")
        info["gate"] = {"known": True, "by": "agent", "answer": bool(ans["answer"]), "evidence": cited, "why": (ans.get("why") or "")[:200],
                        "basis": f"agent, citing {cited}"}
        if ans["answer"]:
            return won(f"agent: {cited}")
        code = "calls.runs_once" if sc == "client_per_call" else "calls.loop_not_shared"
        return outcome(self.name, "nothing_to_gain", code, source="claimed", evidence={"cited": cited})

    # --- proofs ------------------------------------------------------------------------------------------------------------
    def _client_proof(self, ctx, c, m):
        r, lb = m.get("rtt") or {}, m.get("loopback") or {}
        b, a = r.get("before") or {}, r.get("after") or {}
        n = m.get("calls")
        ms = [kmeasure("connections_opened", "count", b.get("connections"), a.get("connections"), of=n, runs=b.get("runs")),
              kmeasure("time_per_call", "ms", b.get("ms"), a.get("ms"), spread_before=b.get("spread"), spread_after=a.get("spread"), runs=b.get("runs"))]
        if m.get("tls"):
            ms.insert(1, kmeasure("tls_handshakes", "count", b.get("tls_handshakes"), a.get("tls_handshakes"), of=n, runs=b.get("runs")))
        if lb:
            lbb, lba = lb.get("before") or {}, lb.get("after") or {}
            ms.append(kmeasure("time_per_call_loopback", "ms", lbb.get("ms"), lba.get("ms"), spread_before=lbb.get("spread"),
                               spread_after=lba.get("spread"), runs=lbb.get("runs"), verdict=False))
        pr = proof(source="sandbox", measures=ms,
                   same=sameness("same_output", bool(r.get("same")), compared=n, basis=f"{n} response bodies hashed, as written and with one client"),
                   runtime={"engine": m.get("runtime") or RUNTIME_WORDS.get(c.get("runtime")), "version": "",
                            "settings": {"round trip": f"{m.get('rtt_ms'):g} ms (simulated)", "TLS": "yes, stand-in certificate" if m.get("tls") else "no",
                                         **({"not replayed": ", ".join(m["not_replayed"])[:80]} if m.get("not_replayed") else {})}},
                   scale={"name": "calls", "unit": "calls", "points": [n], "at": n},
                   inputs={"family": "stand-in server on loopback", "typical": f"{m.get('rtt_ms'):g} ms round trip"})
        fix = {"change": "reuse_client", "before": c.get("code") or c["call"], "after": reuse_text(c, m)}
        saved = round((b.get("ms") or 0) - (a.get("ms") or 0), 2)
        panel = {"conns": {"before": b.get("connections"), "after": a.get("connections"), "calls": n},
                 "handshakes": {"before": b.get("tls_handshakes"), "after": a.get("tls_handshakes")} if m.get("tls") else None,
                 "per_call": {"before": b.get("ms"), "after": a.get("ms"), "saved_ms": saved, "rtt_ms": m.get("rtt_ms"),
                              "loopback_before": (lb.get("before") or {}).get("ms"), "loopback_after": (lb.get("after") or {}).get("ms")},
                 "runtime_label": m.get("runtime"), "kwargs": m.get("kwargs"), "not_replayed": m.get("not_replayed")}
        return pr, fix, panel

    def _block_proof(self, ctx, c, m):
        b, a = m.get("before") or {}, m.get("after") or {}
        ms = [kmeasure("loop_stall_ms", "ms", b.get("stall_ms"), a.get("stall_ms"), spread_before=b.get("stall_spread"),
                       spread_after=a.get("stall_spread"), runs=m.get("runs")),
              kmeasure("handlers_wall_ms", "ms", b.get("wall_ms"), a.get("wall_ms"), spread_before=b.get("wall_spread"),
                       spread_after=a.get("wall_spread"), runs=m.get("runs"), verdict=False)]
        as_http = {"replayed as": f"a blocking {c['replay_as']} (the HTTP call this client makes inside)"} if c.get("replay_as") else {}
        dur = f"{m['sleep_s'] * 1000:g} ms (the literal)" if m.get("sleep_s") else \
            (f"{m.get('iterations')} iterations (the literal)" if m.get("iterations") else f"{m.get('call_ms'):g} ms (stated)")
        pr = proof(source="sandbox", measures=ms,
                   same=sameness("same_output", bool(m.get("same")), compared=m.get("handlers"), basis=f"{m.get('handlers')} handlers' results hashed"),
                   runtime={"engine": m.get("runtime") or RUNTIME_WORDS.get(c.get("runtime")), "version": "",
                            "settings": {"call duration": dur, "heartbeat": f"{m.get('heartbeat_ms'):g} ms", **as_http}},
                   schedule={"handlers": m.get("handlers"), "call_ms": m.get("call_ms"), "heartbeat_ms": m.get("heartbeat_ms")},
                   inputs={"family": blocking_stand_in(c), "typical": dur})
        fix = {"change": "off_the_loop", "before": c.get("code") or c["call"], "after": unblock_text(c)}
        panel = {"stall": {"before": b.get("stall_ms"), "after": a.get("stall_ms")}, "wall": {"before": b.get("wall_ms"), "after": a.get("wall_ms")},
                 "handlers": m.get("handlers"), "call_ms": (m["sleep_s"] * 1000 if m.get("sleep_s") else m.get("call_ms")),
                 "heartbeat_ms": m.get("heartbeat_ms"), "timeline": {"before": b.get("timeline"), "after": a.get("timeline")},
                 "duration": "literal" if m.get("sleep_s") or m.get("iterations") else "stated",
                 "runtime_label": m.get("runtime"), "stand_in": blocking_stand_in(c)}
        return pr, fix, panel

    def _hang_proof(self, ctx, c, m):
        b, a = m.get("before") or {}, m.get("after") or {}
        ms = [kmeasure("returned_by_deadline", "runs", b.get("returned"), a.get("returned"), better="higher", of=b.get("of")),
              kmeasure("seconds_until_return", "s", b.get("seconds"), a.get("seconds"), spread_before=b.get("spread"), spread_after=a.get("spread"),
                       runs=m.get("runs"), verdict=False)]
        pr = proof(source="sandbox", measures=ms,
                   same=sameness("same_output", None, basis="no output to compare: the call's behaviour is the result"),
                   runtime={"engine": m.get("runtime") or RUNTIME_WORDS.get(c.get("runtime")), "version": "",
                            "settings": {"deadline": f"{m.get('deadline_s'):g} s", "timeout in the fix": f"{m.get('fix_timeout_s'):g} s"}},
                   schedule={"deadline_s": m.get("deadline_s"), "fix_timeout_s": m.get("fix_timeout_s")},
                   inputs={"family": "a stand-in that accepts the connection and never answers"})
        fix = {"change": "add_timeout", "before": c.get("code") or c["call"], "after": timeout_text(c, m)}
        own = rules.own_limit(c)
        panel = {"deadline_s": m.get("deadline_s"), "fix_timeout_s": m.get("fix_timeout_s"), **({"own_limit_s": own[0]} if own else {}),
                 **({"stream": True} if c.get("stream") else {}),
                 "before": {"returned": bool(b.get("returned")), "seconds": b.get("seconds"), "error": b.get("error")},
                 "after": {"returned": bool(a.get("returned")), "seconds": a.get("seconds"), "error": a.get("error")},
                 "runtime_label": m.get("runtime")}
        return pr, fix, panel

    @staticmethod
    def _summary(c, m, o, info) -> str:
        sc = c["scenario"]
        if sc == "calls_in_loop" or (info.get("per_call") and not info.get("conns")) or c.get("call") in rules.DB_POOL_CALLS:
            if sc == "calls_in_loop":
                return perrequest.summary(c, info)
            pc = info.get("per_call") or {}
            what = perrequest.DB_WORDS if c.get("call") in rules.DB_POOL_CALLS else "the client built on every call"
            return (f"{what}: {pc.get('before') or 0:.2f} -> {pc.get('after') or 0:.2f} ms per call. "
                    f"{(info.get('gate') or {}).get('basis', '')}")[:300]
        if sc == "client_per_call":
            cn, pc = info.get("conns") or {}, info.get("per_call") or {}
            small = ((o.get("evidence") or {}).get("worth") or {}).get("words") if o.get("reason") == "negligible_gain" else ""
            if small and "client_matters_ms" in ((o["evidence"]["worth"]).get("thresholds") or {}):
                return f"{small[0].upper()}{small[1:]}. {(info.get('gate') or {}).get('basis', '')}"[:300]
            return (f"{cn.get('calls')} calls opened {cn.get('before'):g} connections as written, {cn.get('after'):g} with one client; "
                    f"{pc.get('before'):.1f} -> {pc.get('after'):.1f} ms per call at {pc.get('rtt_ms'):g} ms round trip. "
                    f"{(info.get('gate') or {}).get('basis', '')}")[:300] if cn.get("before") is not None and pc.get("before") else ""
        if sc == "blocking_in_async":
            s = info.get("stall") or {}
            if c.get("reached") and s.get("before") is not None:
                return (f"The event loop waits while this runs; other requests wait too: {c['reached']['words']}. Replayed with "
                        f"{info.get('handlers')} handlers: stalled {s.get('before'):.0f} ms as written, {s.get('after'):.1f} ms off the loop.")[:300]
            return (f"{info.get('handlers')} concurrent handlers: the event loop stalled {s.get('before'):.0f} ms as written, {s.get('after'):.1f} ms off the loop. "
                    f"{(info.get('gate') or {}).get('basis', '')}")[:300] if s.get("before") is not None else ""
        b, a = info.get("before") or {}, info.get("after") or {}
        own = rules.own_limit(c)
        before = f"returned after {b.get('seconds'):.1f} s" if b.get("returned") else f"still waiting at {info.get('deadline_s'):g} s"
        if own and not b.get("returned"):
            before += f", where the harness stops watching ({own[1]}, not measured)"
        after = f"{a.get('error') or 'returned'} at {a.get('seconds'):.1f} s" if a.get("returned") else "still waiting"
        body = " The body is a file or a stream: a total timeout would cut it, so bound the wait for the headers or size the limit for the largest body." \
            if c.get("stream") else ""
        return (f"No timeout: could wait up to {'the runtime' + chr(39) + 's limit' if own else 'forever'}. Against an upstream that never answers: "
                f"as written {before}; with a {info.get('fix_timeout_s'):g} s timeout {after}. A guard, not a measured loss.{body}")[:400]

    # --- report and hand-off -------------------------------------------------------------------------------------------------
    def report_html(self, ctx, found):
        from ...report import e
        rows = []
        for f in found:
            o, p, cl = f.get("outcome") or {}, f.get("proof") or {}, f.get("calls") or {}
            first = (p.get("measures") or [{}])[0]
            rows.append(f"<tr><td>{e(f.get('finding'))}</td><td>{e(cl.get('scenario'))}</td><td>{e((f.get('site') or {}).get('file'))}:"
                        f"{e((f.get('site') or {}).get('line'))}</td><td>{e(f.get('title'))}</td><td>{e(o.get('state'))} ({e(o.get('reason'))})</td>"
                        f"<td>{e(first.get('name', ''))} {e(first.get('before', ''))} → {e(first.get('after', ''))}</td></tr>")
        return ("<h2>Outbound calls</h2><p class=muted>Call shapes replayed by CodeCop's own harness against a stand-in server on "
                "loopback; counts (connections, handshakes, event-loop stalls, the deadline) decide.</p><table><tr><th>finding</th>"
                f"<th>scenario</th><th>where</th><th>what</th><th>state</th><th>verdict measure</th></tr>{''.join(rows)}</table>")

    def handoff(self, f):
        text = handoff_text(f)
        cl = f.get("calls") or {}
        add = [f"Scenario: {str(cl.get('scenario') or '').replace('_', ' ')}; call `{cl.get('call')}` ({cl.get('runtime_label') or cl.get('runtime')})"]
        g = cl.get("gate") or {}
        if g.get("basis"):
            add.append(f"Why it matters here: {g['basis']}")
        if cl.get("scenario") == "client_per_call":
            add.append("Fix: build the client once (module level, the app's lifespan or a dependency), pass it in, close it at shutdown. "
                       "Per-call settings (headers, auth) go on each request, not on the client.")
        elif cl.get("scenario") == "blocking_in_async":
            add.append("Fix: move the call off the event loop (asyncio.to_thread / the library's async API; Node: the async form). "
                       "Python's default thread pool runs min(32, CPUs + 4) calls at once.")
        elif cl.get("scenario") == "calls_in_loop":
            add += perrequest.handoff_lines(cl)
        else:
            add.append("Fix: set a timeout on the call or the client; the value is yours to choose (from the upstream's p99 when known). "
                       "Where the body is a file or a stream, bound the wait for the headers, not the whole transfer.")
            add += [f"Site: {s.get('file')}:{s.get('line')} in {s.get('function') or '?'}" for s in (cl.get("sites") or [])[:40] if s.get("file")]
        lines = text.split("\n")
        return "\n".join(lines[:3] + add + lines[3:])

    def doctor(self) -> list:
        from .harness import doctor
        return doctor()

    def _save(self, ctx, name, doc):
        try:
            p = Path(ctx.out_dir) / "kinds" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(doc, indent=1))
        except OSError:
            pass


def _purpose_notes(ctx) -> dict:
    """{'file#function' or 'file': (words, note id)}: active decision or ruled-out learnings about a symbol or a file that say
    its client is built per call on purpose (the capture rule's own template, or a person's note saying so)."""
    try:
        from ... import learnings as L
        entries = L.Store(Path(ctx.root), Path(ctx.out_dir)).entries()
    except Exception:       # noqa: BLE001 -- no store: no notes
        return {}
    out = {}
    for e in entries:
        if e.get("status", "active") != "active" or e.get("kind") not in ("decision", "ruled_out"):
            continue
        text = f"{e.get('title') or ''} {e.get('text') or ''}"
        if not (extract.PURPOSE.search(text) or extract.PER_CALL_WORDS.search(text)):
            continue
        for a in e.get("about") or []:
            a = str(a)
            if a.startswith("symbol:"):
                out[a[len("symbol:"):]] = (text.strip()[:200], str(e.get("id") or ""))
            elif a.startswith("file:"):
                out[a[len("file:"):]] = (text.strip()[:200], str(e.get("id") or ""))
    return out


def group_per_function(found: list[dict]) -> list[dict]:
    """One finding per function: sites of the same scenario in the same function with the same outcome (a function's
    branches that each build the same client) become one finding with the sites listed (`calls.sites`)."""
    out, by = [], {}
    for f in found:
        cl, o, site = f.get("calls") or {}, f.get("outcome") or {}, f.get("site") or {}
        fn = cl.get("function") or ""
        key = (cl.get("scenario"), site.get("file"), fn, o.get("state"), o.get("reason")) if fn and fn != "an inline handler" else None
        if key is None or key not in by:
            if key is not None:
                by[key] = f
            out.append(f)
            continue
        first = by[key]
        sites = first["calls"].setdefault("sites", [{"line": first["site"].get("line"), "code": first["calls"].get("code")}])
        sites.append({"line": site.get("line"), "code": cl.get("code")})
    for f in out:
        n = len((f.get("calls") or {}).get("sites") or [])
        if n > 1:
            lines = ", ".join(str(s["line"]) for s in f["calls"]["sites"])
            f["title"] = f"{f['title']} ({n} sites)"[:200]
            f["summary"] = f"{n} sites in this function (lines {lines}). {f.get('summary') or ''}"[:300]
    return out


def group_guards(found: list[dict]) -> list[dict]:
    """One flag per idiom: every call of the same library left without a timeout in the repository is one finding with its
    sites listed (`calls.sites`: file, line, function), not one finding per call."""
    out, by = [], {}
    for f in found:
        cl, o = f.get("calls") or {}, f.get("outcome") or {}
        if cl.get("scenario") != "no_timeout" or o.get("reason") not in ("calls.no_timeout_flag_only", "calls.own_limit_flag_only"):
            out.append(f)
            continue
        key = (cl.get("call"), cl.get("runtime"))
        mine = [{"file": (f.get("site") or {}).get("file"), "line": s.get("line"), "function": cl.get("function"), "code": s.get("code"),
                 **({"stream": True} if cl.get("stream") else {})}
                for s in (cl.get("sites") or [{"line": (f.get("site") or {}).get("line"), "code": cl.get("code")}])]
        if key not in by:
            by[key] = f
            cl["sites"] = mine
            f["title"] = f"{cl.get('call')} without a timeout"
            out.append(f)
        else:
            by[key]["calls"]["sites"] += mine
    for f in by.values():
        sites = f["calls"]["sites"]
        files = sorted({s["file"] for s in sites if s.get("file")})
        if len(sites) > 1:
            f["title"] = f"{f['title']} ({len(sites)} sites in {len(files)} file{'' if len(files) == 1 else 's'})"[:200]
            first = "; ".join(f"{s['file']}:{s['line']}" for s in sites[:3])
            f["summary"] = (f"{len(sites)} calls without a timeout ({first}{' ...' if len(sites) > 3 else ''}). "
                            + str(f.get("summary") or "").replace(f"{len(sites)} sites in this function", "").lstrip(" (lines0123456789,).")).strip()[:400]
        else:
            f["title"] = f"{f['title']} in {f['calls'].get('function') or 'a function'}"[:200]
    return out


def blocking_stand_in(c) -> str:
    call = c.get("call") or ""
    if call == "std::process::Command.output":
        return "a stand-in child process, `sleep` (the repository's command is never run)"
    if call.startswith("blocking I/O"):
        return "an HttpURLConnection call to the stand-in server answering after the stated time"
    if call.startswith(("subprocess.", "os.system", "exec", "spawn")):
        return "a stand-in child process (the repository's command is never run)"
    if call.startswith(("requests.", "httpx.", "urllib.")) or c.get("replay_as"):
        return "the stand-in server answering after the stated time"
    if call in ("pbkdf2Sync", "scryptSync"):
        return "the same key derivation with the call's literal parameters"
    return "the call itself"


def reuse_text(c, m) -> str:
    call = c["call"]
    if call in rules.MAIL and c.get("helper"):
        return (f"# before the loop: open the connection once ({'connect, log in, select' if c.get('shape') == 'mail.imap' else 'connect, EHLO'})\n"
                f"# in the loop: {c['helper'].get('name')} takes that connection for each item\n# after the loop: close it once")
    if c.get("implicit"):
        return f"with requests.Session() as s:   # once, outside the loop\n    ...s.{c.get('verb') or 'get'}(...)   # inside the loop"
    rt = c.get("runtime")
    if rt == "python":
        kw = ", ".join(f"{k}={v!r}" for k, v in (c.get("kwargs") or {}).items())
        return (f"# once, at start-up (module level, the app's lifespan or a dependency):\nclient = {call}({kw})\n"
                f"# in {c.get('function') or 'the function'}: use `client`; close it at shutdown")
    if rt == "node":
        if call == "axios.create":
            return f"// once, at module load:\nconst api = axios.create({{ /* same options */ }});\n// in {c.get('function') or 'the handler'}: use `api`"
        if call == "ioredis":
            return f"// once, at module load:\nconst redis = new Redis(/* same options */);\n// in {c.get('function') or 'the handler'}: use `redis`"
        return f"// once, at module load:\nconst agent = new {call}({{ keepAlive: true }});\n// in {c.get('function') or 'the handler'}: pass `agent`"
    if rt == "rust":
        if call == "redis::Client":
            return ("// once, at start-up: a pooled or multiplexed connection kept in the app state\n"
                    "let conn = redis::Client::open(url)?.get_multiplexed_async_connection().await?;\n"
                    f"// in {c.get('function') or 'the function'}: clone `conn`")
        return ("// once, at start-up (app state, a OnceLock or an Arc in the handler's state):\n"
                "static CLIENT: std::sync::LazyLock<reqwest::Client> = std::sync::LazyLock::new(reqwest::Client::new);\n"
                f"// in {c.get('function') or 'the function'}: CLIENT.get(url) (reqwest::Client is an Arc inside: clone it freely)")
    if rt == "java":
        return ("// once: a field or a bean (java.net.http.HttpClient is thread-safe)\n"
                "private static final HttpClient CLIENT = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5)).build();\n"
                f"// in {c.get('function') or 'the method'}: CLIENT.send(...)")
    return (f"// once, at start-up:\nvar client = &http.Client{{Transport: &http.Transport{{ /* same fields */ }}}}\n"
            f"// in {c.get('function') or 'the function'}: use `client`")


def unblock_text(c) -> str:
    call, rt = c["call"], c.get("runtime")
    if (c.get("reached") or {}).get("fix"):
        return c["reached"]["fix"]
    if rt == "python":
        if call == "time.sleep":
            return "await asyncio.sleep(...)"
        if call.startswith("subprocess.") or call == "os.system":
            return f"await asyncio.to_thread({call}, ...)   # or asyncio.create_subprocess_exec(...)"
        if call.startswith("requests.") or call.startswith("httpx."):
            return f"await asyncio.to_thread({call}, ...)   # or the same request on a shared httpx.AsyncClient"
        if call.startswith(("openai.", "anthropic.")):
            return "await the same method on the SDK's async client (AsyncOpenAI / AsyncAnthropic), or asyncio.to_thread(<the call>)"
        if c.get("replay_as"):
            return "await asyncio.to_thread(<the call>)   # or the library's async client"
        return f"await asyncio.to_thread({call}, ...)"
    if rt == "rust":
        if call == "std::thread::sleep":
            return "tokio::time::sleep(d).await;"
        return "tokio::task::spawn_blocking(move || std::process::Command::new(..).output()).await?   // or tokio::process::Command"
    if rt == "java":
        return "CompletableFuture.supplyAsync(task, ioExecutor)   // an executor sized for blocking work, not the common pool"
    if call in ("pbkdf2Sync", "scryptSync"):
        base = call[:-4]
        return f"await util.promisify(crypto.{base})(...)"
    return "await util.promisify(child_process.execFile)(...)   // or exec / spawn with a callback"


def timeout_text(c, m) -> str:
    code, call, rt = c.get("code") or c["call"], c["call"], c.get("runtime")
    fix = m.get("fix_timeout_s") or 3
    if rt == "python":
        if code.rstrip().endswith(")"):
            return code.rstrip()[:-1].rstrip() + f", timeout={fix:g})   # seconds; choose from the upstream's p99"
        return f"{call}(..., timeout={fix:g})"
    if rt == "rust":
        if call == "reqwest::get":
            return f"CLIENT.get(url).timeout(Duration::from_secs({fix:g})).send().await   // a shared client with a timeout"
        return f"reqwest::Client::builder().timeout(Duration::from_secs({fix:g})).build()?"
    if rt == "java":
        if call == "HttpURLConnection":
            return f"conn.setConnectTimeout({int(fix * 1000)}); conn.setReadTimeout({int(fix * 1000)});"
        return f"HttpRequest.newBuilder(uri).timeout(Duration.ofSeconds({fix:g}))   // .build()"
    if rt == "node":
        if call == "axios":
            return f"axios.get(url, {{ timeout: {int(fix * 1000)} }})   // or axios.create({{ timeout }}) once"
        if call == "fetch" and c.get("stream"):
            return ("// the body is a file or a stream: AbortSignal.timeout() would also cut it.\n"
                    "const ctl = new AbortController();\nconst t = setTimeout(() => ctl.abort(), HEADERS_MS);   // bounds the wait for the headers\n"
                    "const res = await fetch(url, { ...options, signal: ctl.signal });\nclearTimeout(t);   // the body then streams at its own pace")
        if call == "fetch":
            return f"fetch(url, {{ ...options, signal: AbortSignal.timeout(MS) }})   // MS: from the upstream's slowest normal answer"
        return f"{call}(url, {{ timeout: {int(fix * 1000)} }}, cb).on('timeout', function () {{ this.destroy() }})"
    if call == "http.Client{}":
        return f"&http.Client{{Timeout: {fix:g} * time.Second /* , same fields */}}"
    return f"client := &http.Client{{Timeout: {fix:g} * time.Second}}   // once\nclient.{call.split('.')[-1]}(...)"


def prompt_for(cands: list[dict]) -> str:
    parts = ["You check facts the code shows about outbound calls CodeCop found and measured (read the files; do not run anything). "
             "Each item asks one question. Answer `answer` true, false or null, and `evidence` as `path:line` of the line that "
             "shows it (the caller, the loop, the route, the scheduler, the worker set-up, or the start-up code). An answer without "
             "a `path:line` that exists is ignored. Say null when you cannot tell from the code. Never open `.env` files or "
             "anything under an `envs/` directory.", ""]
    for c in cands:
        where = f"{c.get('file')}:{c.get('line')} in `{c.get('function') or c.get('symbol') or '?'}`"
        if c["scenario"] == "client_per_call":
            parts.append(f"- id {c['id']}: {where} builds `{c['call']}` on every call. Does this function run many times while the process "
                         f"lives (per request, per message or job, per item, on a schedule)? false if it runs once (start-up, a one-off "
                         f"command). Code: `{(c.get('code') or '')[:160]}`")
        else:
            parts.append(f"- id {c['id']}: {where} calls `{c['call']}` (blocking) inside an async function. While it waits, can other work run "
                         f"on the same event loop (other requests of a server, other messages or activities of a worker, other tasks "
                         f"gathered together)? false if the loop runs only this task (a script's asyncio.run(main())). "
                         f"Code: `{(c.get('code') or '')[:160]}`")
    return "\n".join(parts)


__all__ = ["Calls", "SCENARIOS"]


def measurable(c: dict) -> bool:
    """A loop or blocking-call candidate this kind replays on its stand-in: a measured finding, which beats the llm kind's
    flag for the same line (the llm kind leaves such lines to this kind)."""
    if c.get("on_purpose") or not c.get("replay"):
        return False
    return c.get("scenario") == "blocking_in_async" or (c.get("scenario") == "calls_in_loop" and bool(c.get("independent")))


def measured_lines(root, sites: list[dict], max_hops: int) -> set:
    """(file, line) of every loop and blocking-call candidate this kind will measure: the call and, for a loop, its line."""
    cands, _ = rules.classify(sites, max_hops, root)
    out = set()
    for c in cands:
        if c.get("scenario") in ("calls_in_loop", "blocking_in_async") and measurable(c):
            out.add((c.get("file"), int(c.get("line") or 0)))
            if c.get("loop_line"):
                out.add((c.get("file"), int(c.get("loop_line") or 0)))
    return out


def _llm_loop_claims(ctx, cands: list[dict]) -> set:
    """Ids of `calls_in_loop` and `blocking_in_async` candidates at a line the llm kind reports in this scan with its loop
    and async rules (kinds/llm/batching.py): a model request in a loop, or a blocking model client in async code. Only
    the ones this kind cannot measure: a measured candidate stays here and the llm kind skips its line."""
    mine = [c for c in cands if c.get("scenario") in ("calls_in_loop", "blocking_in_async") and not measurable(c)]
    llm_sites = [s for s in (((ctx.inventory or {}).get("kinds") or {}).get("llm") or {}).get("sites") or [] if isinstance(s, dict)]
    if not mine or not llm_sites or ctx.root is None:
        return set()
    try:
        from ..llm import batching as BT
        lines = BT.claimed_lines(Path(ctx.root), llm_sites, {})
    except Exception:       # noqa: BLE001 -- the llm kind not loadable: both report
        return set()
    return {c.get("id") for c in mine if (c.get("file"), int(c.get("line") or 0)) in lines
            or (c.get("scenario") == "calls_in_loop" and (c.get("file"), int(c.get("loop_line") or 0)) in lines)}


def _llm_claims(ctx, cands: list[dict]) -> set:
    """Ids of `no_timeout` candidates the llm kind reports in this scan: a raw HTTP request to a model API that the llm kind
    found within a few lines, judges (not set aside) and reads as having no timeout. One request, one finding."""
    nt = [c for c in cands if c.get("scenario") == "no_timeout"]
    llm_sites = [s for s in (((ctx.inventory or {}).get("kinds") or {}).get("llm") or {}).get("sites") or []
                 if isinstance(s, dict) and s.get("api") != "prompt" and s.get("how") == "http"]
    if not nt or not llm_sites or ctx.root is None:
        return set()
    try:
        from ..llm import DEFAULTS, set_aside, timeouts as TO
        rd = TO.Reader(Path(ctx.root), dict(DEFAULTS))
    except Exception:       # noqa: BLE001 -- the llm kind not loadable: both report
        return set()
    # the llm kind's reading of each raw request: the send's file and the span of its function, when it reads no timeout
    spans = []
    for s in llm_sites:
        if set_aside(s, Path(ctx.root)) or TO.TESTISH.search(str(s.get("file") or "")):
            continue
        try:
            cl = rd.client(s)
        except Exception:       # noqa: BLE001
            continue
        if cl.get("not_read") or cl.get("value_unknown") or cl.get("timeout_unknown") or cl.get("has_timeout"):
            continue
        f, line = cl.get("file") or s.get("file"), int(cl.get("line") or s.get("line") or 0)
        try:
            ls = TO._lines(Path(ctx.root), f)
            fn = TO._func(ls, line - 1, TO.F._lang({**s, "file": f}))
        except Exception:       # noqa: BLE001
            fn = None
        spans.append((f, (fn[0] + 1, fn[1] + 1) if fn else (line - 3, line + 3)))
    out = set()
    for c in nt:
        cl_line = int(c.get("line") or 0)
        if any(c.get("file") == f and a <= cl_line <= b for f, (a, b) in spans):
            out.add(c.get("id"))       # the client built (or the request sent) in the function that sends the model request
    return out
