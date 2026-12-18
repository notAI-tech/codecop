"""While building: what a change must prove, and the proof recorded per row.

    what_to_prove(repo, base=None, head=None)                      the list: rows, the states each must show, their proof now
    prove(repo, item, state=None, file=None, skip=None, ...)       prove one row, answer it, skip it with the reason, or approve it
    status(repo, base=None, head=None)                             the counts only

One list per change in two parts: Checks (a screen, a query, a loop, a model call, other code) and Questions (rows of
kind `check`, ids k_...). The words and the counts are rules.py's (the server carries a copy). Local, and free unless
your coding agent picks the questions (refine.py: a read-only pass, a few cents a change). Records live in CodeCop's
state dir (store.py, schemas/proof.schema.json), never in the repository.

Settings: `[prove]` in codecop.toml. Seven are documented (SETTINGS); the rest of DEFAULTS are constants that a
codecop.toml may still set.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import change as CH, items as IT, store

SCHEMA_VERSION = 1
# the seven [prove] keys a person sets (docs/mcp.md, `codecop prove --help`)
SETTINGS = ("base", "check_again", "agent_pick", "agent_pick_max_usd", "required", "scratch_globs", "sizes_where", "tenant_check",
            "tenant_agent", "tenant_report", "retention", "key_life", "event_loop_through")
DEFAULTS: dict[str, Any] = {
    "base": "",                     # the base ref; "": origin/HEAD, origin/main, origin/master, main, master, else HEAD
    "check_again": True,            # false: no questions
    "agent_pick": "",               # true: your coding agent picks and rewords the questions (read-only, inside the repository);
                                    # false: CodeCop's own order; "": true when a coding agent is installed
    "agent_pick_max_usd": 2.0,      # what your agent's picks may spend per change, est. at API rates (a guard against a runaway)
    "required": ["query_figures"],  # which unanswered asks fail the pull-request check when proof is required: query_figures (a
                                    # new query's timings), event_loop, pattern, timeout, per_item, filter
    # untracked files an agent makes while checking its own work: not part of the change (lower-case globs; no slash: the name)
    "scratch_globs": ["selfcheck*", "self-check*", "*.harness.*", "*.scratch.*", "test-results/*", "*/test-results/*",
                      "playwright-report/*", "*/playwright-report/*", ".codecop-scratch/*"],
    # where `prove` runs a new read's three sizes when `codecop mcp` is signed in to a console: "hosted" (also ""): on
    # CodeCop's runner, this machine when no runner can take it; "local": on this machine (hostedsizes.py)
    "sizes_where": "",
    # "Rows of one tenant only" (tenant.py): on each new or changed query on a table a tenant owns, when the repository has
    # tenants. tenant_agent: CodeCop's own agent reads the call path where the run and the call graph could not settle it
    # (one read-only call a change, inside agent_pick_max_usd; false: such rows read "Not checked")
    # tenant_report: a query a request reaches whose run returned another tenant's row, with no ownership check found, reads
    # Problem found (and gets the pull-request line); false (the default): said quietly as Not checked, Optional
    "tenant_check": True, "tenant_agent": True, "tenant_agent_max_usd": 0.6, "tenant_report": False,
    # ---- constants (still read from codecop.toml; not documented) ----
    "max_changed_files": 5000, "max_file_bytes": 2_000_000, "resolve_imports": True, "resolve_siblings": True,
    "max_sibling_files": 400, "max_resolve_files": 3000,
    "schema_globs": ["*.sql", "*.prisma", "*/migrations/*", "*/migrate/*", "*/models/*", "*/models.py", "*/model/*", "*/schema/*",
                     "*/schema.*", "*/schemas/*", "*/entities/*", "*/entity/*", "*/db/*", "*/database/*"],
    "code_items": True, "list_other_code": False, "screen_states_max": 3, "max_hints": 3, "max_code_items": 500,
    "nested_fold_lines": 3, "screen_uses": False, "recording_max_mb": 500,
    "recording_types": [".gif", ".png", ".webm", ".mp4", ".mov", ".jpg", ".jpeg", ".webp"],
    "log_types": [".txt", ".log", ".json", ".xml", ".html"],
    "only_codecop_proof": False,    # true: a Claimed row is not done (only CodeCop's own proof counts; hosted: proof.only_codecop_proof)
    "measure_timeout_s": 900, "loop_bound_items": 1_000_000, "reached_calls": True, "reach_hops": 4, "reach_max_targets": 4,
    "max_reached_items": 200, "reached_queries_shown": 3, "ci_run_max": 1000, "ci_sizes_max": 3,
    "check_again_max": 5, "agent_pick_timeout_s": 180,
    # a new query's limit: the time budget on a request or per-item path, elsewhere, and the result's size budget
    # (hosted: proof.query_budget_ms "100/1000"); a `must fit in` value recorded for the query wins
    "query_ms_hot": 100.0, "query_ms": 1000.0, "query_result_mb": 50.0,
    # what a new query may read (MB of rows read) on a request or per-item path and elsewhere, and the memory it may use:
    # CodeCop's own sizes rest their limit on these (hosted: proof.query_read_mb_hot, proof.query_read_mb,
    # proof.query_memory_mb). query_memory_mb 0: the engine's default (rules.memory_budget: 2000 on ClickHouse, else 50);
    # a value set here wins on every engine
    "query_read_mb_hot": 100.0, "query_read_mb": 1000.0, "query_memory_mb": 0.0,
    # CodeCop's own run of a new read's three sizes (sizes.py): rows of the largest size, disk, the whole run, one statement
    "sizes_max_rows": 4_000_000, "sizes_max_gb": 3.0, "sizes_max_s": 420, "sizes_timeout_s": 60, "sizes_list_len": 50,
    "sizes_threads": 4,
    "agent_pick_max_passes": 6,     # your agent picks again when new possible questions appear, at most this many times a change
    "check_min_score": 5, "check_importers_max": 300,
    # the Long run question (proofs/lostrun.py); `long_run_held`: only a loop that holds its results until it ends is asked
    # (false: any loop with slow work per item; measured at about half the precision on replayed changes)
    "long_run": True, "long_run_held": True,
    # three readers of what a change keeps (proofs/retention.py, keylife.py, again._event_loop_through): State kept, Key
    # lifetimes, and the event-loop question through an unchanged call; one on/off each
    # quiet by default: their precision on open-source repositories was under half, or not shown (scratchpad load33)
    "retention": False, "key_life": False, "event_loop_through": False,
    "smaller": True,                # the "Could be smaller" hints (kinds/smaller/change.py): never rows, never Required
    # with them, what the change adds that is not needed, from the same read-only pass as Filters and Case (unneeded.py)
    "smaller_unneeded": True,
    # the two security readers on the change's added lines (secreaders.py): a check turned off with no exception note
    # recorded for its line is one Security exception question (never Required)
    "security_verify_off": True, "security_auth_off": True,
}


def settings_of(config: dict | None) -> dict:
    """[prove] over DEFAULTS; a value of another type keeps the default."""
    table = dict((config or {}).get("prove") or {})
    if isinstance(table.get("agent_pick"), bool):
        table["agent_pick"] = "on" if table["agent_pick"] else "off"
    out = dict(DEFAULTS)
    for k, d in DEFAULTS.items():
        v = table.get(k)
        if v is None:
            continue
        if isinstance(d, bool):
            if isinstance(v, bool):
                out[k] = v
        elif isinstance(d, float):
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                out[k] = float(v)
        elif isinstance(d, int):
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                out[k] = v
        elif isinstance(d, list):
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                out[k] = [x.lower() for x in v]
        elif isinstance(v, str):
            out[k] = v
    return out


def config_of(root: Path) -> dict:
    from .. import assist
    return assist.config_of(root)


def _n(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def coverage(found: dict, items: list[dict], st: dict) -> dict:
    """The counts a person can check, and the one line: changed files read / not read and why, items by kind, proof."""
    rows = found["files"]
    read = sum(1 for r in rows if r["read"])
    not_read: dict[str, int] = {}
    nothing: dict[str, int] = {}
    for r in rows:
        if r["class"] == "skip":
            not_read[r.get("why") or "not read"] = not_read.get(r.get("why") or "not read", 0) + 1
        elif r["class"] in ("tests", "docs", "config", "assets"):
            key = "tests" if r["class"] == "tests" else "docs, config and assets"
            nothing[key] = nothing.get(key, 0) + 1
    deleted = sum(1 for r in rows if r["class"] == "deleted")
    kinds = {k: sum(1 for it in items if it["kind"] == k) for k in IT.KINDS}
    c = store.counts(items, found.get("own") or [])
    by = c["by_status"]
    other = len(found["ctx"].get("other_code") or [])
    other_data = len(found["ctx"].get("other_data") or [])
    # statements in unchanged code reached through a call the change adds (reach.py): rows, calls followed, calls not followed and why
    reach = dict(found["ctx"].get("reach") or {})
    parts = [f"Looked at {read} of {len(rows)} changed file{'s' if len(rows) != 1 else ''}"
             + (f", {_n(len(found['ctx'].get('resolved') or []), 'more file')} read to follow calls" if found["ctx"].get("resolved") else "") + "."]
    if not_read:
        parts.append("Not read: " + ", ".join(f"{n} {why}" for why, n in sorted(not_read.items(), key=lambda x: -x[1])) + ".")
    rest = [f"{n} {k}" for k, n in nothing.items()] + ([f"{deleted} deleted"] if deleted else [])
    if rest:
        parts.append("Nothing to prove listed in: " + ", ".join(rest) + ".")
    if items:
        checks = {k: n for k, n in kinds.items() if n and k != "check"}
        parts.append((f"Checks: " + ", ".join(f"{n} {IT.KIND_PLURAL[k] if n != 1 or k == 'code' else IT.KIND_WORDS[k].lower()}" for k, n in checks.items())
                      + (f" ({reach['rows']} reached through new calls)" if reach.get("rows") else "") + ". " if checks else "")
                     + f"{store.count_line(c)}.")
    if reach.get("not_listed"):     # unchanged statements reached through a new call outside a loop: a count, never asked
        parts.append(f"{_n(reach['not_listed'], 'unchanged query', 'unchanged queries')} reached through new calls, not listed (--all lists them).")
    if other or other_data:       # plain changed functions and data: no rule checks them, so they are a count, not rows
        parts.append(", ".join(x for x in (_n(other, 'other changed function') if other else "",
                                           _n(other_data, 'file with changed data', 'files with changed data') if other_data else "") if x) + ", not checked.")
    ca = found["ctx"].get("check_again") or {}
    if ca.get("of"):
        parts.append(f"Questions: {len(ca.get('rows') or [])} asked of {ca['of']} possible" + (f" · {ca['words']}" if ca.get("words") else "") + ".")
    if found["ctx"].get("scratch"):
        parts.append(f"{_n(found['ctx']['scratch'], 'untracked scratch file')} not read ([prove] scratch_globs).")
    said = store.agent_line(c)
    if said:
        parts.append(said + ".")
    if reach.get("not_resolved"):
        parts.append("New calls CodeCop could not trace: " + ", ".join(f"{n} {why}" for why, n in sorted(reach["not_resolved"].items(), key=lambda x: -x[1])) + ".")
    return {"files": {"changed": len(rows), "read": read, "resolved": len(found["ctx"].get("resolved") or []), "not_read": not_read,
                      "nothing_to_prove": nothing, "deleted": deleted},
            "items": kinds, "other_code": other, "other_data": other_data, "reached": reach,
            "proof": {k: c[k] for k in ("items", "of", "done", "approved", "open", "optional", "confirmed", "skipped", "states")}, "by_status": by,
            "agent": c["agent"], "strip": c["strip"],
            "notes": list(found["notes"]), "line": " ".join(parts)}


def hints(found: dict, items: list[dict], st: dict) -> list[str]:
    """At most [prove] max_hints short lines for the agent: what CodeCop left out because it was not sure, worth a look
    from the agent's side. Never rows, never required."""
    ctx, out = found["ctx"], []
    reach = ctx.get("reach") or {}
    skipped = sum((reach.get("not_resolved") or {}).values())
    if skipped:
        why = max(reach["not_resolved"].items(), key=lambda x: x[1])[0]
        db = min(int(reach.get("not_resolved_db") or 0), skipped)
        if db:      # a possible target holds a statement
            out.append(f"{_n(db, 'new call')} CodeCop could not trace ({why}): check what {'it reaches' if db == 1 else 'they reach'} in the database")
        if skipped - db:
            out.append(f"{_n(skipped - db, 'new call')} CodeCop could not trace ({why}): check what {'it calls' if skipped - db == 1 else 'they call'}")
    writes = [it for it in items if it["kind"] == "query" and (it.get("detail") or {}).get("statement") in IT.WRITES]
    n = len(writes) + int(reach.get("writes_not_listed") or 0)
    if n:
        out.append(f"{_n(n, 'write statement')} not measured here: check {'it touches' if n == 1 else 'each touches'} only the rows it should, by a key")
    also = ctx.get("also") or []
    if also:        # one mention per state, with the screens it applies to
        by_state: dict[str, list[str]] = {}
        for comp, states in also:
            for s_ in states:
                if comp not in by_state.setdefault(s_, []):
                    by_state[s_].append(comp)
        groups: dict[tuple, list[str]] = {}
        for s_, comps in by_state.items():
            groups.setdefault(tuple(comps), []).append(s_)
        bits = [f"{', '.join(states)} ({', '.join(comps[:3])}{f' and {len(comps) - 3} more' if len(comps) > 3 else ''})" for comps, states in groups.items()]
        out.append("screen states not asked: " + "; ".join(bits))
    return out[: int(st.get("max_hints", 3))]


