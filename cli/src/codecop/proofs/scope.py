"""Scope facts: which column limits each table's rows to one tenant (an organisation, a workspace, an account, a user).

    mine(tables, sites)          facts from the schema and the statements discover read: a scope-named column on the table
                                 that most statements on it compare with a bound value (direct); the column alone when no
                                 statement can be read (column); a `<parent>_id` that leads to a table with a fact
                                 (parent); a table with no such column and no parent link (shared, a guess); else unsure
    has_tenants(facts)           whether the repository has tenants at all (no: everything here stays silent)
    stored(root)                 the facts kept as learnings: `expect` notes with value {"scope": ...} (rules.clean_scope),
                                 the console's when connected, and the owner's tenancy rule (a `decision` learning)
    record(root, mined)          a mined fact kept as a guess, never over a person's; a changed guess revised
    facts_for(root, inv, tables) what the tenant check uses: stored facts, then mined ones for tables nobody recorded
    asks(...)                    a table a new query reads with no fact and none mined: one missing expected value
    write_note(st, args, ...)    `note {kind: "expect", item: "<table>", item_kind: "table", scope: "<column>" | "shared"
                                 | "<column> -> <table>.<column>", source}`: the answer to that ask

A guess reads "guess" until a person confirms it on the console's Knowledge page (Confirm / Change / Not scoped) or the
agent records what its user said (source user). Nothing here runs repository code: the inventory is discover's.
"""

from __future__ import annotations

import collections
import re
from pathlib import Path

from . import rules

# a column naming who owns the row: an account (tenant, organisation, workspace, team, ...) or a person (user, owner)
SCOPE = re.compile(r"^(?:tenant|org|organization|organisation|account|workspace|team|company|project|space|namespace|owner|user)"
                   r"(?:_?id|_uuid|Id|Uuid|ID)$", re.I)
RANK = ["tenant", "org", "organization", "organisation", "workspace", "team", "account", "company", "project", "space", "namespace",
        "owner", "user"]
TENANT_KIND = {"tenant", "org", "organization", "organisation", "workspace", "team", "account", "company", "project", "space", "namespace"}
BOUND = r"(?:«[^»]*»|\$\d+|\?|:\w+|%s|%\(\w+\)s|@\w+|\{[^}]*\}|sqlc\.\w+\([^)]*\))"
PRED = re.compile(r"(?:\"?(\w+)\"?\.)?\"?(\w+)\"?\s*(?:=|==|\bIN\b|= ANY)\s*\(?\s*(" + BOUND + r")", re.I)
FROMJ = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO|DELETE\s+FROM)\s+(?:ONLY\s+)?\"?(?:\w+\"?\.\"?)?(\w+)\"?(?:\s+(?:AS\s+)?\"?(\w+)\"?)?", re.I)
KW = {"where", "on", "set", "join", "left", "right", "inner", "outer", "group", "order", "limit", "using", "values", "select", "returning",
      "cross", "full", "union", "as", "and", "or", "for", "with", "having", "lateral", "natural", "offset"}
IDCOL = re.compile(r"^(\w+?)(?:_id|Id|_uuid)$")
DIRECT_SHARE = 0.25         # a scope-named column at least this share of a table's statements compare: the table's scope
DIRECT_MIN = 2              # ... and at least this many of them
TENANT_TABLES_MIN = 2       # a repository has tenants when at least this many tables have a direct fact
COLUMN_TABLES_MIN = 5       # ... or this many have a tenant, user or owner column (queries a builder writes cannot be read)


def _stem(col: str) -> str:
    return re.sub(r"(_?id|_uuid|Id|Uuid|ID)$", "", col).lower()


def _rank(col: str) -> int:
    s = _stem(col)
    return RANK.index(s) if s in RANK else 99


