"""Statements the code assembles at run time, written out by the agent: `codecop rank --focus assembled`.

A query the rank step rejected as `unresolved_sql` is one the code builds from pieces (optional clauses, a table or
column chosen at run time, a CTE template, a filter tree), a piece of a longer statement, a trigger body, or a statement
over a table the repository does not define. With no pull (or when production's log did not show it) nothing measured
says what it sends, so it ended "could not be judged". This step asks the agent, in small batches, to read the builder
and write the statement the code sends in its usual call, as a concrete, runnable candidate. The sandbox then
measures it like any other candidate; the finding says `sql_from: agent` ("SQL written by the agent from code") and the
choices the agent made (`assembled.choices`), and a win on it is counted apart from load saved in production
(blockers.ASSEMBLED_SQL).

Which queries go: the earlier rank's `unresolved_sql` rejections, except SQL that comes from outside the code (a
parameter of a generic executor: nothing at the site says what runs). Local, free; the agent call is rank's.
"""

from __future__ import annotations

from .blockers import OUTSIDE_CODE, has_fragments

FOCUS = "assembled"
REJECTION_CODE = "unresolved_sql"
# a baseline this much longer than the site's own text is the whole statement a piece belongs to, written by the agent
PIECE_GROWTH = 1.5
PIECE_SLACK_CHARS = 80

FOCUS_TEXT = """
## Focus: statements assembled at run time

Every entry below was examined before and set aside as `unresolved_sql`: its SQL is built at run time, it is one piece of
a longer statement, or it reads a table the repository does not define. This pass exists to resolve them. Read the
function that builds each one and its callers, and return the statement the code really sends as a candidate, runnable
on the sandbox as written:
- Optional clauses, a filter tree or a list of conditions: choose the combination the main caller sends (the request
  path's defaults, the UI's default filters, the organization or tenant scope plus the default time range). Say which
  in `assumptions`.
- A table, column or CTE chosen at run time from a fixed set in the code (a map, an enum, a switch, a constant per
  family or kind): take the one the hottest caller uses. Say which in `assumptions`.
- A CTE template or a query built by appending parts (QueryBuilder `push`, `strings.Builder`, `format!`, string
  concatenation): write the whole statement as it is sent.
- An entry that is only a piece of a longer statement (a fragment pushed into a builder, a CTE body over names the
  statement itself defines, a `.sql` file that is part of another): return the whole statement it belongs to as this
  entry's candidate. When the whole statement is itself another entry of this list, reject this one with `duplicate`
  and a `detail` that starts with `part of <that entry's id>`.
- A trigger or function body that reads `NEW.` or `OLD.` values: it runs once per written row; write it as a standalone
  SELECT with every `NEW.col` and `OLD.col` as a parameter of the column's type, and say `trigger body` in
  `assumptions`.
- A table no migration or schema file defines (another service owns it): assemble its definition from the columns
  the statements read and write and from the structs or models that map it, return it with `inferred: true`, and name
  the guesses in `basis` (column types, indexes the code relies on). Only when nothing in the code shows its columns,
  reject it.
Return every entry you resolve as a candidate, also when you expect it to be cheap: the sandbox measures the statement,
and that measurement, not a guess, decides whether there is anything to gain. When no change is worth testing, return
an empty `variants` list. The first label of `assumptions` is `assembled: ` followed by the choices you made, at most 80
characters. Reject with `unresolved_sql` only what the code truly cannot say: SQL taken from a request, a stored query,
a user's input, or a generic executor's parameter.
"""


def todo(rank_data: dict | None, inventory: dict | None, *, asked_again: bool = True) -> list[str]:
    """The call-site ids of the queries the earlier rank rejected as `unresolved_sql` that the code can tell: every one
    except SQL from outside the code (OUTSIDE_CODE resolutions). In the order the rank listed them. `asked_again`
    False leaves out the ones this pass already answered (their shortlist entry is of this focus): what the run's queue
    still has to ask; the command itself asks about all of them (answers stored before cost nothing)."""
    sites = {s["id"]: s for s in (inventory or {}).get("call_sites") or [] if s.get("id")}
    done = {s.get("id") for s in (rank_data or {}).get("shortlist") or [] if s.get("focus") == FOCUS}
    out = []
    for r in (rank_data or {}).get("rejected") or []:
        if r.get("code") != REJECTION_CODE or r.get("by_rule"):
            continue
        if not asked_again and r.get("id") in done:
            continue
        s = sites.get(r.get("id"))
        if not s or s.get("resolution") in OUTSIDE_CODE or not (s.get("sql") or "").strip():
            continue
        if r["id"] not in out:
            out.append(r["id"])
    return out


def restrict(inventory: dict, ids: list[str] | set[str]) -> dict:
    """The inventory with only the call sites that send the SQL of `ids` (every site of one query, so the shortlist
    keeps its other locations). A copy."""
    by_id = {s["id"]: s for s in inventory.get("call_sites") or [] if s.get("id")}
    hashes = {by_id[i].get("sql_hash") for i in ids if i in by_id}
    out = dict(inventory)
    out["call_sites"] = [s for s in inventory.get("call_sites") or [] if s.get("sql_hash") in hashes]
    return out


def label(cand: dict, site: dict | None) -> dict:
    """What a candidate this pass returned says about where its SQL comes from: `sql_from` `agent` when the site's SQL
    has run-time parts the agent filled (or the agent wrote the whole statement a piece belongs to); otherwise the code's
    own text stood (the definitions were what was missing) and no `sql_from` is set here. `assembled` {by, written,
    choices}: the choices it made, as its labels."""
    sql = " ".join(((site or {}).get("sql") or "").split())
    base = " ".join((cand.get("baseline_sql") or "").split())
    # binds are always rewritten ({name:type}): only run-time parts filled, or a piece grown into its whole statement,
    # make the text the agent's
    written = has_fragments(sql) or len(base) > PIECE_GROWTH * len(sql) + PIECE_SLACK_CHARS
    choices = [a for a in cand.get("assumptions") or [] if isinstance(a, str)][:4]
    out = {"assembled": {"by": "agent", "written": bool(written), "choices": choices}}
    if written:
        out["sql_from"] = "agent"       # otherwise observed.sql_from_of decides from the call site, as for any candidate
    return out