def check_rows(root: Path, ch: dict, found: dict, st: dict, refine_agent: bool, runner=None) -> tuple[list[dict], dict]:
    """The questions (kind `check`, one state `answer`) and how they were picked: the possible questions CodeCop's readers
    raise on the change (again.py), picked by your agent or in CodeCop's order (refine.py). Every possible question is
    kept in ctx (`check_candidates`) so `prove` finds a row an earlier pick listed."""
    from . import again as AG, refine as RF
    if not st.get("check_again", True):
        return [], {}
    t0 = __import__("time").monotonic()
    key = ch.get("review_key") if ch.get("dirty") and ch.get("review_key") else RF.change_key(root, ch)
    if not st.get("time_patterns", True):
        key += "-inspect"
    got = RF.cands_cached(root, key)
    if got is None:
        try:
            from ..discover import list_files
            tracked = list_files(root)
            if st.get("inspect_only"):
                tracked = [p for p in tracked if not (root / p).is_symlink()]
        except Exception:       # noqa: BLE001
            tracked = []
        try:
            got = AG.candidates(root, ch, found, st, tracked)
        except Exception as e:      # noqa: BLE001 -- said in the notes; the list stands without its checks
            found["notes"].append(f"Questions not raised ({type(e).__name__}: {str(e)[:120]})")
            return [], {}
        RF.cands_save(root, key, got)
    cands = got["candidates"]
    try:        # the security readers: never cached, since a note recorded since closes them (secreaders.py)
        from . import secreaders as SR
        shown = {s["id"] for s in (RF._cache_load(root).get("pick") or {}).get("shown") or [] if isinstance(s, dict)}
        cands = SR.raise_for(root, ch, st, cands, shown)
    except Exception as e:      # noqa: BLE001 -- said in the notes; the other questions stand
        found["notes"].append(f"security readers not run ({type(e).__name__}: {str(e)[:120]})")
    meta = RF.pick(root, ch, cands, st, allow_agent=refine_agent, runner=runner)
    meta["words"] = RF.words(meta)
    meta["raised"] = (got.get("notes") or {}).get("raised") or {}
    meta["seconds_raise"] = round(__import__("time").monotonic() - t0, 1)
    rows = [check_item(r) for r in meta["rows"]]
    found["ctx"]["check_candidates"] = cands
    return rows, meta