def _uses(tables: dict[str, list[str]], sites: list[dict]) -> dict:
    """{table: {n: statements read, cols: Counter of scope-relevant columns compared with a bound value}}."""
    lower = {k.lower(): k for k in tables}
    uses: dict = collections.defaultdict(lambda: {"n": 0, "cols": collections.Counter()})
    for c in sites or []:
        sql = c.get("sql") or ""
        if not sql or c.get("is_test"):
            continue
        head = sql.lstrip()[:10].upper()
        if not re.match(r"(SELECT|UPDATE|DELETE|WITH)", head):
            continue
        alias: dict[str, str] = {}
        for m in FROMJ.finditer(sql):
            t, a = m.group(1), m.group(2)
            if t.lower() in lower:
                alias[t.lower()] = lower[t.lower()]
                if a and a.lower() not in KW:
                    alias[a.lower()] = lower[t.lower()]
        ts = set(alias.values()) | {lower[str(t).split(".")[-1].lower()] for t in (c.get("tables") or []) if str(t).split(".")[-1].lower() in lower}
        if not ts:
            continue
        preds: dict[str, set] = collections.defaultdict(set)
        for m in PRED.finditer(sql):
            q, col = (m.group(1) or "").lower(), m.group(2)
            if q and q in alias:
                preds[alias[q]].add(col)
            elif not q:
                for t in ts:
                    if col in tables.get(t, []):
                        preds[t].add(col)
        for t in ts:
            u = uses[t]
            u["n"] += 1
            for col in preds.get(t, ()):
                u["cols"][col] += 1
    return uses


def _parent_of(col: str, names: dict[str, str], facts: dict, me: str) -> str | None:
    """The table a `<x>_id` column names, when one table matches it plainly (x, xs, xes, x->ies) or, failing that, exactly one
    table starts or ends with it; None when no table, or more than one, could be it."""
    m = IDCOL.match(col)
    if not m:
        return None
    base = _snake(m.group(1)).replace("_", "")
    if not base or base == "":
        return None
    plain = [real for low, real in names.items() if low.replace("_", "") in (base, base + "s", base + "es", base[:-1] + "ies" if base.endswith("y") else base)]
    plain = [t for t in plain if t != me]
    if len(plain) == 1:
        return plain[0]
    if plain:
        return None
    if len(base) <= 3:
        return None
    loose = [real for low, real in names.items() if real != me and (low.replace("_", "").startswith(base) or low.replace("_", "").endswith(base))
             and facts.get(real) and facts[real].get("column")]
    return loose[0] if len(loose) == 1 else None


def _snake(name: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or "")).lower()


def mine(tables: list[dict], sites: list[dict]) -> dict[str, dict]:
    """{table: fact} from discover's tables ({name, columns: [{name}]}) and call sites ({sql, tables, is_test}). A fact is
    {table, column | via | shared, source: "code", basis, how: direct | column | parent | shared} or {table, how: "unsure",
    basis} when the code does not say."""
    cols = {}
    for t in tables or []:
        name = str(t.get("name") or "").split(".")[-1]
        if not name or t.get("test_only"):
            continue
        cols[name] = [str(c.get("name") or "") for c in t.get("columns") or [] if c.get("name")]
    uses = _uses(cols, sites)
    out: dict[str, dict] = {}
    for t, cs in cols.items():
        cands = sorted([c for c in cs if SCOPE.match(c)], key=_rank)
        u = uses.get(t) or {"n": 0, "cols": {}}
        n = int(u["n"])
        best = None
        for c in cands:
            k = int(u["cols"].get(c, 0))
            if k >= DIRECT_MIN and n and k / n >= DIRECT_SHARE:
                best = {"table": t, "column": c, "source": "code", "how": "direct", "basis": f"{k} of {n} queries on it compare it"}
                break
        if best is None and cands:
            stems = {_stem(c) for c in cands}
            if len(stems) > 1 and not stems & TENANT_KIND:
                # a user column and an owner column side by side, nothing read compares either: a person says which
                best = {"table": t, "how": "unsure", "basis": f"it has {', '.join(cands[:3])} and no query read compares one of them"}
            else:
                c = cands[0]
                best = {"table": t, "column": c, "source": "code", "how": "column",
                        "basis": f"the column `{c}`; {int(u['cols'].get(c, 0))} of {n} queries read compare it"}
        if best is not None:
            out[t] = best
    names = {t.lower(): t for t in cols}
    # a column guess the queries do not compare, beside a `<parent>_id` they do compare (gitea's `repo_id` beside
    # `owner_id`): the rows are owned through that parent
    for t, f in list(out.items()):
        if f.get("how") != "column":
            continue
        u = uses.get(t) or {"n": 0, "cols": {}}
        for c in sorted(cols[t], key=lambda c: -int(u["cols"].get(c, 0))):
            k = int(u["cols"].get(c, 0))
            par = _parent_of(c, names, out, t) if IDCOL.match(c) and not SCOPE.match(c) else None
            pf = out.get(par or "") or {}
            if par and pf.get("column") and k >= DIRECT_MIN and k / max(u["n"], 1) >= DIRECT_SHARE:
                out[t] = {"table": t, "via": f"{c} -> {par}.{pf['column']}", "source": "code", "how": "parent",
                          "basis": f"{k} of {u['n']} queries on it compare `{c}`, which leads to `{par}`"}
                break
    for _ in range(2):      # a parent's parent: `message_chains.message_id -> messages`, whose `app_id` leads to `apps`
        for t, cs in cols.items():
            if t in out:
                continue
            for c in [c for c in cs if IDCOL.match(c) and c.lower() != "id"]:
                par = _parent_of(c, names, out, t)
                pf = out.get(par or "") or {}
                col = pf.get("column") or (str(pf.get("via") or "").split(" -> ")[0] if pf.get("via") else "")
                if par and col:
                    out[t] = {"table": t, "via": f"{c} -> {par}.{col}", "source": "code", "how": "parent",
                              "basis": f"`{c}` leads to `{par}`, whose rows `{col}` limits"}
                    break
    for t, cs in cols.items():
        if t in out:
            continue
        ids = [c for c in cs if IDCOL.match(c) and c.lower() not in ("id",)]
        if not ids:
            out[t] = {"table": t, "shared": True, "source": "code", "how": "shared",
                      "basis": "no column names a tenant, a user or an owner, and none leads to a table that does"}
        else:
            out[t] = {"table": t, "how": "unsure", "basis": f"it has {', '.join(ids[:3])}, and none leads plainly to a table with a tenant column"}
    return out


