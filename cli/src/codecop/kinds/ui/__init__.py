"""The ui kind: the frontend part (docs/internal/frontend-part.md). Deterministic: the inventory of interactive elements
(inventory.py), the product profile (profile.py), the order of findings (rank.py) and coverage per element (states.py).
Then (flow.py, review.py): the render profile (stored, else built by the agent), the generic checks in the render
sandbox at the widths and themes the profile allows, the agent review of each element in scope (a PR check: every changed
element; a full scan: ranked by risk within the budget), a probe per prediction, and findings: only a shown problem is
one that blocks; a prediction no probe showed is "not proven". Off unless named (`--parts frontend`, `--only ui`).

Files it writes under <out>/ui/ (docs/internal/frontend-part.md "Contracts"): inventory.json (the elements in scope, the
mode, the files not read), profile.json (the product profile and the checks it turns off; a stored profile there, written
by the runner, keeps its user fields), coverage.json (one state per element and the counts).
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import Kind, register
from . import flow, inventory as inv, profile as prof, rank as rank_mod, review as rv, risk as risk_mod, states

INVENTORY_FILE = "inventory.json"
SITE_KEYS = ("id", "file", "line", "end", "tag", "kind", "label", "component", "route", "element", "uses", "target", "evidence",
             "not_reviewed", "grouped", "places")


@register
class UiKind(Kind):
    name = "ui"
    label = "Frontend"
    one = "frontend issue"
    prefix = "U"
    sameness = "same_output"
    default_on = False
    items_per_call = 8
    harm_is_bug = True
    harm_words = {"correctness": "frontend bugs shown in the render sandbox (screenshot and probe)"}
    cost_per_item_usd = (0.015, 0.06)       # the review of one element (about $0.01 seen) and its share of the probes
    own_review = True                       # a shown problem was shown by its probe: no code-reading set-aside
    scoped_sites = True                     # a PR check counts the changed elements (and their users), as coverage does
    unit = "element"
    reasons = {
        "ui.shown": ("blocked", "Shown in the render sandbox: screenshot and probe"),
        "ui.shown_on_base": ("blocked", "Shown, also on the base commit: there before this change"),
        "ui.not_proven": ("not_judged", "Predicted, not shown"),
        "ui.checked_fine": ("nothing_to_gain", "Rendered and checked: fine"),
        "ui.not_applicable_by_profile": ("not_judged", "Check not run: does not apply to this product (profile)"),
        **{k: ("not_judged", v) for k, v in states.REASON_WORDS.items()},
    }

    def discover(self, ctx):
        """Every interactive element of the repository (the full inventory): the denominator of a full scan, and the
        usage counts (reach) a changed scope needs."""
        res = inv.full(inv.Source(ctx.root))
        self._last = {"files_read": res["files_read"], "files_skipped": res["files_skipped"]}
        out = []
        for r in res["elements"]:
            site = {k: r.get(k) for k in SITE_KEYS if r.get(k) not in (None, "", [])}
            site["language"] = "vue" if r["file"].endswith(".vue") else "svelte" if r["file"].endswith(".svelte") else "tsx"
            site["symbol"] = r.get("component") or ""
            site["text"] = r["element"]
            out.append(site)
        return out

    def rules(self, ctx, sites):
        """The scope (all elements, or those a --changed-since change touches), the product profile, and one coverage
        state per element. Stage 1 asks nothing and files nothing: the candidates are the elements in scope."""
        root = Path(ctx.root)
        source = inv.Source(root)
        mode, elements, unread = "full", list(sites), dict(getattr(self, "_last", {}).get("files_skipped") or {})
        from ... import changed as changed_mod
        scope = changed_mod.ACTIVE
        if isinstance(scope, dict) and scope.get("mode") == "changed_since":
            try:
                _, lines = changed_mod.changed_lines(root, scope["ref"])
                res = inv.changed(source, inv.touched_from_ranges(lines))
                by_id = {s.get("id"): s for s in sites}
                elements = [{**{k: r.get(k) for k in SITE_KEYS if r.get(k) not in (None, "", [])},
                             "uses": (by_id.get(r["id"]) or {}).get("uses", r.get("uses", 0)), "change": r.get("change"),
                             "why": r.get("why")} for r in res["elements"]]
                mode, unread = "changed", res["files_skipped"]
            except Exception as e:      # noqa: BLE001 -- the full list stands, and the log says why
                ctx.say(f"ui: the changed scope could not be read ({type(e).__name__}: {e}); listing every element")
        unread = {k: v for k, v in unread.items() if k not in ("tests",)}
        user = (ctx.settings or {}).get("profile")
        stored = {**(prof.read(ctx.out_dir) or {}), **({"plain": user} if isinstance(user, dict) else {})}
        profile = prof.build(root, stored, source, ctx.settings)
        rows = states.element_states(elements)
        summ = states.summary(mode, elements, rows, unread, profile)
        try:
            prof.write(ctx.out_dir, profile)
            if str(ctx.out_dir) not in getattr(self, "_verified", set()):   # the run's top-up calls rules again after verify
                states.write(ctx.out_dir, summ)
            p = Path(ctx.out_dir) / prof.DIR / INVENTORY_FILE
            p.write_text(json.dumps({"schema_version": 1, "mode": mode, "elements": elements, "files_not_read": unread},
                                    indent=1, ensure_ascii=False))
        except OSError as e:
            ctx.say(f"ui: could not write its files ({e})")
        self._scope = {str(ctx.out_dir): {"mode": mode, "unread": unread, "profile": profile,
                                          "ref": (scope or {}).get("base") or (scope or {}).get("ref") if isinstance(scope, dict) else ""}}
        return [{**e, "ask": not e.get("not_reviewed")} for e in elements]

    # --- the agent: review and prove ------------------------------------------------------------------------------------
    def _risk(self, c: dict, by_file: dict | None = None) -> float:
        """Reach x change x leaf, times the file's likely harm (risk.files: editable controls that transform values, save
        paths, how many changed controls) so a budget that cannot take every element reaches the riskiest files first."""
        reach, _ = rank_mod.reach_of(c)
        leaf = 1.0 if c.get("kind") != "container" else 0.6
        harm = ((by_file or {}).get(str(c.get("file") or "")) or {}).get("score", 1.0)
        return round((3.0 if c.get("change") else 1.0) * reach * leaf * harm, 3)

    def questions(self, ctx, cands):
        """One budget item per element in scope without a stored answer: a PR check asks every changed element (the same
        high score), a full scan ranks them by reach (main navigation, shared components first)."""
        out = []
        sc = (getattr(self, "_scope", {}) or {}).get(str(ctx.out_dir)) or {}
        widths, themes = flow.variants(sc.get("profile"))
        from ...uirender import profile as rprof
        stored = rprof.load(ctx.out_dir)
        # a missing probe is worth a call only when one can run: no stored render profile yet (the run builds it), or one
        # that renders; a repository whose install failed gets no probe, and a top-up would buy nothing
        can_probe = not (isinstance(stored, dict) and flow.cannot_render(stored))
        # the render profile is its own step: an element it must be built or extended for is queued even when its review
        # and probes replay from storage (else a stored empty or partial profile is never repaired on a replay)
        st = flow.settings_of(ctx.settings)
        by_file = risk_mod.files(ctx.root, [c for c in cands if c.get("ask")])
        todo, focus = flow.profile_todo(ctx, sorted((c for c in cands if c.get("ask")), key=lambda c: -self._risk(c, by_file)), st) \
            if not ctx.no_agent else ("", [])
        for_profile = {c["id"] for c in focus} if todo else set()
        for c in cands:
            if not c.get("ask"):
                continue
            if c["id"] in for_profile:
                out.append(ctx.item(c["id"], label=str(c.get("element") or c["id"])[:120], file=c.get("file") or "",
                                    line=c.get("line") or 0, score=self._risk(c, by_file), why=f"render profile ({todo})"))
                continue
            k = ctx.answer_key(f"{c['id']}|{rv.file_sha(ctx.root, c.get('file') or '')}", prompt_version=rv.PROMPT_VERSION)
            got = ctx.answer(k)
            # a stored review whose predictions have no stored probe still needs the agent (the probe step), else a run
            # that replays the review (a rerun, a top-up) never proves what it predicted
            if got is not None and not (can_probe and any(flow.allowed(p, widths, themes) and ctx.answer(rv.prediction_key(ctx, c, p)) is None
                                                          for p in (got.get("problems") or []) if got.get("verdict") == "problem")):
                continue
            out.append(ctx.item(c["id"], label=str(c.get("element") or c["id"])[:120], file=c.get("file") or "",
                                line=c.get("line") or 0, score=self._risk(c, by_file), why=c.get("why") or c.get("change") or "full scan"))
        return out

    def ask(self, ctx, cands, runner):
        """The render profile (built when none is stored), the generic render, the review of the chosen elements, and a
        probe per prediction run in the render container. What it gets is kept for verify (same run)."""
        st = flow.settings_of(ctx.settings)
        sc = (getattr(self, "_scope", {}) or {}).get(str(ctx.out_dir)) or {}
        product = sc.get("profile")
        by_file = risk_mod.files(ctx.root, cands)
        cands = sorted(cands, key=lambda c: -self._risk(c, by_file))
        done = {"asked": {c["id"] for c in cands}, "stopped": ""}
        self._done = {str(ctx.out_dir): done}
        try:
            profile, last = flow.render_profile(ctx, runner, cands, product, st, ctx.say)
            done["profile"] = profile
            if profile is not None:
                done["render"] = last or flow.generic(ctx, profile, product)
            results = flow.target_results(ctx.out_dir, done.get("render")) if profile is not None else {}
            mapping = flow.map_elements(ctx.root, cands, profile, results)
            if profile is not None and not flow.cannot_render(profile):
                flow.keep_for_probes(runner)    # the review stops one call early rather than leave its predictions no probe
            try:
                answers = rv.review(ctx, runner, cands, flow.notes(mapping), profile, product, st, sc.get("ref") or "", log=ctx.say)
            except rv.Stop as e:                # what the review answered still goes to the probes, with the money kept
                answers, done["stopped"] = getattr(e, "answers", {}) or {}, str(e)[:200]
                ctx.say(f"ui: the review stopped ({done['stopped']}); {len(cands) - len(answers)} elements stay not reviewed")
            done["answers"] = answers
            if profile is not None and not flow.cannot_render(profile):     # no probe can run when nothing installs
                widths, themes = flow.variants(product)
                preds, _ = flow.predictions(ctx, cands, answers, widths, themes)
                try:
                    done["proved"] = flow.prove(ctx, runner, preds, profile, product, st, ctx.say)
                except flow.ProveStopped as e:      # the probes written before the stop ran: their results are kept
                    done["proved"] = e.proved
                    raise e.cause from None
        except rv.Stop as e:
            done["stopped"] = done["stopped"] or str(e)[:200]
            ctx.say(f"ui: the agent steps stopped ({str(e)[:200]}); what is left stays not reviewed or not proven")
        finally:
            flow.release_probes(runner)

    def verify(self, ctx, cands):
        """Findings and coverage. Without this run's agent steps (--no-agent, or the plan chose none): the stored render
        profile's generic checks, and the stored answers and probes replayed (no call)."""
        st = flow.settings_of(ctx.settings)
        sc = (getattr(self, "_scope", {}) or {}).get(str(ctx.out_dir)) or {}
        product, mode = sc.get("profile") or prof.read(ctx.out_dir), sc.get("mode") or "full"
        done = (getattr(self, "_done", {}) or {}).pop(str(ctx.out_dir), None)
        elements = [c for c in cands if c.get("id")]
        reviewable = [c for c in elements if c.get("ask")]
        if done is None:
            from ...uirender import profile as rprof
            profile = rprof.load(ctx.out_dir)
            profile = profile if isinstance(profile, dict) and isinstance(profile.get("targets"), list) else None
            done = {"profile": profile, "asked": set(), "stopped": ""}
            if profile is not None:
                done["render"] = flow.generic(ctx, profile, product)
            done["answers"] = {}
            for c in reviewable:
                got = ctx.answer(ctx.answer_key(f"{c['id']}|{rv.file_sha(ctx.root, c.get('file') or '')}", prompt_version=rv.PROMPT_VERSION))
                if got is not None:
                    done["answers"][c["id"]] = got
            if profile is not None and done["answers"] and not flow.cannot_render(profile):
                widths, themes = flow.variants(product)
                preds, _ = flow.predictions(ctx, reviewable, done["answers"], widths, themes)
                done["proved"] = flow.prove(ctx, None, preds, profile, product, st, ctx.say)
        profile, answers = done.get("profile"), dict(done.get("answers") or {})
        for c in reviewable:        # answers paid for before the budget stopped the review are in the store, not in `done`
            if c["id"] not in answers:
                got = ctx.answer(ctx.answer_key(f"{c['id']}|{rv.file_sha(ctx.root, c.get('file') or '')}", prompt_version=rv.PROMPT_VERSION))
                if got is not None:
                    answers[c["id"]] = got
        if "proved" not in done and profile is not None and answers and not flow.cannot_render(profile):
            # the agent steps stopped before the probe step (the budget): the stored probes still replay, free
            widths, themes = flow.variants(product)
            preds, _ = flow.predictions(ctx, reviewable, answers, widths, themes)
            done["proved"] = flow.prove(ctx, None, preds, profile, product, st, ctx.say)
        results = flow.target_results(ctx.out_dir, done.get("render")) if profile is not None else {}
        mapping = flow.map_elements(ctx.root, elements, profile, results, answers)
        widths, themes = flow.variants(product)
        preds, ruled_out = flow.predictions(ctx, reviewable, answers, widths, themes) if answers else ([], 0)
        proved = done.get("proved") or {}
        if st["compare_base"] and mode == "changed" and profile is not None and proved:
            flow.compare_base(ctx, preds, proved, profile, product, ctx.say)
        agent_ran = bool(done.get("asked")) or bool(answers)
        found = flow.build_findings(ctx, elements, mapping, preds, proved, product, st,
                                    flow.no_probe_why(profile, done, bool(done.get("asked")), int(st["max_proofs"]), len(preds)))
        # not reviewed: the plan did not choose it, or the budget stopped the run (budget); asked and not answered, or no
        # agent this run (review not run)
        unreviewed = {c["id"]: "ui.budget" if done.get("asked") and (c["id"] not in done["asked"] or done.get("stopped"))
                      else "ui.review_not_run" for c in reviewable if c["id"] not in answers}
        extra = flow.counts(mapping, proved, preds, ruled_out, results)
        extra["render_profile"] = {"stored": profile is not None, "targets": len((profile or {}).get("targets") or []),
                                   "built": bool((profile or {}).get("built")) and bool(done.get("asked"))}
        if done.get("stopped"):
            extra["stopped"] = done["stopped"]
        setup = (done.get("render") or {}).get("setup") or {}
        keys = ("local_packages", "local_not_used", "missing_packages", "npmrc", "package_sources")
        if any(setup.get(k) for k in keys):     # how rendering was set up ([kinds.ui.render]), what a registry did not serve
            extra["render_setup"] = {k: setup[k] for k in keys if setup.get(k)}
        if (done.get("render") or {}).get("memory"):    # a render the kernel stopped for memory: the limit it had
            extra.setdefault("render_setup", {})["memory"] = done["render"]["memory"]
        summ = flow.coverage(ctx, mode, elements, sc.get("unread") or {}, product, mapping, found,
                             set(answers) if agent_ran else None, unreviewed, extra)
        flow.save(ctx.out_dir, "review.json", {"schema_version": 1, "answers": answers})
        flow.save(ctx.out_dir, "prove.json", {"schema_version": 1, "predictions": [
            {"ref": p["ref"], "element_id": p["element"]["id"], "element": p["element"].get("element"), "problem": p["problem"],
             "state": (proved.get(p["ref"]) or {}).get("state", "no_probe"), "on_base": (proved.get(p["ref"]) or {}).get("on_base"),
             "probe": (proved.get(p["ref"]) or {}).get("probe"),
             "error": ((proved.get(p["ref"]) or {}).get("run") or {}).get("error") or ""} for p in preds]})
        ctx.say(states.clause(summ))
        self._verified = getattr(self, "_verified", set()) | {str(ctx.out_dir)}
        return found

    def report_html(self, ctx, findings):
        from . import show
        return show.html(ctx.out_dir, findings)

    def handoff(self, finding):
        from . import show
        return show.handoff(finding)