def check_item(r: dict) -> dict:
    """A picked question as a row of the list. `gone`: a question shown for this change that is no longer raised (the code
    changed): still listed and answerable, never required."""
    from . import again as AG
    return {"id": r["id"], "slot": r["slot"], "kind": "check", "check": r["check"], "file": r["file"], "line": int(r["line"]), "where": r["where"],
            "symbol": r.get("symbol") or "", "what": r["ask"], "change": store.GONE if r.get("gone") else AG.CHECK_WORDS[r["check"]],
            "must_show": [AG.STATE], "fingerprint": r["fingerprint"], **({"gone": True} if r.get("gone") else {}),
            **({"no_flag": True} if r.get("no_flag") else {}),
            "detail": {"why": r["why"], "cost": r["cost"], "form": dict(AG.FORMS[r["check"]]), "source": r.get("source") or AG.SOURCE_RULE,
                       "rule_ask": r.get("rule_ask") or r["ask"], "evidence": r.get("evidence") or "", "score": r.get("score"),
                       **({"sharp_why": r["sharp_why"]} if r.get("sharp_why") else {}),
                       **({"pattern": r["pattern"]} if r.get("pattern") else {}),
                       **({"enters": r["enters"]} if r.get("enters") else {}),
                       # a Long run question: the unit, its limit, the loop (expect.py asks the two numbers and closes it)
                       **({"run": dict(r["run"])} if r.get("run") else {}),
                       # a State kept question: the collection, how it loses entries, the pass over it (expect.py closes it)
                       **({"retain": dict(r["retain"])} if r.get("retain") else {}),
                       # a Key lifetimes question: the key families and where each one's lifetime is set (keylife.py)
                       **({"keys": dict(r["keys"])} if r.get("keys") else {}),
                       # a Case question: its kind (case, failure, access), the input it names, what the code does, what it should
                       **({"case": {k: r[k] for k in ("case_kind", "input", "does", "should") if r.get(k)}} if r.get("check") == "case" else {})}}