def has_tenants(facts: dict[str, dict]) -> bool:
    """Whether the repository has tenants: at least TENANT_TABLES_MIN tables limited by a column that queries compare
    (mined), or any fact a person gave or confirmed."""
    direct = sum(1 for f in facts.values() if f.get("how") == "direct")
    column = sum(1 for f in facts.values() if f.get("how") == "column")
    said = any(f.get("source") == "user" or f.get("confirmed_by") for f in facts.values() if f.get("column") or f.get("via"))
    return direct >= TENANT_TABLES_MIN or direct + column >= COLUMN_TABLES_MIN or said


# ---- kept as learnings ------------------------------------------------------------------------------------------------

def _store(root: Path):
    from .. import learnings as L, statedir
    st = L.Store(root, statedir.out_dir(Path(root), migrate=False))
    st.load()
    return st


def _entries(root: Path) -> list[dict]:
    try:
        return [e for e in _store(root).entries() if e.get("status") == "active" and e.get("kind") == "expect"
                and rules.clean_scope(e.get("value"))]
    except Exception:       # noqa: BLE001 -- no store: nothing recorded
        return []


def stored(root: Path | None, with_console: bool = True) -> dict[str, dict]:
    """{table (lower case): scope fact} kept for this repository: notes here, then the console's (a person's fact there wins
    over a guess here), then the owner's tenancy rule (confirmed facts for its tables). Each fact carries `id` (its note)."""
    if root is None:
        return {}
    out: dict[str, dict] = {}
    for e in _entries(root):
        s = rules.clean_scope(e["value"])["scope"]
        if e.get("basis") == "user" and s.get("source") != "user" and not s.get("confirmed_by"):
            s["confirmed_by"] = "a person"
        out[s["table"].lower()] = {**s, "id": e["id"]}
    if with_console:
        for e in _console(root):
            s = rules.clean_scope(e.get("value"))
            if not s:
                continue
            s = s["scope"]
            here = out.get(s["table"].lower())
            if here is None or (rules.scope_guess(here) and not rules.scope_guess(s)):
                out[s["table"].lower()] = {**s, "id": e.get("id") or "", "from": "console"}
    try:
        from .. import learnings as L
        rules_ = L.tenancy_rules(_store(root).entries())
    except Exception:       # noqa: BLE001
        rules_ = []
    for r in rules_:
        if not r.get("must"):
            continue
        for t in r.get("tables") or []:
            key = str(t).split(".")[-1].lower()
            if key not in out or rules.scope_guess(out[key]):
                out[key] = {"table": str(t).split(".")[-1], "column": r["column"], "source": "user", "basis": "the owner's tenancy rule",
                            "confirmed_by": "the owner's tenancy rule", "id": r.get("id") or ""}
    return out


