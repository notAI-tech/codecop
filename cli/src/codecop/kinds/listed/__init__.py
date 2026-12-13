"""The listed kind: something that must also be listed somewhere else, and is not ("Must also be listed").

A repository's fix history shows lists that keep being forgotten: a migration file that only runs when it is registered,
a page path that must be in an allowlist. Where a learning from that history (history.py) has such a rule, "every A must
also be listed in B", CodeCop reads both sides itself on every scan and reports each A that B does not name. The model
that wrote the learning only proposed the rule: it is evaluated from the files each time, and a rule under which more
than a small share of the A's would be missing is taken as wrong and not used, so one finding is one entry the list
really lacks.

A full scan reports every missing entry; a scan of a change (`--changed-since`) only the entries of the files the change
adds or touches (a new migration file not registered). Nothing is run and no agent is asked: the finding is read from
the code, says which past fixes it is similar to, and is never called a proven fix.
"""

from __future__ import annotations

from pathlib import Path

from .. import Kind, finding, outcome, register, site_id

REASON = "listed.missing_flag_only"


def change_files(root: Path) -> set[str] | None:
    """The files of the change under scan; None on a full scan."""
    from ... import changed
    ref = (changed.ACTIVE or {}).get("ref")
    if not ref:
        return None
    try:
        return set(changed.changed_lines(Path(root), ref)[1])
    except changed.ChangedError:
        return set()


@register
class Listed(Kind):
    name = "listed"
    label = "Must also be listed"
    one = "entry missing from a list"
    prefix = "ML"
    unit = "list item"
    scoped_sites = True
    items_per_call = 1
    reasons = {REASON: ("not_judged", "not listed where the others of its kind are (read from code, like a past fix here)")}

    def rules(self, ctx, sites):
        from ... import history, learnings as L
        if not history.enabled(ctx.root):
            return []
        store = L.Store(ctx.root, ctx.out_dir)
        out = []
        for m in history.missing_of(Path(ctx.root), store.entries(), only=change_files(ctx.root)):
            out.append({"id": site_id(self.name, m["file"], m["item"], m["rule"]["in"]), "file": m["file"], "line": int(m["line"] or 1),
                        "symbol": m["item"][:120], "listed_in": m["rule"]["in"], "every": m["rule"]["every"], "items": m["items"],
                        "have": m["listed"], "learning": m["learning"], "past": m["title"], "fixes": m["fixes"], "ask": False})
        return out

    def verify(self, ctx, cands):
        out = []
        for c in cands:
            similar = f"Similar to a past fix: {c['past']} ({c['fixes']})"
            what = c["symbol"] if c["symbol"] in c["file"] else f"{c['symbol']} ({c['file']})"
            out.append(finding(
                self.name, id=c["id"], title=f"{what} is not listed in {c['listed_in']}", harm="correctness", severity="medium", confidence="high",
                site={"file": c["file"], "line": c["line"], "symbol": c["symbol"]},
                summary=f"{similar}. {c['have']} of {c['items']} are listed in {c['listed_in']}; this one is not.",
                outcome=outcome(self.name, "not_judged", REASON, source="claimed",
                                evidence={"listed_in": c["listed_in"], "every": c["every"], "listed": c["have"], "of": c["items"],
                                          "learning": c["learning"]},
                                next_step=f"Add it to {c['listed_in']}, or say why it is left out on purpose."),
                extra={"rule": "missing", "similar_to": {"learning": c["learning"], "title": c["past"], "fixes": c["fixes"]}}))
        return out