def _list(root: Path, base: str | None, head: str | None, all_rows: bool = False, refine_agent: bool = False,
          required: list[str] | None = None, runner=None, pick: dict | None = None) -> tuple[dict, dict, dict, dict]:
    """(document, found, settings, config): the list with its proof applied; `found` keeps the readers' context.
    `all_rows`: also list every other changed function as a row. `refine_agent`: your agent may pick the questions now
    ([prove] agent_pick); otherwise its cached pick or CodeCop's order. `required`: the required list instead of [prove]
    required (a pull-request job: the hosted setting proof.required). `pick`: the pull-request job's own pick settings
    over the repository's (ci.pick_settings: who picks, its cap, a pick that came with the change)."""
    root = Path(root).resolve()
    config = config_of(root)
    st = settings_of(config)
    st.update(pick or {})
    if all_rows:
        st["list_other_code"] = True
    if required is not None:
        st["required"] = [str(x).lower() for x in required]
    ch = CH.read(root, base, head, st["base"], scratch=st["scratch_globs"])
    if st.get("inspect_only"):
        from . import refine
        ch["review_key"] = refine.change_key(root, ch) if ch["dirty"] else ch["commit"]
    from . import reach
    with reach.graphs_scope():      # one listing run: a call graph of the same files is built once (reach.py)
        found = IT.discover(root, ch, st, config)
        if ch.get("excluded"):
            found["notes"].append(f"Skipped {len(ch['excluded'])} linked, unavailable or non-regular paths.")
        from . import elements
        ui = elements.inspect(root, ch)
        found["ctx"]["scratch"] = len(ch.get("scratch") or [])
        expected = _expected(root, ch, found, st, config)
        checks, meta = check_rows(root, ch, found, st, refine_agent, runner)
        # Even without an agent, settling tenant questions can execute every query.
        tenant = {} if st.get("inspect_only") else _tenant(root, ch, found, st, config, refine_agent, runner)
        if tenant:      # rows of one tenant only: its asks join the missing expected values; Filters' tenant questions go
            checks = _tenant_after(found, checks, tenant, expected)
    try:        # a Long run question: its two numbers asked first, and closed by CodeCop's arithmetic once both are recorded
        from . import expect as EX
        entries = EX.entries_of(root)
        EX.close_runs(checks, entries)
        EX.close_kept(checks, entries)
        expected = EX.with_runs(expected, checks, entries)
    except Exception as e:      # noqa: BLE001 -- the list stands without it
        found["notes"].append(f"long run numbers not read ({type(e).__name__}: {str(e)[:120]})")
    exceptions = {"added": [], "unconfirmed": 0}
    try:        # a Security exception question closes by the note recorded for its line; the change's own exceptions
        from . import secreaders as SR
        from .. import exceptions as X
        SR.close(checks, root)
        exceptions = X.change_part(root, ch)
    except Exception as e:      # noqa: BLE001 -- the list stands without them
        found["notes"].append(f"security exceptions not read ({type(e).__name__}: {str(e)[:120]})")
    found["items"] += checks
    found["ctx"]["check_again"] = meta
    store.apply_required(found["items"], st["required"])
    if store._HOME is None:     # what CodeCop asks now: the fingerprint each item has the first time it is listed
        store.remember(root, found["items"], ch["base"], found["ctx"].get("other_code", []) + found["ctx"].get("other_data", []),
                       files=[f["path"] for f in ch["files"]])
    records = store.for_review(store.load(root), ch)
    items = store.apply(found["items"], records, root, bool(st["only_codecop_proof"]), base=ch["base"])
    items.sort(key=lambda it: not it.get("confirmed"))      # a problem confirmed and not fixed is listed first
    found["own"] = store.own_says(records, items, ch["base"])
    cov = coverage(found, items, st)
    doc = {"schema_version": SCHEMA_VERSION, "repository": root.name,
           "change": {"base": ch["base"], "base_ref": ch["base_ref"], "head": ch["head"], "commit": ch["commit"], "dirty": ch["dirty"],
                      "files": found["files"], **({"review_key": ch["review_key"]} if ch.get("review_key") else {})},
           "items": items, "coverage": cov, "hints": hints(found, items, st), "own": found["own"],
           "check_again": check_meta(found["ctx"].get("check_again") or {}, st),
           "strip": {**cov["strip"], "line": store.strip_line(cov["strip"]), "sentence": store.strip_sentence(cov["strip"])},
           "expected": expected, "exceptions": exceptions, **({"tenant": {k: v for k, v in tenant.items() if k != "asks"}} if tenant else {})}
    if st.get("smaller"):       # hints, not rows: at most 5, no answer needed (kinds/smaller/change.py, unneeded.py)
        from ..kinds.smaller import change as smaller_change, unneeded
        doc["smaller"] = unneeded.finish(root, ch["base"], smaller_change.hints(root, ch, max_hints=20),
                                         (found["ctx"].get("check_again") or {}).get("unneeded"))
    from . import advice, messages
    suggestions = advice.collect(doc.get("smaller") or {}, messages.hints(root, ch))
    if suggestions:
        doc["review_suggestions"] = suggestions
    if not items:
        doc["said"] = ("No file changed against " + ch["base_ref"] + "." if not ch["files"] else nothing_line(cov))
    if ui:
        doc["ui_changes"] = ui
    if store._HOME is None:
        from ..archmap import behavior, progressive
        try:
            notes = behavior.current(root, ch["base"], ch["head"])
            if notes:
                doc["behavior"] = notes
            if ui or notes:
                progressive.snapshot(root, doc)
        except (OSError, CH.ChangeError, ValueError):
            doc["coverage"]["notes"].append("Could not reuse local PR architecture history.")
    return doc, {**found, "change": ch}, st, config