def _console(root: Path) -> list[dict]:
    try:
        from . import expectremote
        con = expectremote.of(root)
        return con.scope_entries() if con is not None and hasattr(con, "scope_entries") else []
    except Exception:       # noqa: BLE001 -- the console is away: the local facts stand
        return []


def _value(f: dict) -> dict:
    keep = {k: f[k] for k in ("table", "column", "via", "shared", "source", "basis", "confirmed_by", "guard") if f.get(k) not in (None, "")}
    return rules.clean_scope({"scope": keep}) or {}


def record(root: Path, mined: dict[str, dict], tables: list[str] | None = None, by: str = "codecop") -> int:
    """Mined facts kept as guesses (source code): a table with no fact gets one; a guess whose column changed is revised; a
    person's fact (source user, or confirmed) is never touched. Only `tables` when given. Returns how many were written."""
    from .. import learnings as L
    try:
        st = _store(root)
    except Exception:       # noqa: BLE001
        return 0
    have = {}
    for e in st.entries():
        if e.get("status") == "active" and e.get("kind") == "expect":
            v = rules.clean_scope(e.get("value"))
            if v:
                have[v["scope"]["table"].lower()] = (e, v["scope"])
    want = {t.lower() for t in tables} if tables is not None else None
    n = 0
    for t, f in mined.items():
        if f.get("how") == "unsure" or (want is not None and t.lower() not in want):
            continue
        value = _value(f)
        if not value:
            continue
        cur = have.get(t.lower())
        try:
            if cur is None:
                st.add(kind="expect", about=[f"table:{t}"] if L.NAME.match(t) else [], text=rules.scope_words(value["scope"]), value=value,
                       basis="claimed", by=by, why="mined from the schema and the queries", title=f"Who owns the rows of {t}"[:80])
                n += 1
            elif rules.scope_guess(cur[1]) and cur[0].get("basis") != "user" and {k: cur[1].get(k) for k in ("column", "via", "shared")} != \
                    {k: value["scope"].get(k) for k in ("column", "via", "shared")}:
                st.revise(cur[0]["id"], by=by, why="mined again: the schema or the queries changed", text=rules.scope_words(value["scope"]),
                          value=value)
                n += 1
        except Exception:       # noqa: BLE001 -- one table that cannot be kept does not stop the others
            continue
    return n


def facts_for(root: Path | None, inv: dict | None, tables: list[str] | None = None, keep: bool = True) -> tuple[dict, dict]:
    """(facts, mined): {table lower: fact} for the tenant check. Stored facts first; then what discover's inventory says
    about the tables nobody recorded (kept as guesses when `keep`). `mined` holds every table's mined reading, unsure ones
    included (the ask)."""
    have = stored(root) if root is not None else {}
    mined = mine((inv or {}).get("tables") or [], (inv or {}).get("call_sites") or []) if inv else {}
    if keep and root is not None and mined:
        new = {t: f for t, f in mined.items() if t.lower() not in have and f.get("how") != "unsure"
               and (tables is None or t.lower() in {x.lower() for x in tables})}
        if new and (any(scoped(f) for f in have.values()) or has_tenants(mined)):
            record(root, new)
            have = stored(root)
    out = dict(have)
    for t, f in mined.items():
        if t.lower() not in out and f.get("how") != "unsure":
            out[t.lower()] = f
    return out, mined


def on(facts: dict[str, dict], mined: dict[str, dict] | None = None) -> bool:
    """Whether the tenant check speaks at all: some fact names a column (or a way through a parent), and either it is kept
    as a learning (kept only for a repository with tenants, or said by a person) or the mined facts show tenants."""
    if not any(scoped(f) for f in facts.values()):
        return False
    return any(f.get("id") or f.get("source") == "user" for f in facts.values() if scoped(f)) or has_tenants(mined or {})


