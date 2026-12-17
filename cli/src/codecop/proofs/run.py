"""`prove`: one row of the list proven, answered, a recording attached, skipped with the reason, or approved.

  query        measured through the assist (sandbox.py): the ask record is the evidence, its verdict words unchanged
  new index    the same measurement with the index as the candidate: its insert cost
  loop         bounded by the code (loopcount.small_count), read from the lines; the batched form is not measured here yet
  model call   the llm kind's readers (timeouts.Reader): timeout, retries, output limit, with the lines read
  screen       a recording the agent made (basis claimed), or the render sandbox when the repository has a render profile
  code         a recording or a test run's output (basis claimed)

When a row cannot be proven here the answer says exactly what is missing and what can be done; nothing is made up.

A skip (`skip: "<reason>"`: it does not apply, or it could not be run) is a blocker record: the row reads Blocker
recorded, with the reason. What a row or state led to (`found`: nothing, fixed, left; `because`: one line) goes
on the record written, or on a `said` record of its own when nothing else is given. Then the state may be any word of
the known state vocabulary (a hint state too), and the item may be a `path:symbol` the list does not hold (found on its
own). A query row's `answer` is its own timings.
"""

from __future__ import annotations

from pathlib import Path

from . import _list, change as CH, store
from . import items as IT

# an attached file, said in the answer; connected to a console the MCP server says SENT_BY_ITSELF instead (proofs/sync.py)
KEPT_HERE = "Kept on this machine; nothing was uploaded."
SENT_BY_ITSELF = "Kept on this machine; CodeCop sends it to the console by itself while connected."


class ProveError(ValueError):
    pass