def _tenant(root: Path, ch: dict, found: dict, st: dict, config: dict, allow_agent: bool, runner) -> dict:
    """The tenant pass (tenant.py): {} when the repository has no tenants. Never fails the list: what broke is a note."""
    from . import tenant as TN
    try:
        return TN.settle(root, ch, found, st, config, found["items"], allow_agent=allow_agent, runner=runner)
    except Exception as e:      # noqa: BLE001 -- the list stands without it
        found["notes"].append(f"rows of one tenant only not checked ({type(e).__name__}: {str(e)[:160]})")
        return {}


def _tenant_after(found: dict, checks: list[dict], tenant: dict, expected: dict) -> list[dict]:
    from . import scope as SC, tenant as TN
    if tenant.get("asks"):
        most = max(rules_missing_max(), len(tenant["asks"]))
        expected["missing"] = (list(tenant["asks"]) + list(expected.get("missing") or []))[:most]
        expected["how"] = " ".join(x for x in (expected.get("how") or "", SC.HOW) if x)
    found["notes"] += tenant.get("notes") or []
    return TN.absorb_filters(checks, [it for it in found["items"] if TN.STATE in (it.get("must_show") or [])])


def rules_missing_max() -> int:
    return store.rules.EXPECTED_MISSING_MAX


def _expected(root: Path, ch: dict, found: dict, st: dict, config: dict) -> dict:
    """Expected values for the change (expect.py) and each new read's limit detail (limits.py): {recorded, missing, how}.
    Never fails the list: what could not be read is said in the notes."""
    from . import expect as EX, limits as LM
    entries = EX.entries_with_console(root, notes=found["notes"])     # the console's too, when connected (expectremote.py)
    try:
        LM.specs(root, found, found["items"], st, config, entries)
    except Exception as e:      # noqa: BLE001 -- the rows stand without their limit detail
        found["notes"].append(f"what grows in the new queries not read ({type(e).__name__}: {str(e)[:120]})")
    try:
        EX.load_lines(root, found["items"], entries)
        return EX.section(root, ch, entries, None, found["items"], config)
    except Exception as e:      # noqa: BLE001
        found["notes"].append(f"expected values not read ({type(e).__name__}: {str(e)[:120]})")
        return {"recorded": [], "missing": [], "how": ""}