def scoped(fact: dict | None) -> bool:
    return bool(fact and (fact.get("column") or fact.get("via")))


def on_scan(root: Path, out_dir: Path, log=lambda s: None) -> int:
    """A full scan: the facts mined from its whole inventory (out_dir/inventory.json) kept as guesses, for a repository
    with tenants. Returns how many were written; never raises."""
    import json
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
        mined = mine(inv.get("tables") or [], inv.get("call_sites") or [])
        if not has_tenants(mined) and not any(scoped(f) for f in stored(root, with_console=False).values()):
            return 0
        n = record(root, mined)
        if n:
            log(f"  Who owns each table's rows: {n} table{'s' if n != 1 else ''} read from the schema and the queries (guesses until a "
                "person confirms them)")
        return n
    except Exception:       # noqa: BLE001 -- the scan goes on without them
        return 0


# ---- the ask, and its answer -------------------------------------------------------------------------------------------

ASK = "Which column limits rows of `{t}` to one tenant? Or are its rows shared?"
HOW = ('Record what your user says with note {kind: "expect", item: "<table>", item_kind: "table", scope: "<column>" (or '
       '"<column> -> <parent table>.<column>", or "shared"), source: "user"}.')


def asks(rows: list[dict], facts: dict, mined: dict, most: int = 2) -> list[dict]:
    """The tables new or changed queries read with no fact, when the code does not say: one missing expected value each
    (the shape of expect.missing's lines)."""
    out, seen = [], set()
    for it in rows:
        for t in (it.get("detail") or {}).get("tables") or []:
            name = str(t).split(".")[-1].strip('"`')
            key = name.lower()
            if key in seen or key in facts:
                continue
            seen.add(key)
            m = next((f for k, f in mined.items() if k.lower() == key), None)
            if m is not None and m.get("how") != "unsure":
                continue
            why = (m or {}).get("basis") or "CodeCop found no definition of it"
            q = ASK.format(t=name)
            out.append({"kind": "table", "name": name, "file": it["file"], "line": it["line"], "where": it["where"], "ask": q, "read": [why],
                        "scope": True, "line_text": "", "how": HOW,
                        "line": f"No owner known for the rows of `{name}`, read by a new query ({it['where']}). Ask your user: {q} "
                                f"Read from the code: {why}. {HOW}"})
            if len(out) >= most:
                return out
    return out


def write_note(st, args: dict, by: str, why: str) -> tuple[str, dict]:
    """`note {kind: "expect", item: <table>, scope, source}`: the table's scope fact, replacing a guess (a person's fact is
    replaced only by the agent's user's word)."""
    from .. import learnings as L
    table = str(args.get("item") or "").strip().split(".")[-1]
    if not table and isinstance(args.get("about"), str) and str(args["about"]).startswith("table:"):
        table = str(args["about"]).split(":", 1)[1].split(".")[-1]
    try:
        value = rules.scope_value(table, str(args.get("scope") or ""), str(args.get("source") or "developer"))
    except ValueError as e:
        raise L.Refused(f"not saved: {e}") from e
    cur = next((e for e in st.entries() if e.get("status") == "active" and e.get("kind") == "expect" and rules.clean_scope(e.get("value"))
                and rules.clean_scope(e["value"])["scope"]["table"].lower() == table.lower()), None)
    text = rules.scope_words(value["scope"])
    if cur is not None:
        old = rules.clean_scope(cur["value"])["scope"]
        if not rules.scope_guess(old) and rules.scope_guess(value["scope"]):
            return (f"Kept {cur['id']}: {rules.scope_words(old)}. A person said it; your own reading does not replace it (record what your "
                    "user says with source: \"user\")."), L.to_doc(cur)
        e = st.revise(cur["id"], by=by, why=why or "scope of the table", text=text, value=value,
                      basis="user" if value["scope"]["source"] == "user" else cur["basis"])
        return f"Updated {e['id']}: {text}.", L.to_doc(e)
    e, _ = st.add(kind="expect", about=[f"table:{table}"], text=text, value=value, basis="claimed", by=by, why=why or "scope of the table",
                  title=f"Who owns the rows of {table}"[:80])
    return f"Saved {e['id']}: {text}.", L.to_doc(e)