def find(items: list[dict], ref: str) -> dict:
    ref = str(ref or "").strip()
    hits = [it for it in items if it["id"] == ref] or [it for it in items if ref and it["id"].startswith(ref)] or \
        [it for it in items if it["where"] == ref] or [it for it in items if ref and f"{it['file']}:{it['symbol']}" == ref] or \
        [it for it in items if ref and (it["file"] == ref or it["symbol"] == ref)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ProveError(f"no row `{ref}` in this change's list (`codecop prove list` shows the ids)")
    raise ProveError(f"`{ref}` names {len(hits)} rows: " + ", ".join(f"{it['id']} ({it['where']})" for it in hits[:8]))


def vocabulary() -> list[str]:
    """Every state word CodeCop knows: a screen's, a query's, a loop's, a model call's, other code's."""
    from ..kinds.ui.states import MUST_SHOW
    from .reach import QUERY_REACHED
    from .again import STATE as ANSWER
    return list(dict.fromkeys([*MUST_SHOW, *IT.QUERY_EDIT, *IT.QUERY_NEW, *IT.WRITE_STATE, *IT.INSERT_STATE, *IT.INDEX, *IT.LOOP, *IT.MODEL, *IT.CODE, *QUERY_REACHED,
                               IT.FIGURES, ANSWER]))


def _state(it: dict, state: str | None, need_one: bool, any_known: bool = False) -> list[str]:
    """The states named: one of the row's must_show; with `any_known`, any word of the known vocabulary (a hint state,
    or a state of an item the list does not hold)."""
    if state:
        s = " ".join(state.lower().split())
        got = [m for m in it["must_show"] if m.lower() == s] or [m for m in it["must_show"] if m.lower().startswith(s)]
        if len(got) != 1 and any_known:
            known = vocabulary()
            got = [m for m in known if m.lower() == s] or [m for m in known if m.lower().startswith(s)]
            if len(got) != 1:
                raise ProveError(f"`{state}` is not a state CodeCop knows; one of: {', '.join(known)}")
        if len(got) != 1:
            raise ProveError(f"`{state}` is not a state of this row; it must show: {', '.join(it['must_show'])}")
        return got
    if need_one and len(it["must_show"]) > 1:
        raise ProveError(f"name the state this shows (state = one of: {', '.join(it['must_show'])})")
    return list(it["must_show"])


def _line(root: Path, file: str, line: int) -> dict:
    try:
        text = (root / file).read_text(errors="replace").splitlines()[max(int(line) - 1, 0)]
    except (OSError, IndexError):
        text = ""
    return {"file": file, "line": int(line), "text": text.strip()[:240], "sha": store.line_sha(text)}


def unlisted(root: Path, ref: str) -> dict | None:
    """An item the list does not hold, named `path:symbol` (or `path`): the function of that name in the file, else the
    file. Its id is the one a listed `other code` row of the same function gets; its fingerprint follows its text."""
    from .. import changed as changed_mod
    path, _, symbol = str(ref or "").strip().partition(":")
    path = path.strip().lstrip("./")
    if not path or symbol.isdigit() or not (root / path).is_file() or ".." in Path(path).parts:
        return None
    symbol = symbol.strip()
    fn = None
    ambiguous = False
    if symbol:
        try:
            ix, _l, _c = changed_mod.graph(root, [path])
            changed_mod.last_graph()
            fns = [f for f in ix.by_file.get(path, ()) if not f.module]
            # by the qualified symbol first (Class.method), then by a name only one function of the file has
            hits = [f for f in fns if (f.symbol or "") == symbol] or \
                [f for f in fns if (f.symbol or "").endswith("." + symbol) or (f.name or "") == symbol]
            if len(hits) == 1:
                fn = hits[0]
            else:
                ambiguous = len(hits) > 1
        except Exception:       # noqa: BLE001 -- no grammar: the file stands for it
            fn = None
    if fn is not None:
        name = fn.symbol or fn.name or symbol
        text = IT._fn_text(root, path, fn.start, fn.end)
        return {"id": IT.item_id("code", path, name, 1), "slot": IT.sha("code", path, name, 1)[:16], "kind": "code", "file": path, "line": fn.start,
                "where": f"{path}:{fn.start}", "symbol": name, "what": name, "change": "not listed", "must_show": list(IT.CODE),
                "fingerprint": IT.sha("code", " ".join(text.split()))[:16], "detail": {"lines": [fn.start, fn.end]}, "unlisted": True}
    name = symbol or "file"
    from . import change as CH
    return {"id": IT.item_id("code", path, name, 1), "slot": IT.sha("code", path, name, 1)[:16], "kind": "code", "file": path, "line": 1,
            "where": path, "symbol": symbol, "what": f"{path}" + (f": {symbol}" if symbol else ""), "change": "not listed", "must_show": list(IT.CODE),
            "fingerprint": CH.file_sha(root, path)[:16], "detail": {}, "unlisted": True,
            # a symbol named but not resolved to one function (none, or several of that name): a `fixed` is not flagged
            **({"no_flag": True} if symbol else {}), **({"ambiguous": True} if ambiguous else {})}


def prove(root: Path, ref: str, state: str | None, file, skip: str | None, *, base=None, head=None, by: str = "agent",
          approved: str | None = None, user_confirmed: bool = False, found: str | None = None, because: str | None = None,
          answer: dict | None = None) -> dict:
    root = Path(root).resolve()
    if str(ref or "").strip().startswith("cs_"):       # a "Could be smaller" hint: only declined, with the reason
        if not skip or approved is not None or file is not None or answer is not None:
            raise ProveError("a \"Could be smaller\" hint needs no answer; to decline one, give the reason: prove {item, skip: \"<why>\"}")
        from ..kinds.smaller import unneeded
        return unneeded.decline(root, str(ref).strip(), skip, base, head)
    try:
        said = store.found_of(found, because) if found or because else {}
    except ValueError as e:
        raise ProveError(f"Not recorded: {e}.") from e
    blocker, figures = skip, None
    doc, found_doc, st, config = _list(root, base, head)
    try:
        it = find(doc["items"], ref)
    except ProveError:
        it = None
        if ref and str(ref).startswith("k_"):      # a question an earlier pick listed, still raised on this change
            from . import check_item
            hit = next((c for c in found_doc["ctx"].get("check_candidates") or [] if c["id"] == str(ref).strip() or c["id"].startswith(str(ref).strip())), None)
            if hit is not None:
                from . import again as AG
                it = check_item({**hit, "source": AG.SOURCE_RULE})
                store.apply_required([it], st["required"])
                doc["items"].append(store.apply([it], store.load(root), root, bool(st["only_codecop_proof"]), base=found_doc["change"]["base"])[0])
        if it is None and (found_doc["ctx"].get("other_code") or found_doc["ctx"].get("other_data") or (found_doc["ctx"].get("reach") or {}).get("not_listed")):
            doc, found_doc, st, config = _list(root, base, head, True)      # a changed function or data that is counted, not listed
            try:
                it = find(doc["items"], ref)
            except ProveError:
                it = None
        if it is None:
            it = unlisted(root, ref) if said and blocker is None and approved is None else None
            if it is None:
                same = [x for x in doc["items"] if x["kind"] != "check" and str(ref)[:2] == x["id"][:2]][:4]
                raise ProveError(f"no row `{ref}` in this change's list (`codecop prove list` shows the ids)"
                                 + ("; a problem you found on your own is recorded against `path:symbol` with found and because" if not said else "")
                                 + ("; a row's id changes when its code changes. Rows of that kind now: "
                                    + ", ".join(f"{x['id']} ({x['where']}, {x['what'][:60]})" for x in same) if same else ""))
    found = found_doc
    ch = found["change"]
    read_only = False
    if answer is not None and it.get("kind") != "check":
        # a check row read, not run ({ran: "no", at}): recorded as a skip with that reason (done, never proven)
        try:
            reason = store.rules.read_not_run(answer)
        except ValueError as e:
            raise ProveError(f"Not recorded: {e}.") from e
        if reason:
            if blocker is not None or approved is not None or file is not None:
                raise ProveError("an answer goes alone (with found and because), not with a file, a skip or an approval")
            blocker, answer, read_only = reason, None, True
        elif it.get("kind") != "query":
            # an agent that recorded a screen sent its file with an answer; the way to attach it was not said here
            shown = (" what you recorded goes without an answer: prove {item, state, file} (one state per call, with found and "
                     "because if it led to something);" if it.get("kind") == "screen" else "")
            raise ProveError(f"Not recorded: a {IT.KIND_WORDS[it['kind']].lower()} row has no answer form.{shown} Let CodeCop run it: prove "
                             "{item}; where you read the code instead of running it: answer {ran: \"no\", at: \"<file:line you read>\"} "
                             "with found and because; or skip it with the reason")
    sent = None
    if answer is not None and it.get("kind") == "query":
        try:
            sent = store.rules.sent_of(answer)      # the statement as the app sends it, when CodeCop could not read it whole
        except ValueError as e:
            raise ProveError(f"Not recorded: {e}.") from e
    if sent is not None:
        if blocker is not None or approved is not None or file is not None or said:
            raise ProveError("the statement as sent goes alone: prove {item, answer: {sql}}; say found and because with the sizes")
        rec, words = _sent(root, found_doc["change"], it, sent, found_doc)
        doc, found_doc, st, config = _list(root, base, head)      # read again: the row now holds the statement
        again = next((x for x in doc["items"] if x["id"] == it["id"]), it)
        return {"item": again, "recorded": [rec], "cannot": [], "answer": words + _after_sent(again)}
    if answer is not None and it.get("kind") == "query":       # a query row's answer is its timings
        answer, figures = None, answer
    left_open = said.get("found") == "left" and approved is None and not store.left_accepted({"because": said.get("because")})
    if said.get("found") == "left" and approved is None and not left_open:
        _not_from_change(root, ch, said.get("because") or "")
    if said:
        it = {**it, "asked_fingerprint": store.asked_of(root, it, ch["base"])} if not it.get("unlisted") else \
            {**it, "asked_fingerprint": _base_fingerprint(root, ch, it)}
    recorded: list[dict] = []
    cannot: list[dict] = []
    said_text: list[str] = []
    if answer is not None or figures is not None:
        if blocker is not None or approved is not None or file is not None:
            raise ProveError("an answer goes alone (with found and because), not with a file, a skip or an approval")
        if answer is not None:
            recorded, said_text = _answer(root, ch, it, answer, said)
        else:
            recorded, said_text = _figures(root, ch, it, figures, said, config)
    elif approved is not None:
        if blocker is not None or file is not None:
            raise ProveError("give one of: an approval with its reason, a skip with its reason, or a file")
        states = _state(it, state, False) if state else [None]
        try:
            for s in states:
                recorded.append(store.approval(root, ch, it, s, approved, by, user_confirmed, **said))
        except ValueError as e:
            raise ProveError(f"Not recorded: {e}.") from e
        said_text.append(f"Approved, not proven: {it['what']}" + (f" ({state})" if state else "") + " by "
                    + ("the agent, which says its user confirmed it" if by == "agent" else "a person")
                    + ". It no longer counts as open; it goes stale when the item changes, and a later proof replaces it.")
    elif blocker is not None:
        states = _state(it, state, False) if state else [None]
        for s in states:
            recorded.append(store.blocker(root, ch, it, s, blocker, by, **said))
        waits = any(store.rules.required_state(it, s) for s in (it["must_show"] if state is None else states))
        said_text.append((f"Recorded as read, not run: {it['what']}" if read_only else f"Skipped: {it['what']}") + (f" ({state})" if state else "")
                         + ". " + (store.rules.SKIP_WAITS if waits else store.rules.SKIP_DONE))
    elif file is not None:
        if it["kind"] not in ("screen", "code"):
            raise ProveError(f"a {IT.KIND_WORDS[it['kind']].lower()} row is proven by CodeCop's own run or read, not by a file: "
                             f"run it without a file, or skip it with the reason")
        types = list(st["recording_types"]) + (list(st["log_types"]) if it["kind"] == "code" else [])
        states = _state(it, state, True, any_known=bool(said))
        try:
            ev = store.attach(root, Path(file), int(st["recording_max_mb"]) * 1_000_000, types)
        except ValueError as e:
            raise ProveError(str(e)) from e
        for s in states:
            recorded.append(store.proof(root, ch, it, s, basis="claimed", by=by if by != "codecop" else "agent", evidence={"file": ev},
                                        result=f"{Path(file).name} ({ev['bytes'] / 1e6:.2f} MB)", **said))
        said_text.append(f"Claimed: {Path(file).name} attached to {it['what']} ({', '.join(states)}). {KEPT_HERE}")
    elif said:      # what it led to, with no file: never proof, shown as "Agent says"
        s = _state(it, state, False, any_known=True)[0] if state else None
        try:
            recorded.append(store.said(root, ch, it, s, said["found"], said.get("because"), by if by in ("agent", "person") else "agent"))
        except ValueError as e:
            raise ProveError(f"Not recorded: {e}.") from e
        own = it.get("unlisted") or not store.asks(it) or (s is not None and s not in it["must_show"])
        said_words = store.say_entry(recorded[-1], it)
        said_text.append(("Recorded. " + said_words["words"] + (f" ({s})" if s else "") + (f". {store.OWN_WORDS}." if own else ".")
                          + (f" Flagged: {store.FIXED_UNCHANGED} since CodeCop listed it; it is not counted as fixed." if said_words.get("flag") else "")
                          + " Not proof: the row's word is unchanged."))
    else:
        recorded, cannot = run_states(root, ch, it, _state(it, state, False), found, st, config)
        for r in recorded:
            said_text.append(f"{r['state']}: {store.words_of(store.status_of(r), r.get('evidence'))}" + (f" ({r['result']})" if r.get("result") else "")
                             + (f"\n{r.pop('_said')}" if r.get("_said") else ""))
        for c in cannot:
            said_text.append((f"{c['state']}: {c['why']}" if c.get("pending") else f"{c['state']}: not proven here: {c['why']}")
                             + ("".join(f"\n  - {x}" for x in c.get("can_do") or [])))
    if said and (blocker is not None or approved is not None or file is not None):
        said_text.append(store.say_entry(recorded[-1], it)["words"] + ".")
    if left_open and recorded:
        said_text.insert(0, store.FIX_OR_ASK)
    # every row of the list at once: a sibling's record is never read as an older record of this row's place
    every = [x for x in doc["items"] if x["id"] != it["id"]] + [it]
    again = store.apply(every, store.load(root), root, bool(st["only_codecop_proof"]), base=ch["base"])[-1]
    return {"item": again, "recorded": recorded, "cannot": cannot, "answer": "\n".join(said_text)}


def _answer(root: Path, ch: dict, it: dict, answer, said: dict) -> tuple[list[dict], list[str]]:
    """A question answered in its form: Claimed (the agent's record, with what it led to). CodeCop then runs it itself
    where it can (again.own_run: a Pattern on its two texts and on near misses of growing length, timed): Shown when its
    run agrees, Problem found when it does not. Where it cannot, the row stays Claimed and the record says why, with what
    CodeCop read (a Time limit's cited line)."""
    from . import again as AG
    if it.get("kind") != "check":
        raise ProveError("`answer` goes with a question (an id k_...) or a query row that reads; prove other rows, or say found")
    try:
        got = AG.answer_of(it["check"], answer, root, (it.get("detail") or {}).get("enters") or "")
    except ValueError as e:
        raise ProveError(f"Not recorded: {e}.") from e
    if it["check"] in store.rules.RESULT_FORMS:     # a Filters or Case answer says what it led to in its own fields (result, found / why)
        found, because = store.rules.filter_found(got, it["check"])
        if said and said.get("found") != found:
            raise ProveError(f"Not recorded: the answer's `result` is {got['result']!r} and `found` beside it is {said.get('found')!r}: say one thing "
                             "(result as intended = found nothing; fixed = fixed; left = left), or leave the outer `found` out")
        if not said:
            try:
                said = store.found_of(found, because or "see the answer")
            except ValueError as e:
                raise ProveError(f"Not recorded: {e}.") from e
    if not said:
        raise ProveError("Not recorded: say what the question led to with the answer: found (nothing, fixed or left) and because (one line); "
                         "not worth doing: skip with the reason")
    summary = "; ".join(f"{k}: {v}" for k, v in got.items())[:600]
    own = AG.own_run(root, it, got)
    cross = {"cross": {"codecop": own["result"][:600], "flags": []}} if own["outcome"] is None and own["result"] else {}
    recs = [store.proof(root, ch, it, AG.STATE, basis="claimed", by="agent", evidence={"answer": got, **cross}, result=summary, **said)]
    words = [f"Claimed (your answer): {it['what'][:120]}"]
    if own["outcome"] is not None:
        recs.append(own_record(root, ch, it, got, own))
        words.append(("Shown" if own["outcome"] == "holds" else "Problem found") + f": {own['result']}")
    elif own["result"]:
        words.append(own["result"].replace("the agent's word", "your word"))
    return recs, words + [store.say_entry(recs[0], it)["words"] + "."]


def own_record(root: Path, ch: dict, it: dict, got: dict, own: dict) -> dict:
    """CodeCop's own run of an answered question as a record beside the agent's: Shown, or a problem found."""
    from . import again as AG
    return store.proof(root, ch, it, AG.STATE, basis="shown", by="codecop", outcome=own["outcome"],
                       evidence={"answer": got, **({"rerun": own["rerun"]} if own.get("rerun") else {})}, result=own["result"][:600])


def rerun_answer(root: Path, ch: dict, it: dict) -> dict | None:
    """A pull-request job: an answer that came with the change (Claimed) is run again by CodeCop where it can (a Pattern).
    The record written, or None when CodeCop cannot run it here."""
    from . import again as AG
    p = next((p for p in it.get("proof") or [] if p.get("state") == AG.STATE), None)
    got = ((p or {}).get("evidence") or {}).get("answer")
    if it.get("check") != "pattern" or not isinstance(got, dict) or (p or {}).get("status") != "claimed":
        return None
    own = AG.own_run(root, it, got)
    return own_record(root, ch, it, got, own) if own["outcome"] is not None else None


def _not_from_change(root: Path, ch: dict, because: str) -> None:
    """A `left` with the reason class "not from this change" stands without the user only when the lines it cites are lines
    the change did not touch. Raises ProveError otherwise."""
    from . import again as AG
    refs = AG.cites(because)
    if not refs:
        raise ProveError("Not recorded: \"not from this change\" needs the lines where the problem is, so CodeCop can check the change "
                         "did not touch them: because \"not from this change: src/app.py:42 ...\". " + store.rules.NOT_FROM_NEXT)
    by_path = {f["path"]: f for f in ch.get("files") or []}
    for path, lines in refs:
        parts = [x for x in Path(path).parts if x not in (".", "")]
        rel = next(("/".join(parts[i:]) for i in range(len(parts)) if (root.joinpath(*parts[i:])).is_file()), None)
        if rel is None and parts and ".." not in parts:     # leading folders left out (`openai_stt.py:690`): one tracked file ends so
            tail = "/" + "/".join(parts)
            hits = [f for f in CH.git(root, "ls-files", "-z", ok=True).split("\0") if f.endswith(tail)]
            rel = hits[0] if len(hits) == 1 else None
        if rel is None:
            raise ProveError(f"Not recorded: {path} is not a file of this repository, so CodeCop cannot check the change did not touch it. "
                             + store.rules.NOT_FROM_NEXT)
        f = by_path.get(rel)
        for part in lines.split(","):
            a, _, b = part.partition("-")
            if f is not None and a.isdigit() and CH.touched(f, int(a), int(b) if b.isdigit() else int(a)):
                raise ProveError(f"Not recorded: {rel}:{part} is a line this change touched, so the problem is in your change. "
                                 + store.rules.NOT_FROM_NEXT)


def _figures(root: Path, ch: dict, it: dict, figures, said: dict, config: dict) -> tuple[list[dict], list[str]]:
    """A query row's answer (the agent's measurement at three sizes): CodeCop computes the limit (rules.limit_of) against the
    row's budget and expected value. Claimed, never Shown; Problem found when the limit is below the expected value. The
    sandbox flags (again.figures_cross) stand beside it."""
    from . import again as AG
    if it.get("kind") != "query" or (it.get("detail") or {}).get("statement") not in ("select", None):
        raise ProveError("a query's sizes go with a query row that reads (a new or edited SELECT)")
    spec = (it.get("detail") or {}).get("limit") or {}
    if spec.get("nothing"):
        raise ProveError(store.rules.NOTHING_GROWS.format(why=spec.get("why") or "every table is reached by a unique key"))
    try:
        got = store.rules.figures_of(figures, spec)
    except ValueError as e:
        raise ProveError(f"Not recorded: {e}.") from e
    sandbox = None
    for p in it.get("proof") or []:     # CodeCop's own measurement of the row, when there is one
        path = (p.get("evidence") or {}).get("ask_path")
        if p.get("basis") == "shown" and path:
            try:
                import json
                sandbox = (json.loads(Path(path).read_text()).get("evidence") or {}).get("baseline")
            except (OSError, ValueError):
                sandbox = None
            break
    try:
        from .. import statedsizes
        stated = statedsizes.load(root, None, config)
    except Exception:       # noqa: BLE001 -- no stated sizes: that flag is not raised
        stated = {}
    cross = AG.figures_cross(got, sandbox, stated)
    lim = store.rules.limit_of(got, spec)
    line = store.rules.figures_words(got, cross, lim, spec)
    outcome = store.rules.limit_outcome(lim) or "holds"
    rec = store.proof(root, ch, it, IT.FIGURES, basis="claimed", by="agent", outcome=outcome,
                      evidence={"figures": got, "cross": cross, "limit": lim}, result=line[:600], **said)
    tail = (" The limit is below the expected value: the row reads Problem found until a fix measures above it (answer again "
            "after the fix), or your user approves it." if outcome == "does_not_hold" else "")
    return [rec], ["Sizes recorded (Claimed: CodeCop did not run them itself): " + line + tail]


SQL_WORDS = {"select", "from", "where", "group", "order", "limit", "having", "join", "left", "right", "inner", "outer", "union",
             "with", "null", "case", "when", "then", "else", "end", "and", "not", "like", "between", "distinct", "count", "values",
             "into", "insert", "update", "delete", "true", "false", "desc", "asc", "using", "over", "partition", "string", "nullable",
             "final", "prewhere", "settings", "cast", "ifnull", "coalesce"}


def plausible(given: str, read: str) -> tuple[bool, list[str]]:
    """Whether a statement the agent gave plausibly is the one this code sends: the names CodeCop did read in it (tables,
    columns, aliases, functions outside the parts it could not follow) are mostly there. (ok, the names missing)."""
    import re
    fixed = re.sub(r"«[^«»]*»", " ", read or "")
    fixed = re.sub(r"'(?:[^'\\]|\\.)*'", " ", fixed)
    names = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", fixed)} - SQL_WORDS
    if len(names) < 3:
        return True, []
    have = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", given)}
    missing = sorted(names - have)
    return len(missing) <= 0.4 * len(names), missing


def _sent(root: Path, ch: dict, it: dict, got: dict, found: dict) -> tuple[dict, str]:
    """The statement as the app sends it, for a row CodeCop could not read whole: checked (one statement CodeCop can read,
    a read, plausibly this code's), then recorded (Claimed, the agent's) and used for everything after. With no statement
    and a reason: recorded, and the row still asks for its sizes (or a skip, which reads Not measured)."""
    d = it.get("detail") or {}
    if d.get("statement") not in ("select", None):
        raise ProveError("the statement as sent goes with a query row that reads (a new or edited SELECT)")
    site = (found["ctx"]["sites"].get(it["id"]) or {}).get("site") or {}
    read = site.get("read_sql") or site.get("sql") or ""
    if got["sql"]:
        from ..assist import _parse, statement_kind
        tree, _why = _parse(got["sql"], d.get("engine") or site.get("engine") or "postgres")
        if tree is None:
            raise ProveError("Not recorded: CodeCop cannot read what you gave as one SQL statement. Give the whole statement exactly as "
                             "the app sends it (one statement; ? or the driver's marker where a value is bound), nothing around it")
        if statement_kind(tree) != "select":
            raise ProveError("Not recorded: what you gave is not a read (SELECT); give the statement this row's code sends")
        ok, missing = plausible(got["sql"], read)
        if not ok:
            raise ProveError(f"Not recorded: this does not look like the statement `{it.get('symbol') or it['what']}` sends: "
                             f"{', '.join(missing[:6])} from its code are not in it. Give the statement this code sends")
        result = "the statement as the app sends it, given by the agent" + (f" ({got['how']})" if got.get("how") else "")
    else:
        result = f"the agent says the statement cannot be had ({got['why']}); CodeCop could not read it itself"
    rec = store.proof(root, ch, it, store.rules.SENT_STATE, basis="claimed", by="agent", evidence={"sent": got}, result=result[:600])
    return rec, ("Statement recorded as the app sends it." if got["sql"] else
                 f"Recorded: {result}. The row still asks for its sizes: measure them as the app sends the query and name what "
                 "grows in `grows` (CodeCop computes the limit from your numbers), or skip it with the reason (it reads Not measured).")


def _after_sent(it: dict) -> str:
    """What CodeCop reads in the statement now, and the next step."""
    spec = (it.get("detail") or {}).get("limit") or {}
    if it.get("not_checked") and not spec.get("grows"):
        return ""
    if spec.get("gap"):
        return " CodeCop still cannot read it whole: " + spec["gap"] + "."
    if spec.get("nothing"):
        return f" CodeCop reads it now: nothing grows ({spec.get('why')}); no sizes are asked."
    return (f" CodeCop reads it now: it grows with {spec.get('grows') or 'what you name'}" + (f" ({spec['why']})" if spec.get("why") else "")
            + ". Next: prove {item} and CodeCop runs it at three sizes where it can; where it cannot, it says why and you answer the sizes.")


def _base_fingerprint(root: Path, ch: dict, it: dict) -> str:
    """The fingerprint the unlisted item had at the base (its function's text there, else the file's), so a `fixed` on
    code the change did not touch is flagged."""
    import hashlib
    from . import change as CH
    text = CH.base_text(root, ch, {"path": it["file"], "status": "modified"})
    if text is None:
        return ""
    lines = (it.get("detail") or {}).get("lines")
    if lines:
        now = IT._fn_text(root, it["file"], lines[0], lines[1])
        flat = " ".join(now.split())
        return IT.sha("code", flat)[:16] if flat and flat in " ".join(text.split()) else ""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def run_states(root: Path, ch: dict, it: dict, states: list[str], found: dict, st: dict, config: dict) -> tuple[list[dict], list[dict]]:
    """CodeCop's own run or read of these states of one row: (the records written, what could not be proven and why)."""
    recorded: list[dict] = []
    cannot: list[dict] = []
    fn = {"query": _query, "loop": _loop, "model_call": _model, "screen": _screen, "code": _code, "check": _check}[it["kind"]]
    for r in fn(root, ch, it, states, found, st, config):
        if "cannot" in r:
            cannot.append(r["cannot"])
        else:
            recorded.append(store.proof(root, ch, it, r["state"], basis=r["basis"], by="codecop", outcome=r.get("outcome", "holds"),
                                        evidence=r.get("evidence") or {}, result=r.get("result") or ""))
            if r.get("said"):       # where CodeCop ran it, when that is worth a line (hostedsizes); not part of the record
                recorded[-1]["_said"] = r["said"]
    return recorded, cannot


# ---- per kind -----------------------------------------------------------------------------------------------------------

FIGURES_CAN = ["measure it at the row's three sizes and answer: prove {item, answer: {grows, statement, command, sizes: [{size, rows, "
               "data, runs, p50_ms, p95_ms, rows_returned, result_bytes, temp_bytes, plan}]}} (Claimed; CodeCop computes the limit)",
               "or skip it with the reason"]


def _query(root, ch, it, states, found, st, config) -> list[dict]:
    from . import sandbox
    if (it.get("detail") or {}).get("statement") == "pasted":      # a request value pasted into SQL: CodeCop reads the line
        from . import pasted
        return [pasted.check(root, it)]
    rest = [s for s in states if s != IT.FIGURES]
    # the MCP call times out at about 60 s: the runner is waited for less when this call also runs the other states here
    out = [_sizes(root, it, found, st, config, wait_s=None if not rest else 25.0)] if IT.FIGURES in states else []
    return out + (sandbox.prove_query(root, it, rest, found, st, config) if rest else [])


def _sizes(root, it, found, st, config, wait_s: float | None = None) -> dict:
    """A new read's three sizes, run by CodeCop in its sandbox (sizes.py): Shown, with CodeCop's limit; Problem found when
    the limit is below the expected value. Where it cannot, why in plain words, and the agent measures them. Signed in to
    a console (hostedsizes.where), the sandbox is CodeCop's runner's; this machine's when the runner cannot take it."""
    from . import hostedsizes as HS, sizes as SZ
    spec = (it.get("detail") or {}).get("limit") or {}
    if spec.get("gap"):
        return {"cannot": {"state": IT.FIGURES, "why": spec["gap"] and "CodeCop could not read the whole statement yet ("
                           + spec["gap"] + ")", "can_do": [store.rules.sent_call(it["id"]), "or skip it with the reason"]}}
    runner = ""         # why CodeCop's runner did not measure it, when it was asked
    if HS.where(st) == "hosted":
        try:
            req = SZ.prepare(root, it, found, st, config)
        except SZ.Cannot as e:
            return {"cannot": {"state": IT.FIGURES, "why": f"CodeCop could not run the sizes itself: {e}", "can_do": FIGURES_CAN}}
        h = HS.measure(root, it, req, wait_s=HS.WAIT_S if wait_s is None else wait_s)
        if h["state"] == "pending":
            return {"cannot": {"state": IT.FIGURES, "pending": True, "why": HS.PENDING, "can_do": HS.PENDING_CAN_DO}}
        if h["state"] == "cannot":
            return {"cannot": {"state": IT.FIGURES, "why": f"CodeCop could not run the sizes itself: {h['why']}", "can_do": FIGURES_CAN}}
        if h["state"] == "done":
            try:
                got = SZ.finish(it, req, h["answer"])
            except SZ.Cannot as e:
                return {"cannot": {"state": IT.FIGURES, "why": f"CodeCop could not run the sizes itself: {e}", "can_do": FIGURES_CAN}}
            got["run"]["where"] = "runner"
            return {**HS.shown(it, got), "said": HS.ON_RUNNER}
        runner = h["why"]
    try:
        got = SZ.run(root, it, found, st, config)
    except SZ.Cannot as e:
        return {"cannot": {"state": IT.FIGURES, "why": f"CodeCop could not run the sizes itself: "
                           + (f"CodeCop's runner could not take it ({runner}), and on this machine: " if runner else "") + str(e),
                           "can_do": FIGURES_CAN}}
    except Exception as e:      # noqa: BLE001 -- a failure of CodeCop's own run is said; the agent can still measure
        return {"cannot": {"state": IT.FIGURES, "why": f"CodeCop's own run of the sizes stopped ({type(e).__name__}: {str(e)[:200]})",
                           "can_do": FIGURES_CAN}}
    return {**HS.shown(it, got), **({"said": f"Measured on this machine: CodeCop's runner could not take it ({runner})."} if runner else {})}


def _check(root, ch, it, states, found, st, config) -> list[dict]:
    from . import again as AG
    form = AG.FORMS.get(it.get("check") or "") or {}
    return [{"cannot": {"state": s, "why": "a question is answered by you, in its form", "can_do": [
        "answer it: prove {item, answer: {" + ", ".join(form) + "}, found, because}; run it where you can, say ran: no with the file:line you read where you cannot",
        "or skip it with the reason"]}} for s in states]


def _loop(root, ch, it, states, found, st, config) -> list[dict]:
    from .. import loopcount
    p = (found["ctx"]["sites"].get(it["id"]) or {}).get("pattern") or {}
    state = states[0]
    try:
        got = loopcount.small_count(p, root, None, found["ctx"].get("inventory"), int(st["loop_bound_items"]))
    except Exception:       # noqa: BLE001 -- a loop the reader cannot follow is not bounded by what was read
        got = None
    lp = (p.get("loops") or [{}])[0]
    if got:
        return [{"state": state, "basis": "read", "result": f"bounded: at most {got[0]:,} item{'s' if got[0] != 1 else ''} ({got[1]})",
                 "evidence": {"lines": [_line(root, lp.get("file") or it["file"], lp.get("line") or it["line"])]}}]
    over = f" of `{lp['over']}`" if lp.get("over") else ""
    return [{"cannot": {"state": state, "why": f"the code read does not bound the loop{over} ({it['where']}), and the batched form is not measured by `prove` yet",
                        "can_do": ["bound the items in the code (a literal list, a LIMIT on the statement that feeds it, a page size) and run this again",
                                   "write the batched form (one statement for all items); the full repo scan measures a loop against its batch",
                                   "or skip it with the reason (for example where the count is bounded outside this code)"]}}]


def _model(root, ch, it, states, found, st, config) -> list[dict]:
    from ..kinds.llm import settings_of as llm_settings, timeouts as TO
    s = found["ctx"]["llm"].get(it["id"]) or {}
    lst = llm_settings((config.get("kinds") or {}).get("llm"))
    rd = TO.Reader(root, lst)
    try:
        cl = rd.client(s)
    except Exception as e:      # noqa: BLE001
        cl = {"not_read": f"reading stopped ({type(e).__name__})"}
    try:
        chain = rd.chain(s)
    except Exception:       # noqa: BLE001
        chain = []
    send = (cl.get("file") or (s.get("via") or s).get("file") or it["file"], cl.get("line") or (s.get("via") or s).get("line") or it["line"])
    here = [_line(root, send[0], send[1])]
    out = []
    unread = cl.get("not_read") or (cl.get("value_unknown") if isinstance(cl.get("value_unknown"), str) else "") or \
        ("the client's default timeout is not known" if cl.get("timeout_unknown") or cl.get("value_unknown") else "")
    for state in states:
        if state == "timeout":
            if unread:
                out.append({"cannot": {"state": state, "why": f"the client was not read: {unread}",
                                       "can_do": ["set the timeout on the call or the client where the request is sent, then run this again",
                                                  "or skip it, naming where the timeout is set"]}})
            elif cl.get("has_timeout"):
                t = cl.get("timeout")
                out.append({"state": state, "basis": "read", "evidence": {"lines": here},
                            "result": (f"{t:g} s" if isinstance(t, (int, float)) else "a timeout") + f" ({cl.get('timeout_from') or 'read from the code'}; {cl.get('words') or cl.get('id') or 'client'})"})
            else:
                out.append({"state": state, "basis": "read", "outcome": "does_not_hold", "evidence": {"lines": here},
                            "result": f"no timeout on this call ({cl.get('words') or cl.get('id') or 'client'}: {cl.get('timeout_from') or 'none set'})"})
        elif state == "bounded retries":
            own = [c for c in chain if c.get("what") != "fallback loop"]
            lines = here + [_line(root, c["file"], c["line"]) for c in own if c.get("file") and c.get("line")]
            open_ended = [c for c in own if not c.get("attempts")]
            if open_ended:
                c = open_ended[0]
                out.append({"state": state, "basis": "read", "outcome": "does_not_hold", "evidence": {"lines": lines},
                            "result": f"the code's own retry at {c.get('file')}:{c.get('line')} has no attempt limit that was read"})
            elif unread and not own:
                out.append({"cannot": {"state": state, "why": f"the client's own retries were not read: {unread}",
                                       "can_do": ["skip it, naming where retries are bounded"]}})
            else:
                sdk = int(cl.get("retries") or 0) if not unread else 0
                total = sdk + 1
                for c in own:
                    total *= int(c["attempts"])
                parts = [f"the client retries {sdk} time{'s' if sdk != 1 else ''} ({cl.get('retries_from') or 'library default'})"] if not unread else []
                parts += [f"{c.get('what') or 'own retry'} x{c['attempts']} at {c.get('file')}:{c.get('line')}" for c in own]
                out.append({"state": state, "basis": "read", "evidence": {"lines": lines}, "result": f"at most {total} attempt{'s' if total != 1 else ''}: " + "; ".join(parts)})
        else:       # output size bounded
            cap = s.get("cap")
            if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
                out.append({"state": state, "basis": "read", "evidence": {"lines": [_line(root, s.get("file") or it["file"], s.get("line") or it["line"])]},
                            "result": f"output limit {cap:,} tokens" + (f" ({s['cap_from']})" if isinstance(s.get("cap_from"), str) else "")})
            elif s.get("cap_given"):
                out.append({"state": state, "basis": "read", "evidence": {"lines": [_line(root, s.get("file") or it["file"], s.get("line") or it["line"])]},
                            "result": f"an output limit is passed ({s.get('cap_key') or 'max_tokens'}); its value is set outside the lines read"})
            elif s.get("embedding") or s.get("api") == "embeddings":
                out.append({"state": state, "basis": "read", "evidence": {"lines": here}, "result": "an embeddings request: its reply is a fixed-size vector"})
            else:
                out.append({"state": state, "basis": "read", "outcome": "does_not_hold",
                            "evidence": {"lines": [_line(root, s.get("file") or it["file"], s.get("line") or it["line"])]},
                            "result": "no output limit read on the request (max_tokens or its equivalent)"})
    return out


def _screen(root, ch, it, states, found, st, config) -> list[dict]:
    from ..uirender import profile as RP
    e = found["ctx"]["elements"].get(it["id"]) or {}
    prof = RP.load(store.profile_out(root))
    can = ["record it yourself (a GIF, PNG, WebM or MP4 of the element in that state) and attach it: prove with `file` and `state` (it counts as Claimed)",
           "or skip it with the reason"]
    if not prof or not prof.get("targets"):
        why = "this repository has no render profile, so CodeCop cannot render the element itself yet"
        return [{"cannot": {"state": s, "why": why, "can_do": can + ["a render profile is built by a pull request check or the full repo scan's "
                                                                    "frontend part (paid; nothing is started here)"]}} for s in states]
    got = _render(root, it, e, prof, config, ch=ch if "works" in states else None)
    out = []
    for s in states:
        if s != "works" or "cannot" in got:
            why = got["cannot"] if "cannot" in got else f"CodeCop's render shows the element as the page loads; the state `{s}` needs the page brought into it"
            out.append({"cannot": {"state": s, "why": why, "can_do": can}})
        else:
            out.append({"state": s, **got})
    return out


def _render(root: Path, it: dict, e: dict, prof: dict, config: dict, *, ch=None) -> dict:
    """The element rendered in the render sandbox with the generic checks (uirender.run): {basis, outcome, result, evidence}
    or {cannot: why}. The target is the profile's that renders the element's file, or names the element."""
    import json
    from ..kinds.ui import flow
    from ..uirender.run import SAFE_ID, render
    app = str(prof.get("app_dir") or "").strip("/")
    rel = it["file"][len(app) + 1:] if app and it["file"].startswith(app + "/") else it["file"]
    eid = str(e.get("id") or "")
    targets = [t for t in prof.get("targets") or [] if t.get("component") in (rel, it["file"]) or eid[:10] in {str(x)[:10] for x in t.get("elements") or []}]
    if not targets:
        return {"cannot": f"the render profile has no target that shows {it['file']} (it was built before this element, or the page needs a backend)"}
    out_dir = store._ready(root) / "render"
    tid = targets[0]["id"]
    try:
        options = dict(targets=[tid], elements=[{"id": it["id"], "target": tid, "tag": e.get("tag") or "", "label": e.get("label") or ""}],
                       settings=flow.render_settings((config.get("kinds") or {}).get("ui")))
        res = render(root, out_dir, prof, **options)
    except Exception as ex:     # noqa: BLE001
        return {"cannot": f"the render sandbox did not run ({type(ex).__name__}: {str(ex)[:200]})"}
    if not res.get("ok"):
        return {"cannot": f"the render sandbox could not be set up: {res.get('reason') or 'setup failed'}"}
    try:
        doc = json.loads((out_dir / "ui" / "render" / SAFE_ID.sub("_", tid) / "result.json").read_text())
    except (OSError, ValueError):
        return {"cannot": "the render wrote no result"}
    asked = next((a for a in doc.get("asked") or [] if a.get("id") == it["id"]), None) or {}
    if asked.get("state") == "fine":
        from . import visuals
        ui = (config.get("kinds") or {}).get("ui")
        view = next((v for v in doc.get("variants") or [] if v.get("loaded") and v.get("page_shot")
                     and (v.get("visible_keys") is None or asked.get("key") in v["visible_keys"])), {})
        ev = _screen_evidence(root, out_dir, [view.get("page_shot") or {}], ui)
        visuals.capture(root, ch, prof, options, res.get("setup") or {}, view, asked.get("key"), ev, ui)
        return {"basis": "shown", "result": f"rendered at {', '.join(str(w) for w in doc.get('widths') or [])} px; the generic checks found nothing", "evidence": ev}
    if asked.get("state") == "problem":
        el = next((x for x in doc.get("elements") or [] if x.get("key") == asked.get("key")), {})
        problems = el.get("problems") or []
        checks = sorted({p["check"] for p in problems})
        for problem in problems:
            # A page screenshot can show a different viewport or a state before the click.
            ev = _screen_evidence(root, out_dir, problem.get("artifacts") or [], (config.get("kinds") or {}).get("ui"))
            if ev:
                where = f"{problem['width']} px, {problem.get('theme_seen') or problem['theme']}"
                return {"basis": "shown", "outcome": "does_not_hold",
                        "result": f"generic checks failed: {', '.join(checks)}; screenshot: {problem['check']} at {where}", "evidence": ev}
        return {"cannot": "the generic check failed but no usable screenshot of the failure was captured"}
    return {"cannot": f"the element was not rendered ({str(asked.get('reason') or doc.get('reason') or 'not found on the page').replace('_', ' ')})"}


def _screen_evidence(root, out_dir, artifacts, settings):
    from ..uirender import blank
    settings = settings or {}
    for art in artifacts:
        if art.get("kind") != "screenshot" or not art.get("path"):
            continue
        path = (out_dir / art["path"]).resolve()
        if not path.is_relative_to(out_dir.resolve()) or path.suffix != ".png" or not path.is_file():
            continue
        stats = blank.stats(path)
        if not stats or (stats["top_share"] >= settings.get("blank_share", blank.SHARE)
                         and stats["colours"] < settings.get("blank_colours", blank.COLOURS)):
            continue
        return {"file": store.attach(root, path, 1 << 40, [".png"])}
    return {}


def _code(root, ch, it, states, found, st, config) -> list[dict]:
    return [{"cannot": {"state": s, "why": "CodeCop does not run a change's own tests on this machine yet",
                        "can_do": ["run the test that covers it and attach its output or a recording: prove with `file` (it counts as Claimed)",
                                   "or skip it with the reason"]}} for s in states]