def nothing_line(cov: dict) -> str:
    """An empty list is a normal result: said so, with one line of what was looked at."""
    f = cov["files"]
    looked = f"{f['read']} of {f['changed']} changed file{'s' if f['changed'] != 1 else ''} read"
    other = int(cov.get("other_code") or 0)
    bits = [looked] + ([f"{_n(other, 'changed function')} with nothing to measure"] if other else []) + \
        ([f"{_n(cov['reached']['not_listed'], 'unchanged query', 'unchanged queries')} reached, run as often as before"]
         if (cov.get("reached") or {}).get("not_listed") else [])
    return ("Nothing to check in this change, which is fine: it adds no query, loop, model call or screen to measure, and no "
            f"question stood out. Looked at: {'; '.join(bits)}.")


def check_meta(meta: dict, st: dict) -> dict:
    """The questions' header: {rows: [ids], of (possible questions), picked_by (agent: your agent; model: the model set
    up in CodeCop, on a pull request; rule: CodeCop's order), words, cost_usd (the change's picks together), seconds, picks, max_picks, fallback?, required, dropped}."""
    req = list(st.get("required") or [])
    if not meta:
        return {"rows": [], "of": 0, "picked_by": "", "words": "", "required": req}
    return {"rows": [r["id"] for r in meta.get("rows") or []], "of": int(meta.get("of") or 0), "picked_by": meta.get("picked_by") or "rule",
            "words": meta.get("words") or "", "cost_usd": float(meta.get("cost_usd") or 0.0), "seconds": float(meta.get("seconds") or 0.0),
            "cached": bool(meta.get("cached")), "passes_now": int(meta.get("passes_now") or 0),
            "cost_now": float(meta.get("cost_now") or 0.0), "raised": meta.get("raised") or {}, "required": req,
            "seconds_raise": float(meta.get("seconds_raise") or 0.0), "picks": int(meta.get("picks") or 0),
            "max_picks": int(meta.get("max_picks") or st.get("agent_pick_max_passes", 6)), "gone": int(meta.get("gone") or 0),
            "dropped": list(meta.get("dropped") or [])[:40], **{k: meta[k] for k in ("fallback", "mode", "review_incomplete") if meta.get(k)}}


def what_to_prove(repo: Path | str, base: str | None = None, head: str | None = None, all: bool = False) -> dict:  # noqa: A002
    """{schema_version, repository, change: {base, base_ref, head, commit, dirty, files: [{path, status, class, read, why?}]},
    items: [{id, slot, kind, where, file, line, symbol, what, change, must_show: [state], proof: [{state, status, words,
    basis?, by?, evidence?, result?, reason?, why?, record?, recorded?, commit?}], status, words, counted, optional, done,
    fingerprint, detail}], coverage: {files, items, reached, proof, notes, line}, strip, said?}.

    Rows of kind `check` are the questions (at most [prove] check_again_max): a question on a changed line with its
    answer form (detail.form), why, cost and source; `check_again` says who picked them and what it cost. The other rows
    are the checks. `counted` (rules.counted): done, approved, open, or optional (cannot fail the check and nothing is
    recorded); for states CodeCop cannot prove today, `not_checked: {state: why}`. `hints`: a few short lines on what was
    left out as unsure ("Also worth a look"; not rows). `coverage.other_code`: the changed functions no rule checks,
    counted; `all` lists them as rows. Raises change.ChangeError when the change cannot be read."""
    doc = _list(Path(repo), base, head, all, refine_agent=True)[0]
    from . import hostedsizes
    if hostedsizes.pickup(Path(repo), doc):     # a row's sizes finished on CodeCop's runner since: recorded, then listed
        doc = _list(Path(repo), base, head, all, refine_agent=True)[0]
    return doc


def status(repo: Path | str, base: str | None = None, head: str | None = None) -> dict:
    """The counts of the list: {change, items, of, done, approved, open, optional, by_kind, agent, strip, line}."""
    doc = what_to_prove(repo, base, head)
    cov = doc["coverage"]
    return {"change": {k: doc["change"][k] for k in ("base_ref", "base", "head", "commit", "dirty")}, "items": len(doc["items"]),
            **{k: cov["proof"][k] for k in ("of", "done", "approved", "open", "optional")}, "by_kind": cov["items"],
            "count_line": store.count_line(cov["proof"]), "agent_line": store.agent_line(cov.get("agent") or {}),
            "other_code": cov["other_code"], "other_data": cov.get("other_data", 0), "agent": cov.get("agent") or {}, "strip": doc["strip"],
            "hints": doc["hints"], "line": cov["line"], **({"said": doc["said"]} if doc.get("said") else {})}


def prove(repo: Path | str, item: str, state: str | None = None, file: str | Path | None = None, skip: str | None = None, *,
          base: str | None = None, head: str | None = None, by: str = "agent", approved: str | None = None,
          user_confirmed: bool = False, found: str | None = None, because: str | None = None, answer: dict | None = None) -> dict:
    """One row: CodeCop runs it; `answer` answers it (a question in its form; a query row's own timings); `skip` records
    why the row is not done (it reads Skipped and counts as done, never as proven; a Required answer stays open); `approved` approves it instead, with the reason (an agent needs
    `user_confirmed`).
    `found` (nothing, fixed, left) and `because` say what checking it led to: on the record written, or alone (never
    proof; then the item may be a `path:symbol` the list does not hold). Returns {item, recorded: [record], answer: str,
    cannot: [{state, why, can_do: [str]}]}."""
    from . import run
    return run.prove(Path(repo), item, state, file, skip, base=base, head=head, by=by, approved=approved,
                     user_confirmed=user_confirmed, found=found, because=because, answer=answer)
